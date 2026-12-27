"""Home Assistant glue around the pure SessionMachine."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, CONF_NAME
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    State,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import (
    BaseUnitConverter,
    DistanceConverter,
    EnergyConverter,
    PowerConverter,
)

from .const import (
    CONF_CONNECTED_ENTITY,
    CONF_ENERGY_ENTITY,
    CONF_MIN_ENERGY_KWH,
    CONF_ODOMETER_ENTITY,
    CONF_POWER_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_PRICE_FIXED,
    CONF_PRICE_MODE,
    CONF_START_DELAY_S,
    CONF_STOP_DELAY_S,
    CONF_THRESHOLD_W,
    DOMAIN,
    EVENT_CHARGE_ADDED,
    EVENT_CHARGE_DISCARDED,
    EVENT_CHARGE_ENDED,
    EVENT_CHARGE_STARTED,
    PRICE_MODE_ENTITY,
)
from .session import (
    ChargeSession,
    DetectionConfig,
    DistanceStatistics,
    Outcome,
    SessionEvent,
    SessionMachine,
    distance_statistics,
)
from .units import parse_float, price_per_kwh

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
# Completed sessions kept for the history calendar (oldest dropped first).
MAX_HISTORY = 5000
SAVE_DELAY_S = 30
# HA does not fire a state change for an unchanged value: integrate anyway.
TICK_INTERVAL = timedelta(seconds=60)
# How far back to look for a valid odometer reading of a manual charge.
ODOMETER_LOOKBACK = timedelta(days=7)

_EVENTS = {
    SessionEvent.STARTED: EVENT_CHARGE_STARTED,
    SessionEvent.ENDED: EVENT_CHARGE_ENDED,
    SessionEvent.DISCARDED: EVENT_CHARGE_DISCARDED,
}


def storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}"


def history_storage_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}.history"


def _convert(
    state: State | None,
    converter: type[BaseUnitConverter],
    default_unit: str,
    target_unit: str,
) -> float | None:
    """Numeric state value converted to ``target_unit``, or None."""
    if state is None or (value := parse_float(state.state)) is None:
        return None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or default_unit
    try:
        return converter.convert(value, unit, target_unit)
    except HomeAssistantError:
        _LOGGER.warning("Unsupported unit %s for %s", unit, state.entity_id)
        return None


def _price(state: State | None, currency: str) -> float | None:
    if state is None or (value := parse_float(state.state)) is None:
        return None
    unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
    return price_per_kwh(value, unit, currency)


class ChargeTracker:
    """Feeds entity states to the SessionMachine and publishes its outcomes."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry_id = entry.entry_id
        config = {**entry.data, **entry.options}
        self.name: str = config.get(CONF_NAME, entry.title)
        # ISO 4217 code configured in Home Assistant; prices are per kWh in it.
        self.currency: str = hass.config.currency
        self.power_entity: str = config[CONF_POWER_ENTITY]
        self.connected_entity: str | None = config.get(CONF_CONNECTED_ENTITY)
        self.energy_entity: str | None = config.get(CONF_ENERGY_ENTITY)
        self.odometer_entity: str | None = config.get(CONF_ODOMETER_ENTITY)
        self.price_entity: str | None = (
            config.get(CONF_PRICE_ENTITY)
            if config[CONF_PRICE_MODE] == PRICE_MODE_ENTITY
            else None
        )
        self._fixed_price: float | None = (
            None if self.price_entity else float(config[CONF_PRICE_FIXED])
        )
        self.machine = SessionMachine(
            DetectionConfig(
                threshold_w=float(config[CONF_THRESHOLD_W]),
                start_delay=timedelta(seconds=config[CONF_START_DELAY_S]),
                stop_delay=timedelta(seconds=config[CONF_STOP_DELAY_S]),
                min_energy_kwh=float(config[CONF_MIN_ENERGY_KWH]),
            ),
            use_energy_meter=self.energy_entity is not None,
            price=self._fixed_price,
            use_connection=self.connected_entity is not None,
        )
        self.signal = f"{DOMAIN}_{entry.entry_id}_update"
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(entry.entry_id)
        )
        # Kept apart from the machine snapshot, which is saved far more often.
        self.history: list[ChargeSession] = []
        self._stats_history: list[ChargeSession] | None = None
        self._stats_cache: dict[tuple[bool, int | None], DistanceStatistics] = {}
        self._history_store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, history_storage_key(entry.entry_id)
        )
        self._unsubs: list[CALLBACK_TYPE] = []
        self._cancel_deadline: CALLBACK_TYPE | None = None

    def distance_statistics(
        self, *, cost: bool, limit: int | None
    ) -> DistanceStatistics:
        """Cache statistics until the completed history is replaced."""
        if self._stats_history is not self.history:
            self._stats_history = self.history
            self._stats_cache.clear()
        key = (cost, limit)
        if key not in self._stats_cache:
            self._stats_cache[key] = distance_statistics(
                self.history, cost=cost, limit=limit
            )
        return self._stats_cache[key]

    async def async_start(self) -> None:
        """Restore the persisted state, then start listening."""
        if data := await self._store.async_load():
            self.machine.restore(data)
            # Old snapshots have no meter identity. When opting into connection
            # detection, establish a fresh baseline rather than risk a jump.
            if (
                data.get("energy_entity", self.energy_entity) != self.energy_entity
                or ("energy_entity" not in data and self.connected_entity)
            ):
                self.machine.reset_meter_baseline()
        if history := await self._history_store.async_load():
            self.history = [ChargeSession.from_dict(s) for s in history["sessions"]]
        now = dt_util.utcnow()
        # Meter first so energy consumed while HA was down lands in the
        # restored session, then the price, then power drives transitions.
        if self.energy_entity:
            self.machine.update_energy(now, self._read_energy())
        if self.odometer_entity:
            self.machine.update_odometer(now, self._read_odometer())
        if self._fixed_price is not None:
            self.machine.update_price(now, self._fixed_price)
        else:
            self.machine.update_price(
                now, _price(self._state(self.price_entity), self.currency)
            )
        outcomes = self.machine.update_power(now, self._read_power())
        if self.connected_entity:
            outcomes += self.machine.update_connected(now, self._read_connected())
        self._publish(outcomes)

        if self.connected_entity:
            self._track(self.connected_entity, self._on_connected)
        self._track(self.power_entity, self._on_power)
        if self.energy_entity:
            self._track(self.energy_entity, self._on_energy)
        if self.price_entity:
            self._track(self.price_entity, self._on_price)
        if self.odometer_entity:
            self._track(self.odometer_entity, self._on_odometer)
        self._unsubs.append(
            async_track_time_interval(self.hass, self._on_tick, TICK_INTERVAL)
        )

    async def async_stop(self) -> None:
        """Stop listening and persist the state immediately."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._cancel_deadline:
            self._cancel_deadline()
            self._cancel_deadline = None
        await self._store.async_save(self._machine_snapshot())
        await self._history_store.async_save(self._history_snapshot())

    @callback
    def async_force_stop(self) -> None:
        self._publish(self.machine.force_stop(dt_util.utcnow()))

    async def async_add_manual(
        self,
        start: datetime,
        cost: float,
        duration: timedelta | None = None,
        energy_kwh: float | None = None,
        odometer_km: float | None = None,
    ) -> ChargeSession:
        """Record a charge done elsewhere; raises ManualEntryError."""
        end = start + (duration or timedelta())
        if odometer_km is None:
            odometer_km = await self._odometer_at(end)
        sessions, session = self.machine.add_manual(
            self.history,
            dt_util.utcnow(),
            start=start,
            end=end,
            cost=cost,
            energy_kwh=energy_kwh,
            odometer_km=odometer_km,
        )
        self.history = sessions[-MAX_HISTORY:]
        self._history_store.async_delay_save(self._history_snapshot, 1)
        payload = {
            "entry_id": self.entry_id,
            "name": self.name,
            "power_entity": self.power_entity,
            **session.summary(),
            "currency": self.currency,
        }
        if self.odometer_entity or odometer_km is not None:
            payload.update(session.distance_summary())
        _LOGGER.debug("%s: %s", EVENT_CHARGE_ADDED, payload)
        self.hass.bus.async_fire(EVENT_CHARGE_ADDED, payload)
        self._publish([])
        return session

    async def _odometer_at(self, when: datetime) -> float | None:
        """Last valid odometer reading at ``when``, from the recorder."""
        if not self.odometer_entity or "recorder" not in self.hass.config.components:
            return None
        states = await get_instance(self.hass).async_add_executor_job(
            history.get_significant_states,
            self.hass,
            when - ODOMETER_LOOKBACK,
            when + timedelta(seconds=1),
            [self.odometer_entity],
            None,
            True,
            False,
        )
        for state in reversed(states.get(self.odometer_entity, [])):
            if (
                isinstance(state, State)
                and (km := _convert(state, DistanceConverter, "km", "km")) is not None
            ):
                return km
        return None

    @callback
    def async_reset_totals(self) -> None:
        self.machine.reset_totals(dt_util.utcnow())
        self._publish([])

    def _machine_snapshot(self) -> dict[str, Any]:
        return {**self.machine.as_dict(), "energy_entity": self.energy_entity}

    def _history_snapshot(self) -> dict[str, Any]:
        return {"sessions": [s.as_dict() for s in self.history]}

    def _state(self, entity_id: str | None) -> State | None:
        return self.hass.states.get(entity_id) if entity_id else None

    def _read_connected(self) -> bool | None:
        state = self._state(self.connected_entity)
        if state is not None and state.state in ("on", "off"):
            return state.state == "on"
        return None

    def _read_power(self) -> float | None:
        return _convert(self._state(self.power_entity), PowerConverter, "W", "W")

    def _read_energy(self) -> float | None:
        return _convert(self._state(self.energy_entity), EnergyConverter, "kWh", "kWh")

    def _read_odometer(self) -> float | None:
        return _convert(
            self._state(self.odometer_entity), DistanceConverter, "km", "km"
        )

    def _track(
        self, entity_id: str, action: Callable[[Event[EventStateChangedData]], None]
    ) -> None:
        self._unsubs.append(
            async_track_state_change_event(self.hass, entity_id, action)
        )

    @callback
    def _on_connected(self, event: Event[EventStateChangedData]) -> None:
        now = dt_util.utcnow()
        # Flush the current cumulative meter before changing session ownership.
        if self.energy_entity:
            self.machine.update_energy(now, self._read_energy())
        self._publish(self.machine.update_connected(now, self._read_connected()))

    @callback
    def _on_power(self, event: Event[EventStateChangedData]) -> None:
        self._publish(self.machine.update_power(dt_util.utcnow(), self._read_power()))

    @callback
    def _on_energy(self, event: Event[EventStateChangedData]) -> None:
        now = dt_util.utcnow()
        self.machine.update_energy(now, self._read_energy())
        self._publish(self.machine.check(now))

    @callback
    def _on_price(self, event: Event[EventStateChangedData]) -> None:
        now = dt_util.utcnow()
        self.machine.update_price(now, _price(event.data["new_state"], self.currency))
        self._publish(self.machine.check(now))

    @callback
    def _on_odometer(self, event: Event[EventStateChangedData]) -> None:
        now = dt_util.utcnow()
        self.machine.update_odometer(now, self._read_odometer())
        self._publish(self.machine.check(now))

    @callback
    def _on_tick(self, now: datetime) -> None:
        self._publish(self.machine.check(now))

    @callback
    def _on_deadline(self, now: datetime) -> None:
        self._cancel_deadline = None
        self._publish(self.machine.check(now))

    @callback
    def _publish(self, outcomes: list[Outcome]) -> None:
        """Fire bus events, reschedule the pending delay, notify entities."""
        for event, session in outcomes:
            payload: dict[str, Any] = {
                "entry_id": self.entry_id,
                "name": self.name,
                "power_entity": self.power_entity,
            }
            if event is SessionEvent.STARTED:
                payload["start"] = session.start.isoformat()
                if self.odometer_entity:
                    # Per-100 km figures only make sense once energy is charged.
                    distance = session.distance_summary()
                    payload["odometer_km"] = distance["odometer_km"]
                    payload["distance_km"] = distance["distance_km"]
            else:
                payload.update(session.summary(), currency=self.currency)
                if self.odometer_entity:
                    payload.update(session.distance_summary())
            if event is SessionEvent.ENDED:
                self.history = [*self.history, session][-MAX_HISTORY:]
                self._history_store.async_delay_save(self._history_snapshot, 1)
            _LOGGER.debug("%s: %s", _EVENTS[event], payload)
            self.hass.bus.async_fire(_EVENTS[event], payload)

        if self._cancel_deadline:
            self._cancel_deadline()
            self._cancel_deadline = None
        # A past deadline means power is unknown: the next reading resolves it.
        deadline = self.machine.next_deadline()
        if deadline is not None and deadline > dt_util.utcnow():
            self._cancel_deadline = async_track_point_in_utc_time(
                self.hass, self._on_deadline, deadline
            )

        self._store.async_delay_save(self._machine_snapshot, SAVE_DELAY_S)
        async_dispatcher_send(self.hass, self.signal)
