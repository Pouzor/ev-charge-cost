"""Pure charge-session logic, independent from Home Assistant.

All inputs are explicit (timestamps, watts, kWh, EUR/kWh) so the whole state
machine and the cost accounting can be unit-tested without a running hass.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from math import isfinite
from typing import Any


class State(StrEnum):
    """Detection state; CHARGING includes pauses in connection mode."""

    IDLE = "idle"
    PENDING_START = "pending_start"
    CHARGING = "charging"
    PENDING_STOP = "pending_stop"


class SessionEvent(StrEnum):
    """Outcome emitted by the state machine."""

    STARTED = "started"
    ENDED = "ended"
    DISCARDED = "discarded"


@dataclass(frozen=True)
class DetectionConfig:
    """Thresholds and delays used to detect a session."""

    threshold_w: float
    start_delay: timedelta
    stop_delay: timedelta
    min_energy_kwh: float


@dataclass
class Tranche:
    """A slice of a session billed at a single price."""

    start: datetime
    price: float | None
    end: datetime | None = None
    energy_kwh: float = 0.0

    @property
    def cost(self) -> float:
        return self.energy_kwh * self.price if self.price is not None else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat() if self.end else None,
            "price": self.price,
            "energy_kwh": self.energy_kwh,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Tranche:
        return cls(
            start=datetime.fromisoformat(data["start"]),
            end=datetime.fromisoformat(data["end"]) if data["end"] else None,
            price=data["price"],
            energy_kwh=data["energy_kwh"],
        )


@dataclass
class ChargeSession:
    """A charge session; cost is always the sum of its tranches."""

    start: datetime
    tranches: list[Tranche] = field(default_factory=list)
    end: datetime | None = None
    price_estimated: bool = False
    # Odometer reading (km) during the session, and the distance driven since
    # the previous kept session: the energy charged here replenishes it.
    odometer_km: float | None = None
    distance_km: float | None = None
    # Entered by hand (charge elsewhere): not measured at the outlet.
    manual: bool = False
    energy_estimated: bool = False
    # None for historical/manual sessions without observed power duration.
    charging_seconds: float | None = None
    charging_duration_incomplete: bool = False

    @classmethod
    def begin(cls, start: datetime, price: float | None) -> ChargeSession:
        return cls(
            start=start,
            tranches=[Tranche(start=start, price=price)],
            charging_seconds=0.0,
        )

    def set_odometer(self, km: float, reference_km: float | None) -> None:
        """Record the odometer; the distance needs a non-decreasing reference."""
        self.odometer_km = km
        self.distance_km = (
            km - reference_km
            if reference_km is not None and km >= reference_km
            else None
        )

    @classmethod
    def entered(
        cls,
        start: datetime,
        end: datetime,
        cost: float,
        energy_kwh: float,
        *,
        energy_estimated: bool = False,
    ) -> ChargeSession:
        """A manual session: one tranche whose price gives the paid cost."""
        tranche = Tranche(
            start=start, end=end, price=cost / energy_kwh, energy_kwh=energy_kwh
        )
        return cls(
            start=start,
            end=end,
            tranches=[tranche],
            manual=True,
            energy_estimated=energy_estimated,
        )

    def _per_100km(self, value: float) -> float | None:
        if self.distance_km is None or self.distance_km <= 0:
            return None
        return value / self.distance_km * 100

    @property
    def kwh_per_100km(self) -> float | None:
        return self._per_100km(self.energy_kwh)

    @property
    def cost_per_100km(self) -> float | None:
        return self._per_100km(self.cost)

    @property
    def energy_kwh(self) -> float:
        return sum(t.energy_kwh for t in self.tranches)

    @property
    def cost(self) -> float:
        return sum(t.cost for t in self.tranches)

    @property
    def avg_price(self) -> float | None:
        energy = self.energy_kwh
        return self.cost / energy if energy > 0 else None

    def duration(self, now: datetime | None = None) -> timedelta:
        end = self.end or now or self.start
        return end - self.start

    def add_energy(self, kwh: float) -> None:
        self.tranches[-1].energy_kwh += kwh

    def change_price(self, now: datetime, price: float) -> None:
        """Close the current tranche and open a new one at the new price."""
        current = self.tranches[-1]
        if current.price is None:
            # Price was unknown until now: bill what was consumed at this price.
            if current.energy_kwh > 0:
                self.price_estimated = True
            current.price = price
            return
        if price == current.price:
            return
        if current.energy_kwh == 0:
            current.price = price
            return
        current.end = now
        self.tranches.append(Tranche(start=now, price=price))

    def close(self, end: datetime) -> None:
        self.end = end
        self.tranches[-1].end = end

    def summary(self) -> dict[str, Any]:
        """Payload used for bus events and entity attributes."""
        avg = self.avg_price
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat() if self.end else None,
            "duration_s": int(self.duration().total_seconds()),
            "charging_duration_s": self.charging_seconds,
            "charging_duration_incomplete": (
                self.charging_seconds is None or self.charging_duration_incomplete
            ),
            "energy_kwh": round(self.energy_kwh, 3),
            "cost": round(self.cost, 2),
            "avg_price": round(avg, 4) if avg is not None else None,
            "price_estimated": self.price_estimated,
            **(
                {"manual": True, "energy_estimated": self.energy_estimated}
                if self.manual
                else {}
            ),
            **(self.distance_summary() if self.odometer_km is not None else {}),
            "tranches": [
                {
                    "from": t.start.isoformat(),
                    "to": t.end.isoformat() if t.end else None,
                    "price": t.price,
                    "kwh": round(t.energy_kwh, 3),
                    "cost": round(t.cost, 2),
                }
                for t in self.tranches
            ],
        }

    def distance_summary(self) -> dict[str, Any]:
        """Odometer, distance since the previous charge and consumption."""

        def rounded(value: float | None, digits: int) -> float | None:
            return round(value, digits) if value is not None else None

        return {
            "odometer_km": rounded(self.odometer_km, 1),
            "distance_km": rounded(self.distance_km, 1),
            "kwh_per_100km": rounded(self.kwh_per_100km, 2),
            "cost_per_100km": rounded(self.cost_per_100km, 2),
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat() if self.end else None,
            "price_estimated": self.price_estimated,
            "tranches": [t.as_dict() for t in self.tranches],
            "odometer_km": self.odometer_km,
            "distance_km": self.distance_km,
            "manual": self.manual,
            "energy_estimated": self.energy_estimated,
            "charging_seconds": self.charging_seconds,
            "charging_duration_incomplete": self.charging_duration_incomplete,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ChargeSession:
        return cls(
            start=datetime.fromisoformat(data["start"]),
            end=datetime.fromisoformat(data["end"]) if data["end"] else None,
            price_estimated=data["price_estimated"],
            tranches=[Tranche.from_dict(t) for t in data["tranches"]],
            # Absent from sessions stored before the odometer was supported.
            odometer_km=data.get("odometer_km"),
            distance_km=data.get("distance_km"),
            manual=data.get("manual", False),
            energy_estimated=data.get("energy_estimated", False),
            charging_seconds=data.get("charging_seconds"),
            charging_duration_incomplete=data.get(
                "charging_duration_incomplete", False
            ),
        )


@dataclass
class Totals:
    """Cumulated figures over all kept sessions."""

    energy_kwh: float = 0.0
    cost: float = 0.0
    count: int = 0
    # When the totals were last reset, for the `last_reset` of TOTAL sensors.
    last_reset: datetime | None = None


Outcome = tuple[SessionEvent, ChargeSession]

# Recent sessions averaged to estimate the energy of a manual charge.
CONSUMPTION_SESSIONS = 10


def average_consumption(
    sessions: list[ChargeSession], limit: int = CONSUMPTION_SESSIONS
) -> float | None:
    """kWh/100 km over the last ``limit`` sessions with a measured energy."""
    usable = [
        s
        for s in sessions
        if not s.energy_estimated and s.distance_km is not None and s.distance_km > 0
    ][-limit:]
    distance = sum(s.distance_km or 0 for s in usable)
    if not usable:
        return None
    return sum(s.energy_kwh for s in usable) / distance * 100


@dataclass(frozen=True)
class DistanceStatistics:
    """Distance-weighted statistics for a consistent set of stored sessions."""

    count: int
    distance_km: float
    amount: float

    @property
    def per_100km(self) -> float | None:
        return self.amount / self.distance_km * 100 if self.distance_km > 0 else None


def distance_statistics(
    sessions: list[ChargeSession],
    *,
    cost: bool,
    limit: int | None = None,
) -> DistanceStatistics:
    """Measure costs or consumption over eligible completed sessions.

    Known zero-distance sessions count: heating while parked costs energy too.
    Unknown distances are excluded from both numerator and denominator.
    Estimated energy is not a measurement; a manual charge with an actual
    paid cost is still eligible for cost statistics.
    """
    eligible: list[tuple[float, float]] = []
    for session in reversed(sessions):
        distance = session.distance_km
        if (
            session.end is None
            or distance is None
            or not isfinite(distance)
            or distance < 0
        ):
            continue
        if cost:
            if session.price_estimated or any(
                t.price is None and t.energy_kwh != 0 for t in session.tranches
            ):
                continue
            amount = session.cost
        else:
            if session.energy_estimated:
                continue
            amount = session.energy_kwh
        if not isfinite(amount):
            continue
        eligible.append((distance, amount))
        if limit is not None and len(eligible) >= limit:
            break
    return DistanceStatistics(
        count=len(eligible),
        distance_km=sum(distance for distance, _ in eligible),
        amount=sum(amount for _, amount in eligible),
    )


class ManualEntryError(ValueError):
    """A manual charge that cannot be recorded; ``code`` is a translation key."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SessionMachine:
    """Detects charge sessions and accounts their energy and cost.

    Energy comes either from a cumulative meter (``update_energy``) or, when
    ``use_energy_meter`` is False, from a left Riemann sum of the power. Since
    Home Assistant does not fire a state change when a value is unchanged, the
    caller must call ``check`` periodically and at ``next_deadline``.
    """

    def __init__(
        self,
        config: DetectionConfig,
        *,
        use_energy_meter: bool,
        price: float | None = None,
        use_connection: bool = False,
    ) -> None:
        self.use_connection = use_connection
        self._connected: bool | None = None
        self.config = config
        self.use_energy_meter = use_energy_meter
        self.state = State.IDLE
        self.session: ChargeSession | None = None
        self.last_session: ChargeSession | None = None
        self.totals = Totals()
        self._price = price
        self._price_stale = False
        self._power_w: float | None = None
        self._power_at: datetime | None = None
        self._meter_kwh: float | None = None
        self._below_since: datetime | None = None
        # Last valid odometer reading, and the odometer of the last kept
        # session: the distance of the next session is measured from it.
        self._odometer_km: float | None = None
        self._reference_km: float | None = None

    @property
    def price(self) -> float | None:
        return self._price

    @property
    def charging(self) -> bool:
        if self.use_connection:
            return (
                self.session_active
                and self._power_w is not None
                and self._power_w > self.config.threshold_w
                and self._connected is not False
            )
        return self.session_active

    @property
    def session_active(self) -> bool:
        return self.state in (State.CHARGING, State.PENDING_STOP)

    @property
    def active_session(self) -> ChargeSession | None:
        """Only confirmed sessions contribute to live combined totals."""
        return self.session if self.session_active else None

    @property
    def total_energy_including_active(self) -> float:
        session = self.active_session
        return self.totals.energy_kwh + (session.energy_kwh if session else 0)

    @property
    def total_cost_including_active(self) -> float:
        session = self.active_session
        return self.totals.cost + (session.cost if session else 0)

    def update_connected(
        self, now: datetime, connected: bool | None
    ) -> list[Outcome]:
        """Track a plug connection; unknown is not a disconnect."""
        if not self.use_connection:
            return []
        self._integrate(now)
        previous, self._connected = self._connected, connected
        if connected is None:
            return []
        if connected:
            self._below_since = None
            if self.session is None:
                self.session = ChargeSession.begin(now, self._price)
                if self._odometer_km is not None:
                    self.session.set_odometer(self._odometer_km, self._reference_km)
                self.state = State.CHARGING
                return [(SessionEvent.STARTED, self.session)]
            self.state = State.CHARGING
            if previous is None or self.session.odometer_km is None:
                # The odometer may have refreshed before the connection recovered.
                self.update_odometer(now, self._odometer_km)
        elif self.session is not None:
            if self.state is not State.PENDING_STOP or previous is None:
                # After an unknown period require a fresh, confirmed stop delay.
                self._below_since = now
            self.state = State.PENDING_STOP
        return self.check(now)

    def reset_meter_baseline(self) -> None:
        """A different meter must never be treated as an energy increment."""
        self._meter_kwh = None

    def update_power(self, now: datetime, watts: float | None) -> list[Outcome]:
        """Feed a new power reading; ``None`` means unavailable/unknown."""
        self._integrate(now)
        if (
            self.session is not None
            and self._power_at is None
            and now > self.session.start
        ):
            self.session.charging_duration_incomplete = True
        self._power_w = watts
        self._power_at = now
        if self.use_connection:
            # A manual stop can end a session without unplugging the car.
            # Resume on the next active power reading, as in power mode.
            if (
                self.session is None
                and self._connected is True
                and watts is not None
                and watts > self.config.threshold_w
            ):
                return self.update_connected(now, True)
            return self.check(now)
        if watts is None:
            return []

        above = watts > self.config.threshold_w
        if self.state is State.IDLE and above:
            self.state = State.PENDING_START
            self.session = ChargeSession.begin(now, self._price)
            if self._odometer_km is not None:
                self.session.set_odometer(self._odometer_km, self._reference_km)
        elif self.state is State.PENDING_START and not above:
            self.state = State.IDLE
            self.session = None
        elif self.state is State.CHARGING and not above:
            self.state = State.PENDING_STOP
            self._below_since = now
        elif self.state is State.PENDING_STOP and above:
            self.state = State.CHARGING
            self._below_since = None
        return self.check(now)

    def update_energy(self, now: datetime, kwh: float | None) -> None:
        """Feed a cumulative meter reading (kWh); ``None`` is ignored."""
        if kwh is None:
            return
        previous, self._meter_kwh = self._meter_kwh, kwh
        if previous is None or not self.use_energy_meter:
            return
        # A decrease means the meter was reset (total_increasing semantics).
        self._add_energy(kwh - previous if kwh >= previous else kwh)

    def update_price(self, now: datetime, price: float | None) -> None:
        """Feed a new EUR/kWh price; ``None`` keeps the last known price."""
        if price is None:
            self._price_stale = True
            return
        self._integrate(now)
        self._price = price
        self._price_stale = False
        if self.session is not None:
            self.session.change_price(now, price)

    def update_odometer(self, now: datetime, km: float | None) -> None:
        """Feed an odometer reading (km); ``None`` is ignored.

        A reading replaces the one taken at the start while charging or
        connected: cloud integrations often refresh only after plugging in.
        Not during the stop delay, when the car may already be driving.
        """
        if km is None:
            return
        self._odometer_km = km
        if self.use_connection and self._connected is not True:
            return
        if self.session is not None and self.state in (
            State.PENDING_START,
            State.CHARGING,
        ):
            self.session.set_odometer(km, self._reference_km)

    def check(self, now: datetime) -> list[Outcome]:
        """Integrate up to ``now`` and apply elapsed start/stop delays."""
        self._integrate(now)
        if self.use_connection:
            if (
                self.session is not None
                and self.state is State.PENDING_STOP
                and self._connected is False
                and self._below_since is not None
                and now - self._below_since >= self.config.stop_delay
            ):
                # Include the stop grace period: final meter updates may arrive
                # during it, and price tranches must not end before they start.
                return self._finalize(now)
            return []
        if self._power_w is None or self.session is None:
            return []
        if (
            self.state is State.PENDING_START
            and now - self.session.start >= self.config.start_delay
        ):
            self.state = State.CHARGING
            return [(SessionEvent.STARTED, self.session)]
        if (
            self.state is State.PENDING_STOP
            and self._below_since is not None
            and now - self._below_since >= self.config.stop_delay
        ):
            return self._finalize(self._below_since)
        return []

    def next_deadline(self) -> datetime | None:
        """When ``check`` must be called for a pending delay to elapse."""
        if self.use_connection:
            if (
                self.state is State.PENDING_STOP
                and self._connected is False
                and self._below_since is not None
            ):
                return self._below_since + self.config.stop_delay
            return None
        if self.state is State.PENDING_START and self.session is not None:
            return self.session.start + self.config.start_delay
        if self.state is State.PENDING_STOP and self._below_since is not None:
            return self._below_since + self.config.stop_delay
        return None

    def force_stop(self, now: datetime) -> list[Outcome]:
        """End the current session immediately (service call)."""
        self._integrate(now)
        if self.state is State.PENDING_START:
            self.state = State.IDLE
            self.session = None
            return []
        if self.session_active:
            end = now if self.use_connection else self._below_since or now
            return self._finalize(end)
        return []

    def reset_totals(self, now: datetime) -> None:
        self.totals = Totals(last_reset=now)

    def add_manual(
        self,
        history: list[ChargeSession],
        now: datetime,
        *,
        start: datetime,
        end: datetime,
        cost: float,
        energy_kwh: float | None = None,
        odometer_km: float | None = None,
    ) -> tuple[list[ChargeSession], ChargeSession]:
        """Record a charge done elsewhere, inserted chronologically in ``history``.

        Its distance is measured from the previous session, and the session
        following it is re-measured from it. Without ``energy_kwh``, the energy
        is estimated as distance * average consumption of the history. The cost
        and count are added to the totals, not the energy: it was not drawn
        from the outlet. Returns the new history and the session.
        """
        if start > now or end < start:
            raise ManualEntryError("invalid_date")
        if self.session is not None and end >= self.session.start:
            raise ManualEntryError("overlaps_session")
        if any(s.start == start for s in history):
            raise ManualEntryError("duplicate_session")
        if cost < 0 or (energy_kwh is not None and energy_kwh <= 0):
            raise ManualEntryError("invalid_value")

        index = sum(1 for s in history if s.start < start)
        previous = history[index - 1] if index else None
        reference = previous.odometer_km if previous else None
        distance = (
            odometer_km - reference
            if odometer_km is not None
            and reference is not None
            and odometer_km >= reference
            else None
        )
        estimated = energy_kwh is None
        if energy_kwh is None:
            consumption = average_consumption(history[:index])
            if not distance or consumption is None:
                raise ManualEntryError("energy_unknown")
            energy_kwh = distance * consumption / 100

        session = ChargeSession.entered(
            start, end, cost, energy_kwh, energy_estimated=estimated
        )
        if odometer_km is not None:
            session.set_odometer(odometer_km, reference)

        following = history[index] if index < len(history) else None
        if following is not None:
            self._remeasure(following, session.odometer_km)
        elif self.last_session is None or self.last_session.start < start:
            # The latest kept charge: the reference for the next session.
            self.last_session = session
            self._reference_km = session.odometer_km
            if self.session is not None and self.session.odometer_km is not None:
                self.session.set_odometer(self.session.odometer_km, odometer_km)

        self.totals.cost += session.cost
        self.totals.count += 1
        return [*history[:index], session, *history[index:]], session

    def _remeasure(self, session: ChargeSession, reference_km: float | None) -> None:
        """Measure the distance of a stored session from a new reference."""
        targets = [session]
        if self.last_session is not None and self.last_session.start == session.start:
            # Restored from another store: a distinct object.
            targets.append(self.last_session)
        for target in targets:
            if target.odometer_km is not None:
                target.set_odometer(target.odometer_km, reference_km)

    def _add_energy(self, kwh: float) -> None:
        if self.session is None or kwh <= 0:
            return
        self.session.add_energy(kwh)
        if self._price is None or self._price_stale:
            self.session.price_estimated = True

    def _integrate(self, now: datetime) -> None:
        if self._power_at is None or now <= self._power_at:
            return
        seconds = (now - self._power_at).total_seconds()
        connected = not self.use_connection or self._connected is not False
        session = self.session
        if connected and session is not None:
            if self._power_w is None:
                session.charging_duration_incomplete = True
            elif (
                session.charging_seconds is not None
                and self._power_w > self.config.threshold_w
            ):
                session.charging_seconds += seconds
        # Keep the existing energy accounting unchanged.
        if (
            not self.use_energy_meter
            and self._power_w is not None
            and self._power_w > 0
            and connected
        ):
            hours = seconds / 3600
            self._add_energy(self._power_w / 1000 * hours)
        self._power_at = now

    def _finalize(self, end: datetime) -> list[Outcome]:
        session = self.session
        assert session is not None
        session.close(end)
        self.state = State.IDLE
        self.session = None
        self._below_since = None
        too_small = (
            session.energy_kwh <= 0
            if self.use_connection
            else session.energy_kwh < self.config.min_energy_kwh
        )
        if too_small:
            return [(SessionEvent.DISCARDED, session)]
        self.last_session = session
        # An unknown odometer invalidates the reference rather than letting the
        # next session count the distance of two charges.
        self._reference_km = session.odometer_km
        self.totals.energy_kwh += session.energy_kwh
        self.totals.cost += session.cost
        self.totals.count += 1
        return [(SessionEvent.ENDED, session)]

    def as_dict(self) -> dict[str, Any]:
        """Serializable snapshot for persistence across restarts."""
        return {
            "state": self.state.value,
            "session": self.session.as_dict() if self.session else None,
            "last_session": self.last_session.as_dict() if self.last_session else None,
            "totals": {
                "energy_kwh": self.totals.energy_kwh,
                "cost": self.totals.cost,
                "count": self.totals.count,
                "last_reset": (
                    self.totals.last_reset.isoformat()
                    if self.totals.last_reset
                    else None
                ),
            },
            "price": self._price,
            "meter_kwh": self._meter_kwh,
            "below_since": self._below_since.isoformat() if self._below_since else None,
            "odometer_km": self._odometer_km,
            "reference_km": self._reference_km,
        }

    def restore(self, data: dict[str, Any]) -> None:
        """Load a snapshot produced by ``as_dict``.

        The power reading is not restored: transitions resume on the next
        ``update_power``.
        """
        self.state = State(data["state"])
        self.session = (
            ChargeSession.from_dict(data["session"]) if data["session"] else None
        )
        if self.session is not None:
            # No power samples were observed while Home Assistant was offline.
            self.session.charging_duration_incomplete = True
        self.last_session = (
            ChargeSession.from_dict(data["last_session"])
            if data["last_session"]
            else None
        )
        totals = data["totals"]
        last_reset = totals.get("last_reset")
        self.totals = Totals(
            energy_kwh=totals["energy_kwh"],
            cost=totals["cost"],
            count=totals["count"],
            last_reset=datetime.fromisoformat(last_reset) if last_reset else None,
        )
        self._price = data["price"]
        self._meter_kwh = data["meter_kwh"]
        self._below_since = (
            datetime.fromisoformat(data["below_since"]) if data["below_since"] else None
        )
        self._odometer_km = data.get("odometer_km")
        self._reference_km = data.get("reference_km")
        if self.session is None:
            self.state = State.IDLE
        elif self.use_connection:
            self.state = State.CHARGING
            self._below_since = None
