"""Session, last-session and cumulative sensors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfEnergy,
    UnitOfEnergyDistance,
    UnitOfLength,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import EvChargeCostConfigEntry
from .entity import EvChargeCostEntity
from .session import CONSUMPTION_SESSIONS, ChargeSession, SessionMachine
from .tracker import ChargeTracker


def _minutes(session: ChargeSession) -> float:
    return session.duration(dt_util.utcnow()).total_seconds() / 60


def _current(
    fn: Callable[[ChargeSession], float | None],
) -> Callable[[SessionMachine], Any]:
    """Value of the confirmed session in progress, 0 outside a session."""
    return lambda m: fn(m.session) if m.session_active and m.session else 0


def _last(
    fn: Callable[[ChargeSession], float | None],
) -> Callable[[SessionMachine], Any]:
    return lambda m: fn(m.last_session) if m.last_session else None


def _charging_minutes(session: ChargeSession) -> float | None:
    if session.charging_seconds is None:
        return None
    return session.charging_seconds / 60


def _charging_attrs(session: ChargeSession | None) -> dict[str, Any] | None:
    if session is None:
        return None
    return {
        "duration_incomplete": (
            session.charging_seconds is None or session.charging_duration_incomplete
        )
    }


def _last_attrs(machine: SessionMachine) -> dict[str, Any] | None:
    return machine.last_session.summary() if machine.last_session else None


@dataclass(frozen=True, kw_only=True)
class EvChargeCostSensorDescription(SensorEntityDescription):
    value_fn: Callable[[SessionMachine], Any]
    attrs_fn: Callable[[SessionMachine], dict[str, Any] | None] = lambda _: None
    last_reset_fn: Callable[[SessionMachine], datetime | None] = lambda _: None
    # Unit built from the Home Assistant currency (e.g. "EUR", "EUR/kWh").
    currency_unit_fn: Callable[[str], str] | None = None
    history_cost: bool | None = None
    history_limit: int | None = None


def _energy(key: str, state_class: SensorStateClass | None, value_fn):
    return EvChargeCostSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.ENERGY,
        state_class=state_class,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value_fn=value_fn,
    )


def _cost(key: str, state_class: SensorStateClass | None, value_fn, **kwargs):
    return EvChargeCostSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.MONETARY,
        state_class=state_class,
        currency_unit_fn=lambda currency: currency,
        suggested_display_precision=2,
        value_fn=value_fn,
        **kwargs,
    )


def _duration(key: str, value_fn, **kwargs):
    return EvChargeCostSensorDescription(
        key=key,
        translation_key=key,
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        value_fn=value_fn,
        **kwargs,
    )


SENSORS: tuple[EvChargeCostSensorDescription, ...] = (
    # Drops to 0 between sessions: TOTAL_INCREASING treats that as a reset.
    _energy(
        "session_energy",
        SensorStateClass.TOTAL_INCREASING,
        _current(lambda s: s.energy_kwh),
    ),
    # MONETARY only allows TOTAL, which would record the drop as negative cost.
    _cost("session_cost", None, _current(lambda s: s.cost)),
    _duration("session_duration", _current(_minutes)),
    _duration(
        "session_charging_duration",
        _current(_charging_minutes),
        attrs_fn=lambda m: _charging_attrs(m.active_session),
    ),
    EvChargeCostSensorDescription(
        key="session_average_price",
        translation_key="session_average_price",
        currency_unit_fn=lambda c: f"{c}/{UnitOfEnergy.KILO_WATT_HOUR}",
        suggested_display_precision=4,
        value_fn=lambda m: m.active_session.avg_price if m.active_session else None,
    ),
    _energy("last_session_energy", None, _last(lambda s: s.energy_kwh)),
    _cost("last_session_cost", None, _last(lambda s: s.cost), attrs_fn=_last_attrs),
    _duration("last_session_duration", _last(_minutes)),
    _duration(
        "last_session_charging_duration",
        _last(_charging_minutes),
        attrs_fn=lambda m: _charging_attrs(m.last_session),
    ),
    EvChargeCostSensorDescription(
        key="last_session_average_price",
        translation_key="last_session_average_price",
        currency_unit_fn=lambda c: f"{c}/{UnitOfEnergy.KILO_WATT_HOUR}",
        suggested_display_precision=4,
        value_fn=_last(lambda s: s.avg_price),
    ),
    # Live figures can drop if a power-detected session is discarded.
    # Do not publish them as cumulative long-term statistics.
    _energy(
        "total_energy_including_active",
        None,
        lambda m: m.total_energy_including_active,
    ),
    _cost(
        "total_cost_including_active",
        None,
        lambda m: m.total_cost_including_active,
    ),
    _energy(
        "total_energy",
        SensorStateClass.TOTAL_INCREASING,
        lambda m: m.totals.energy_kwh,
    ),
    # TOTAL needs last_reset, otherwise reset_totals is recorded as a negative cost.
    _cost(
        "total_cost",
        SensorStateClass.TOTAL,
        lambda m: m.totals.cost,
        last_reset_fn=lambda m: m.totals.last_reset,
    ),
    EvChargeCostSensorDescription(
        key="session_count",
        translation_key="session_count",
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda m: m.totals.count,
    ),
    EvChargeCostSensorDescription(
        key="current_price",
        translation_key="current_price",
        currency_unit_fn=lambda c: f"{c}/{UnitOfEnergy.KILO_WATT_HOUR}",
        suggested_display_precision=4,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda m: m.price,
    ),
)


def _history_average(
    key: str, *, cost: bool, limit: int | None
) -> EvChargeCostSensorDescription:
    return EvChargeCostSensorDescription(
        key=key,
        translation_key=key,
        device_class=None if cost else SensorDeviceClass.ENERGY_DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=(
            None if cost else UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM
        ),
        currency_unit_fn=(
            (lambda c: f"{c}/100 {UnitOfLength.KILOMETERS}") if cost else None
        ),
        suggested_display_precision=2 if cost else 1,
        value_fn=lambda _: None,
        history_cost=cost,
        history_limit=limit,
    )


# Only created when an odometer entity is configured.
DISTANCE_SENSORS: tuple[EvChargeCostSensorDescription, ...] = (
    EvChargeCostSensorDescription(
        key="last_session_distance",
        translation_key="last_session_distance",
        device_class=SensorDeviceClass.DISTANCE,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=0,
        value_fn=_last(lambda s: s.distance_km),
    ),
    EvChargeCostSensorDescription(
        key="last_session_consumption",
        translation_key="last_session_consumption",
        device_class=SensorDeviceClass.ENERGY_DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfEnergyDistance.KILO_WATT_HOUR_PER_100_KM,
        suggested_display_precision=1,
        value_fn=_last(lambda s: s.kwh_per_100km),
    ),
    EvChargeCostSensorDescription(
        key="last_session_cost_per_100km",
        translation_key="last_session_cost_per_100km",
        state_class=SensorStateClass.MEASUREMENT,
        currency_unit_fn=lambda c: f"{c}/100 {UnitOfLength.KILOMETERS}",
        suggested_display_precision=2,
        value_fn=_last(lambda s: s.cost_per_100km),
    ),
    _history_average(
        "average_consumption_recent", cost=False, limit=CONSUMPTION_SESSIONS
    ),
    _history_average(
        "average_cost_per_100km_recent", cost=True, limit=CONSUMPTION_SESSIONS
    ),
    _history_average("average_consumption_total", cost=False, limit=None),
    _history_average("average_cost_per_100km_total", cost=True, limit=None),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EvChargeCostConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    tracker = entry.runtime_data
    descriptions = SENSORS + (DISTANCE_SENSORS if tracker.odometer_entity else ())
    async_add_entities(EvChargeCostSensor(tracker, d) for d in descriptions)


class EvChargeCostSensor(EvChargeCostEntity, SensorEntity):
    entity_description: EvChargeCostSensorDescription

    def __init__(
        self, tracker: ChargeTracker, description: EvChargeCostSensorDescription
    ) -> None:
        super().__init__(tracker, description)
        if description.currency_unit_fn:
            self._attr_native_unit_of_measurement = description.currency_unit_fn(
                tracker.currency
            )

    @property
    def native_value(self) -> Any:
        desc = self.entity_description
        if desc.history_cost is not None:
            return self.tracker.distance_statistics(
                cost=desc.history_cost, limit=desc.history_limit
            ).per_100km
        return self.entity_description.value_fn(self.tracker.machine)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        desc = self.entity_description
        if desc.history_cost is not None:
            stats = self.tracker.distance_statistics(
                cost=desc.history_cost, limit=desc.history_limit
            )
            return {
                "sessions_used": stats.count,
                "distance_km": stats.distance_km,
                "cost" if desc.history_cost else "energy_kwh": stats.amount,
            }
        return self.entity_description.attrs_fn(self.tracker.machine)

    @property
    def last_reset(self) -> datetime | None:
        return self.entity_description.last_reset_fn(self.tracker.machine)
