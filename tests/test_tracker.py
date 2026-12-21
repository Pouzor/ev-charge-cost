"""Integration tests for the tracker running inside hass."""

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant

from custom_components.ev_charge_cost.const import (
    CONF_ENERGY_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_PRICE_MODE,
    EVENT_CHARGE_DISCARDED,
    EVENT_CHARGE_ENDED,
    EVENT_CHARGE_STARTED,
    PRICE_MODE_ENTITY,
)
from custom_components.ev_charge_cost.session import State

from .helpers import ENERGY, KWH, POWER, PRICE, W
from .helpers import advance as _advance
from .helpers import set_state as _set
from .helpers import setup_entry as _setup


async def test_session_with_energy_meter(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 125.85, KWH)
    entry = await _setup(hass)

    _set(hass, POWER, 3700, W)
    await hass.async_block_till_done()
    await _advance(hass, freezer, 29)
    assert events[EVENT_CHARGE_STARTED] == []
    await _advance(hass, freezer, 1)
    assert len(events[EVENT_CHARGE_STARTED]) == 1
    assert events[EVENT_CHARGE_STARTED][0].data["name"] == "Voiture"

    await _advance(hass, freezer, 3570)
    _set(hass, ENERGY, 129.55, KWH)
    _set(hass, POWER, 0, W)
    await hass.async_block_till_done()
    await _advance(hass, freezer, 119)
    assert events[EVENT_CHARGE_ENDED] == []
    await _advance(hass, freezer, 1)

    (ended,) = events[EVENT_CHARGE_ENDED]
    assert ended.data["energy_kwh"] == 3.7
    assert ended.data["cost"] == 0.93
    assert ended.data["duration_s"] == 3600
    assert ended.data["charging_duration_s"] == 3600
    assert not ended.data["charging_duration_incomplete"]
    assert ended.data["currency"] == "EUR"
    assert ended.data["entry_id"] == entry.entry_id
    assert entry.runtime_data.machine.state is State.IDLE


async def test_brief_spike_is_ignored(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 10, KWH)
    await _setup(hass)
    _set(hass, POWER, 2000, W)
    await _advance(hass, freezer, 10)
    _set(hass, POWER, 0, W)
    await _advance(hass, freezer, 300)
    assert all(not captured for captured in events.values())


async def test_price_entity_change_mid_session(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 100, KWH)
    _set(hass, PRICE, 25.16, {"unit_of_measurement": "c€/kWh"})
    await _setup(hass, **{CONF_PRICE_MODE: PRICE_MODE_ENTITY, CONF_PRICE_ENTITY: PRICE})

    _set(hass, POWER, 3700, W)
    await _advance(hass, freezer, 1000)
    _set(hass, ENERGY, 101, KWH)
    _set(hass, PRICE, 18.02, {"unit_of_measurement": "c€/kWh"})
    await _advance(hass, freezer, 1000)
    _set(hass, ENERGY, 103, KWH)
    _set(hass, POWER, 0, W)
    await _advance(hass, freezer, 120)

    (ended,) = events[EVENT_CHARGE_ENDED]
    assert [t["price"] for t in ended.data["tranches"]] == pytest.approx(
        [0.2516, 0.1802]
    )
    assert [t["kwh"] for t in ended.data["tranches"]] == [1.0, 2.0]
    assert ended.data["cost"] == round(0.2516 + 2 * 0.1802, 2)


