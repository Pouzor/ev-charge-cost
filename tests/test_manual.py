"""Manual charges: charges done elsewhere, entered from their cost."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant, State
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.ev_charge_cost.const import (
    CONF_ODOMETER_ENTITY,
    DOMAIN,
    EVENT_CHARGE_ADDED,
)
from custom_components.ev_charge_cost.session import (
    ChargeSession,
    ManualEntryError,
    SessionMachine,
    Tranche,
    average_consumption,
)

from .helpers import ENERGY, KWH, POWER, W, advance, set_state, setup_entry
from .test_session import CONFIG

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=30)
ODOMETER = "sensor.car_mileage"
KM = {"unit_of_measurement": "km", "device_class": "distance"}
TRACKER = "custom_components.ev_charge_cost.tracker"


def day(n: float) -> datetime:
    return T0 + timedelta(days=n)


def home(n: float, kwh: float, odometer: float, reference: float | None):
    session = ChargeSession(
        start=day(n),
        end=day(n) + timedelta(hours=5),
        tranches=[Tranche(start=day(n), end=day(n), price=0.2, energy_kwh=kwh)],
    )
    session.set_odometer(odometer, reference)
    return session


def history() -> list[ChargeSession]:
    # 15 kWh/100 km, then 20 kWh/100 km: average 17.5 over 200 km.
    return [home(0, 10, 1000, None), home(2, 15, 1100, 1000), home(4, 20, 1200, 1100)]


def machine_after(sessions: list[ChargeSession]) -> SessionMachine:
    machine = SessionMachine(CONFIG, use_energy_meter=True, price=0.2)
    machine.last_session = ChargeSession.from_dict(sessions[-1].as_dict())
    machine._reference_km = sessions[-1].odometer_km
    return machine


def test_average_consumption_skips_estimated_and_unknown_distances():
    sessions = history()
    estimated = ChargeSession.entered(day(5), day(5), 30, 100, energy_estimated=True)
    estimated.set_odometer(1300, 1200)
    assert average_consumption([*sessions, estimated]) == pytest.approx(17.5)
    assert average_consumption(sessions[:1]) is None
    assert average_consumption(sessions, limit=1) == pytest.approx(20)


def test_latest_manual_charge_estimates_energy_and_becomes_the_reference():
    sessions = history()
    machine = machine_after(sessions)
    new, session = machine.add_manual(
        sessions, NOW, start=day(6), end=day(6), cost=12, odometer_km=1400
    )
    assert new[-1] is session
    assert session.manual and session.energy_estimated
    assert session.distance_km == 200
    assert session.energy_kwh == pytest.approx(35)
    assert session.cost == pytest.approx(12)
    assert machine.last_session is session
    assert machine.totals.cost == pytest.approx(12)
    assert machine.totals.count == 1
    assert machine.totals.energy_kwh == 0

    # The next home charge measures its distance from the manual one.
    machine.update_odometer(NOW, 1450)
    machine.update_power(NOW, 3700)
    assert machine.session is not None
    assert machine.session.distance_km == 50


def test_given_energy_is_kept():
    sessions = history()
    machine = machine_after(sessions)
    _, session = machine.add_manual(
        sessions, NOW, start=day(6), end=day(6), cost=12, energy_kwh=30
    )
    assert session.energy_kwh == 30
    assert not session.energy_estimated
    assert session.avg_price == pytest.approx(0.4)
    assert session.distance_km is None


def test_earlier_manual_charge_remeasures_the_next_session():
    sessions = history()
    machine = machine_after(sessions)
    new, session = machine.add_manual(
        sessions, NOW, start=day(3), end=day(3), cost=8, odometer_km=1150
    )
    assert [s.start for s in new] == [day(0), day(2), day(3), day(4)]
    # Average over the sessions before it only: 15 kWh/100 km.
    assert session.distance_km == 50
    assert session.energy_kwh == pytest.approx(7.5)
    assert new[3].distance_km == 50
    # The last session, restored as a distinct object, follows.
    assert machine.last_session is not None
    assert machine.last_session.distance_km == 50
    assert machine._reference_km == 1200


def test_session_in_progress_is_remeasured():
    sessions = history()
    machine = machine_after(sessions)
    machine.update_odometer(NOW, 1500)
    machine.update_power(NOW, 3700)
    _, session = machine.add_manual(
        sessions,
        NOW,
        start=day(6),
        end=day(6),
        cost=12,
        odometer_km=1400,
    )
    assert machine.session is not None
    assert machine.session.distance_km == 100
    assert machine.last_session is session


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"start": NOW + timedelta(hours=1)}, "invalid_date"),
        ({"start": day(6), "end": day(5)}, "invalid_date"),
        ({"start": day(2)}, "duplicate_session"),
        ({"start": day(6), "cost": -1}, "invalid_value"),
        ({"start": day(6), "energy_kwh": 0}, "invalid_value"),
        ({"start": day(6), "energy_kwh": None, "odometer_km": None}, "energy_unknown"),
        ({"start": day(6), "energy_kwh": None, "odometer_km": 1100}, "energy_unknown"),
    ],
)
def test_rejected_entries(kwargs, code):
    sessions = history()
    machine = machine_after(sessions)
    args = {"cost": 10, "energy_kwh": 20, **kwargs}
    args.setdefault("end", args["start"])
    with pytest.raises(ManualEntryError) as err:
        machine.add_manual(sessions, NOW, **args)
    assert err.value.code == code
    assert machine.totals.count == 0


def test_overlap_with_session_in_progress_is_rejected():
    machine = SessionMachine(CONFIG, use_energy_meter=True, price=0.2)
    machine.update_power(NOW - timedelta(hours=1), 3700)
    with pytest.raises(ManualEntryError) as err:
        machine.add_manual(
            [], NOW, start=NOW - timedelta(hours=2), end=NOW, cost=5, energy_kwh=10
        )
    assert err.value.code == "overlaps_session"


def test_manual_flags_survive_serialization():
    session = ChargeSession.entered(day(1), day(1), 10, 20, energy_estimated=True)
    restored = ChargeSession.from_dict(session.as_dict())
    assert restored.manual and restored.energy_estimated
    assert restored.summary()["manual"] is True
    assert "manual" not in history()[0].summary()


async def _setup(hass: HomeAssistant):
    set_state(hass, POWER, 0, W)
    set_state(hass, ENERGY, 100, KWH)
    set_state(hass, ODOMETER, 1000, KM)
    return await setup_entry(hass, **{CONF_ODOMETER_ENTITY: ODOMETER})


async def _charge(hass, freezer, kwh: float, odometer: float) -> None:
    set_state(hass, ODOMETER, odometer, KM)
    meter = float(hass.states.get(ENERGY).state)
    set_state(hass, POWER, 3700, W)
    await advance(hass, freezer, 60)
    set_state(hass, ENERGY, meter + kwh, KWH)
    set_state(hass, POWER, 0, W)
    await advance(hass, freezer, 120)


async def test_add_charge_service(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    added = async_capture_events(hass, EVENT_CHARGE_ADDED)
    entry = await _setup(hass)
    await _charge(hass, freezer, 10, 1000)
    await advance(hass, freezer, 86400)
    await _charge(hass, freezer, 15, 1100)
    await advance(hass, freezer, 86400)

    start = dt_util.now() - timedelta(hours=2)
    response = await hass.services.async_call(
        DOMAIN,
        "add_charge",
        {
            "config_entry_id": entry.entry_id,
            "start": start.replace(tzinfo=None, microsecond=0).isoformat(),
            "cost": 9,
            "duration": {"minutes": 40},
            "odometer_km": 1300,
        },
        blocking=True,
        return_response=True,
    )
    assert response["energy_kwh"] == 30
    assert response["distance_km"] == 200
    assert response["energy_estimated"] is True
    assert response["duration_s"] == 2400
    (event,) = added
    assert event.data["cost"] == 9
    assert event.data["kwh_per_100km"] == 15

    assert float(hass.states.get("sensor.voiture_total_cost").state) == 15.25
    assert float(hass.states.get("sensor.voiture_total_energy").state) == 25
    assert hass.states.get("sensor.voiture_sessions").state == "3"
    assert float(hass.states.get("sensor.voiture_last_session_cost").state) == 9

    calendar = "calendar.voiture_charge_history"
    events = await hass.services.async_call(
        "calendar",
        "get_events",
        {"start_date_time": start, "end_date_time": dt_util.now()},
        target={"entity_id": calendar},
        blocking=True,
        return_response=True,
    )
    (manual,) = events[calendar]["events"]
    assert manual["summary"] == "✍️ ~30.00 kWh · 9.00 € · 200 km"
    assert "Manual entry (charged elsewhere)" in manual["description"]

    with pytest.raises(ServiceValidationError) as err:
        await hass.services.async_call(
            DOMAIN,
            "add_charge",
            {
                "config_entry_id": entry.entry_id,
                "start": (dt_util.now() + timedelta(days=1)).isoformat(),
                "cost": 9,
            },
            blocking=True,
        )
    assert err.value.translation_key == "invalid_date"


async def test_odometer_is_read_from_the_recorder(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass)
    await _charge(hass, freezer, 10, 1000)
    await advance(hass, freezer, 7200)
    charged_at = dt_util.utcnow() - timedelta(hours=1)
    recorded = [
        State(ODOMETER, "1200", KM),
        State(ODOMETER, "unavailable", {}),
    ]
    calls = []

    def significant_states(hass, start, end, entity_ids, *args):
        calls.append((start, end, entity_ids))
        return {ODOMETER: recorded}

    recorder = Mock()
    recorder.async_add_executor_job = AsyncMock(side_effect=lambda fn, *args: fn(*args))
    hass.config.components.add("recorder")
    with (
        patch(f"{TRACKER}.get_instance", return_value=recorder),
        patch(f"{TRACKER}.history.get_significant_states", significant_states),
    ):
        session = await entry.runtime_data.async_add_manual(
            charged_at, 7, duration=timedelta(minutes=30), energy_kwh=28
        )
    # Read at the end of the charge, skipping the unavailable reading.
    ((_, end, entity_ids),) = calls
    assert end == charged_at + timedelta(minutes=30, seconds=1)
    assert entity_ids == [ODOMETER]
    assert session.odometer_km == 1200
    assert session.distance_km == 200


async def test_options_flow_manual_charge(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    entry = await _setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manual_charge"}
    )
    assert result["step_id"] == "manual_charge"
    start = (dt_util.now() - timedelta(hours=3)).strftime("%Y-%m-%d %H:%M:%S")

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"start": start, "cost": 6}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "energy_unknown"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"start": start, "cost": 6, "energy_kwh": 20, "duration": {"hours": 1}},
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "charge_added"
    assert result["description_placeholders"]["energy"] == "20.00"
    assert entry.options == {}
    session = entry.runtime_data.history[-1]
    assert session.manual
    assert session.end - session.start == timedelta(hours=1)
