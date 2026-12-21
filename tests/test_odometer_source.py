"""Regression tests for changing the configured odometer sensor."""

from datetime import UTC, datetime, timedelta

from custom_components.ev_charge_cost.session import (
    ChargeSession,
    DetectionConfig,
    ManualEntryError,
    SessionEvent,
    SessionMachine,
)

T0 = datetime(2026, 12, 12, 5, tzinfo=UTC)
CONFIG = DetectionConfig(200, timedelta(seconds=30), timedelta(seconds=120), 0.1)
RANGE = "sensor.remaining_range"
MILEAGE = "sensor.odometer"


def at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def machine(source: str | None = MILEAGE) -> SessionMachine:
    tracker = SessionMachine(
        CONFIG, use_energy_meter=True, price=0.25, odometer_entity=source
    )
    tracker.update_energy(at(0), 100)
    return tracker


def charge(tracker: SessionMachine, t: int, meter: float, km: float) -> ChargeSession:
    tracker.update_odometer(at(t), km)
    tracker.update_power(at(t), 3700)
    tracker.check(at(t + 30))
    tracker.update_energy(at(t + 3600), meter)
    tracker.update_power(at(t + 3600), 0)
    ((event, session),) = tracker.check(at(t + 3720))
    assert event is SessionEvent.ENDED
    return session


def test_switch_from_range_to_mileage():
    original = machine(RANGE)
    first = charge(original, 0, 110, 165)
    replacement = machine()
    replacement.restore(original.as_dict())
    assert replacement.last_session.as_dict() == first.as_dict()

    second = charge(replacement, 86400, 115, 3694)
    assert second.odometer_km == 3694
    assert second.distance_km is None
    assert second.kwh_per_100km is None
    assert second.cost_per_100km is None
    assert replacement.totals.energy_kwh == 15
    assert replacement.totals.cost == 3.75
    assert replacement.totals.count == 2

    third = charge(replacement, 172800, 125, 3748)
    assert third.distance_km == 54


def test_same_source_and_legacy_snapshot_keep_reference():
    original = machine()
    charge(original, 0, 110, 3694)
    saved = original.as_dict()
    for legacy in (False, True):
        snapshot = saved.copy()
        if legacy:
            snapshot.pop("odometer_entity")
            snapshot.pop("odometer_generation")
        restored = machine()
        restored.restore(snapshot)
        second = charge(restored, 86400, 120, 3748)
        assert second.distance_km == 54


def test_removing_and_readding_same_source_resets_reference():
    original = machine()
    charge(original, 0, 110, 3694)

    removed = machine(None)
    removed.restore(original.as_dict())
    assert removed.as_dict()["odometer_km"] is None
    assert removed.as_dict()["reference_km"] is None

    restored = machine()
    restored.restore(removed.as_dict())
    assert charge(restored, 86400, 120, 3748).distance_km is None
    assert charge(restored, 172800, 130, 3795).distance_km == 47


def test_switch_mid_session_preserves_energy_and_cost():
    original = machine(RANGE)
    charge(original, 0, 110, 100)
    original.update_odometer(at(86400), 165)
    original.update_power(at(86400), 3700)
    original.check(at(86430))
    original.update_energy(at(86500), 112)

    restored = machine()
    restored.restore(original.as_dict())
    assert restored.session is not None
    assert restored.session.energy_kwh == 2
    assert restored.session.cost == 0.5
    assert restored.session.odometer_km is None
    assert restored.session.distance_km is None

    restored.update_odometer(at(86501), 3694)
    restored.update_power(at(86501), 3700)
    restored.update_energy(at(86600), 115)
    restored.update_power(at(86600), 0)
    ((_, session),) = restored.check(at(86720))
    assert session.energy_kwh == 5
    assert session.cost == 1.25
    assert session.odometer_km == 3694
    assert session.distance_km is None


def test_invalid_readings_do_not_overwrite_valid_odometer():
    tracker = machine()
    charge(tracker, 0, 110, 3694)
    tracker.update_odometer(at(86400), 3748)
    tracker.update_power(at(86400), 3700)
    tracker.check(at(86430))
    for value in (None, -1, float("nan"), float("inf"), -float("inf")):
        tracker.update_odometer(at(86500), value)
        assert tracker.session is not None
        assert tracker.session.odometer_km == 3748
        assert tracker.session.distance_km == 54
        assert tracker.as_dict()["odometer_km"] == 3748


def test_manual_charge_does_not_remeasure_old_source_history():
    original = machine(RANGE)
    first = charge(original, 0, 110, 100)
    second = charge(original, 86400, 120, 165)
    restored = machine()
    restored.restore(original.as_dict())

    history, manual = restored.add_manual(
        [first, second],
        at(172800),
        start=at(43200),
        end=at(43300),
        cost=1,
        energy_kwh=5,
        odometer_km=3694,
    )
    assert len(history) == 3
    assert manual.distance_km is None
    assert second.distance_km == 65
    assert restored.last_session.distance_km == 65
    assert charge(restored, 172800, 130, 3748).distance_km is None


def test_invalid_manual_odometer_is_rejected():
    tracker = machine()
    for value in (-1, float("nan"), float("inf")):
        try:
            tracker.add_manual(
                [],
                at(3600),
                start=at(0),
                end=at(1800),
                cost=1,
                energy_kwh=5,
                odometer_km=value,
            )
        except ManualEntryError as error:
            assert error.code == "invalid_value"
        else:
            raise AssertionError("Invalid manual odometer accepted")
    assert tracker.totals.count == 0