async def test_power_integration_and_kw_unit(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    kw = {"unit_of_measurement": "kW"}
    _set(hass, POWER, 0, kw)
    await _setup(hass, **{CONF_ENERGY_ENTITY: None})

    _set(hass, POWER, 3.6, kw)
    await hass.async_block_till_done()
    # Value never changes: the periodic tick must keep integrating.
    for _ in range(60):
        await _advance(hass, freezer, 60)
    _set(hass, POWER, 0, kw)
    await _advance(hass, freezer, 120)

    (ended,) = events[EVENT_CHARGE_ENDED]
    assert ended.data["energy_kwh"] == pytest.approx(3.6, abs=0.01)
    assert ended.data["cost"] == 0.9


async def test_short_session_is_discarded(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 10, KWH)
    await _setup(hass)
    _set(hass, POWER, 3700, W)
    await _advance(hass, freezer, 40)
    _set(hass, ENERGY, 10.04, KWH)
    _set(hass, POWER, 0, W)
    await _advance(hass, freezer, 120)
    assert len(events[EVENT_CHARGE_STARTED]) == 1
    assert events[EVENT_CHARGE_ENDED] == []
    assert len(events[EVENT_CHARGE_DISCARDED]) == 1


async def test_session_survives_reload(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 100, KWH)
    entry = await _setup(hass)
    _set(hass, POWER, 3700, W)
    await _advance(hass, freezer, 600)
    _set(hass, ENERGY, 100.6, KWH)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    # Charge goes on while the integration is down.
    await _advance(hass, freezer, 3000)
    _set(hass, ENERGY, 103.7, KWH)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.machine.state is State.CHARGING

    _set(hass, POWER, 0, W)
    await _advance(hass, freezer, 120)
    (ended,) = events[EVENT_CHARGE_ENDED]
    assert ended.data["energy_kwh"] == 3.7
    assert ended.data["duration_s"] == 3600
    assert len(events[EVENT_CHARGE_STARTED]) == 1


async def test_unavailable_power_keeps_session_open(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 100, KWH)
    entry = await _setup(hass)
    _set(hass, POWER, 3700, W)
    await _advance(hass, freezer, 60)
    hass.states.async_set(POWER, "unavailable")
    await _advance(hass, freezer, 600)
    assert entry.runtime_data.machine.state is State.CHARGING
    assert events[EVENT_CHARGE_ENDED] == []


async def test_force_stop_and_reset_totals(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 100, KWH)
    entry = await _setup(hass)
    _set(hass, POWER, 3700, W)
    await _advance(hass, freezer, 600)
    _set(hass, ENERGY, 101, KWH)
    await hass.async_block_till_done()

    tracker = entry.runtime_data
    tracker.async_force_stop()
    await hass.async_block_till_done()
    assert len(events[EVENT_CHARGE_ENDED]) == 1
    assert tracker.machine.totals.count == 1

    tracker.async_reset_totals()
    assert tracker.machine.totals.count == 0


async def test_uses_home_assistant_currency(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    hass.config.currency = "USD"
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 100, KWH)
    _set(hass, PRICE, 30, {"unit_of_measurement": "¢/kWh"})
    await _setup(hass, **{CONF_PRICE_MODE: PRICE_MODE_ENTITY, CONF_PRICE_ENTITY: PRICE})
    assert hass.states.get("sensor.voiture_current_price").state == "0.3"
    assert (
        hass.states.get("sensor.voiture_current_price").attributes[
            "unit_of_measurement"
        ]
        == "USD/kWh"
    )
    assert (
        hass.states.get("sensor.voiture_total_cost").attributes["unit_of_measurement"]
        == "USD"
    )

    _set(hass, POWER, 3700, W)
    await _advance(hass, freezer, 60)
    _set(hass, ENERGY, 102, KWH)
    _set(hass, POWER, 0, W)
    await _advance(hass, freezer, 120)
    (ended,) = events[EVENT_CHARGE_ENDED]
    assert ended.data["currency"] == "USD"
    assert ended.data["cost"] == 0.6


async def test_connected_session_tracks_energy_while_paused(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, events
) -> None:
    connected = "binary_sensor.vehicle_connected"
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 100, KWH)
    hass.states.async_set(connected, "off")
    entry = await _setup(hass, connected_entity=connected)
    hass.states.async_set(connected, "on")
    await hass.async_block_till_done()
    _set(hass, POWER, 3700, W)
    await _advance(hass, freezer, 600)
    _set(hass, ENERGY, 102, KWH)
    _set(hass, POWER, 0, W)
    await _advance(hass, freezer, 3600)
    assert entry.runtime_data.machine.session_active
    assert not entry.runtime_data.machine.charging
    assert not events[EVENT_CHARGE_ENDED]
    _set(hass, ENERGY, 102.7, KWH)
    hass.states.async_set(connected, "off")
    await hass.async_block_till_done()
    await _advance(hass, freezer, 120)
    (ended,) = events[EVENT_CHARGE_ENDED]
    assert ended.data["energy_kwh"] == 2.7
    assert len(events[EVENT_CHARGE_STARTED]) == 1


async def test_connected_reload_with_changed_meter_rebases(
    hass: HomeAssistant
) -> None:
    connected = "binary_sensor.vehicle_connected"
    new_meter = "sensor.lifetime_energy"
    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 0, KWH)
    hass.states.async_set(connected, "on")
    entry = await _setup(hass, connected_entity=connected)
    _set(hass, ENERGY, 1, KWH)
    await hass.async_block_till_done()
    assert entry.runtime_data.machine.session.energy_kwh == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    _set(hass, new_meter, 883.5, KWH)
    hass.config_entries.async_update_entry(
        entry, options={CONF_ENERGY_ENTITY: new_meter}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    _set(hass, new_meter, 884.0, KWH)
    await hass.async_block_till_done()
    assert entry.runtime_data.machine.session.energy_kwh == pytest.approx(1.5)


async def test_history_average_sensors_refresh_when_history_changes(
    hass: HomeAssistant,
) -> None:
    from datetime import UTC, datetime, timedelta

    from custom_components.ev_charge_cost.sensor import (
        DISTANCE_SENSORS,
        EvChargeCostSensor,
    )
    from custom_components.ev_charge_cost.session import ChargeSession

    _set(hass, POWER, 0, W)
    _set(hass, ENERGY, 100, KWH)
    entry = await _setup(hass)
    tracker = entry.runtime_data
    desc = {d.key: d for d in DISTANCE_SENSORS}
    sensor = EvChargeCostSensor(tracker, desc["average_cost_per_100km_recent"])
    assert sensor.native_value is None

    start = datetime(2026, 1, 1, tzinfo=UTC)
    first = ChargeSession.entered(start, start + timedelta(minutes=5), 4, 20)
    first.distance_km = 100
    tracker.history = [first]
    assert sensor.native_value == pytest.approx(4)
    cached = tracker.distance_statistics(cost=True, limit=10)
    assert tracker.distance_statistics(cost=True, limit=10) is cached
    second = ChargeSession.entered(
        start + timedelta(days=1), start + timedelta(days=1, minutes=5), 2, 5
    )
    second.distance_km = 20
    tracker.history = [first, second]
    assert sensor.native_value == pytest.approx(5)
    assert sensor.extra_state_attributes["sessions_used"] == 2
    assert sensor.extra_state_attributes["distance_km"] == 120
