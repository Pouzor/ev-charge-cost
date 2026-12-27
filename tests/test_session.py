"""Tests for the pure session state machine."""

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.ev_charge_cost.session import (
    ChargeSession,
    DetectionConfig,
    SessionEvent,
    SessionMachine,
    State,
    distance_statistics,
)

T0 = datetime(2026, 10, 30, 21, 0, tzinfo=UTC)
CONFIG = DetectionConfig(
    threshold_w=200,
    start_delay=timedelta(seconds=30),
    stop_delay=timedelta(seconds=120),
    min_energy_kwh=0.1,
)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def meter_machine(price: float | None = 0.25) -> SessionMachine:
    machine = SessionMachine(CONFIG, use_energy_meter=True, price=price)
    machine.update_energy(at(0), 100.0)
    return machine


def events(outcomes):
    return [event for event, _ in outcomes]


def test_brief_spike_does_not_start_a_session():
    machine = meter_machine()
    assert machine.update_power(at(0), 3700) == []
    assert machine.state is State.PENDING_START
    assert machine.update_power(at(10), 0) == []
    assert machine.state is State.IDLE
    assert machine.session is None
    assert machine.check(at(60)) == []


def test_full_session_with_energy_meter():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    assert machine.next_deadline() == at(30)

    started = machine.check(at(30))
    assert events(started) == [SessionEvent.STARTED]
    assert started[0][1].start == at(0)
    assert machine.charging

    machine.update_energy(at(1800), 101.85)
    machine.update_energy(at(3600), 103.70)
    machine.update_power(at(3600), 5)
    assert machine.state is State.PENDING_STOP
    assert machine.next_deadline() == at(3720)
    assert machine.check(at(3700)) == []

    ended = machine.check(at(3720))
    assert events(ended) == [SessionEvent.ENDED]
    session = ended[0][1]
    assert session.end == at(3600)
    assert session.energy_kwh == pytest.approx(3.7)
    assert session.cost == pytest.approx(3.7 * 0.25)
    assert session.duration() == timedelta(hours=1)
    assert machine.state is State.IDLE
    assert machine.last_session is session
    assert machine.totals.count == 1
    assert machine.totals.energy_kwh == pytest.approx(3.7)


def test_short_pause_keeps_session_open():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_power(at(600), 0)
    assert machine.update_power(at(660), 3700) == []
    assert machine.state is State.CHARGING
    assert machine.check(at(900)) == []


def test_energy_meter_reset_counts_new_value():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_energy(at(600), 101.0)
    machine.update_energy(at(1200), 0.5)
    assert machine.session.energy_kwh == pytest.approx(1.5)


def test_energy_outside_session_is_ignored():
    machine = meter_machine()
    machine.update_energy(at(10), 105.0)
    machine.update_power(at(20), 3700)
    machine.update_energy(at(30), 105.2)
    assert machine.session.energy_kwh == pytest.approx(0.2)


def test_price_change_creates_tranches():
    machine = meter_machine(price=0.2516)
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_energy(at(1020), 101.05)
    machine.update_price(at(1020), 0.1802)
    machine.update_energy(at(4000), 105.0)
    machine.update_power(at(4000), 0)
    ((event, session),) = machine.check(at(4120))

    assert event is SessionEvent.ENDED
    assert [t.price for t in session.tranches] == [0.2516, 0.1802]
    assert session.tranches[0].end == at(1020)
    assert session.tranches[1].start == at(1020)
    assert session.tranches[0].energy_kwh == pytest.approx(1.05)
    assert session.tranches[1].energy_kwh == pytest.approx(3.95)
    assert session.cost == pytest.approx(1.05 * 0.2516 + 3.95 * 0.1802)
    assert session.cost == pytest.approx(sum(t.cost for t in session.tranches))


def test_price_change_without_energy_replaces_price():
    machine = meter_machine(price=0.25)
    machine.update_power(at(0), 3700)
    machine.update_price(at(5), 0.18)
    assert len(machine.session.tranches) == 1
    assert machine.session.tranches[0].price == 0.18


def test_unavailable_price_marks_session_estimated():
    machine = meter_machine(price=0.25)
    machine.update_power(at(0), 3700)
    machine.update_price(at(10), None)
    machine.update_energy(at(20), 100.5)
    assert machine.price == 0.25
    assert machine.session.price_estimated
    assert machine.session.cost == pytest.approx(0.125)


def test_unknown_price_is_applied_when_it_arrives():
    machine = meter_machine(price=None)
    machine.update_power(at(0), 3700)
    machine.update_energy(at(20), 101.0)
    machine.update_price(at(30), 0.2)
    assert machine.session.cost == pytest.approx(0.2)
    assert machine.session.price_estimated


def test_session_below_min_energy_is_discarded():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_energy(at(40), 100.05)
    machine.update_power(at(40), 0)
    ((event, _),) = machine.check(at(160))
    assert event is SessionEvent.DISCARDED
    assert machine.last_session is None
    assert machine.totals.count == 0


def test_unavailable_power_freezes_transitions():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_power(at(100), 0)
    machine.update_power(at(110), None)
    assert machine.check(at(1000)) == []
    assert machine.state is State.PENDING_STOP
    machine.update_energy(at(1000), 101)
    ended = machine.update_power(at(1010), 0)
    assert events(ended) == [SessionEvent.ENDED]
    assert ended[0][1].end == at(100)


def test_power_integration_without_meter():
    machine = SessionMachine(CONFIG, use_energy_meter=False, price=0.2)
    machine.update_power(at(0), 3600)
    machine.check(at(30))
    machine.check(at(1800))  # periodic tick, value unchanged
    machine.update_power(at(3600), 1800)
    machine.update_power(at(5400), 0)
    ((event, session),) = machine.check(at(5520))
    assert event is SessionEvent.ENDED
    assert session.energy_kwh == pytest.approx(3.6 + 0.9)
    assert session.cost == pytest.approx(4.5 * 0.2)


def test_power_integration_splits_on_price_change():
    machine = SessionMachine(CONFIG, use_energy_meter=False, price=0.25)
    machine.update_power(at(0), 3600)
    machine.update_price(at(1800), 0.15)
    machine.check(at(3600))
    assert [t.energy_kwh for t in machine.session.tranches] == pytest.approx([1.8, 1.8])


def test_meter_ignored_when_using_power_integration():
    machine = SessionMachine(CONFIG, use_energy_meter=False, price=0.25)
    machine.update_energy(at(0), 100)
    machine.update_power(at(0), 3600)
    machine.update_energy(at(10), 150)
    machine.check(at(10))
    assert machine.session.energy_kwh == pytest.approx(0.01)


def test_force_stop():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_energy(at(600), 101)
    ((event, session),) = machine.force_stop(at(600))
    assert event is SessionEvent.ENDED
    assert session.end == at(600)
    assert machine.state is State.IDLE


def test_force_stop_during_pending_start_drops_session():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    assert machine.force_stop(at(10)) == []
    assert machine.session is None


def test_snapshot_round_trip_resumes_session():
    machine = meter_machine(price=0.25)
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_energy(at(600), 101)
    machine.update_price(at(600), 0.18)

    restored = SessionMachine(CONFIG, use_energy_meter=True)
    restored.restore(machine.as_dict())
    assert restored.state is State.CHARGING
    assert restored.price == 0.18
    assert restored.session.energy_kwh == pytest.approx(1.0)

    # Energy consumed while HA was down is recovered from the meter delta.
    restored.update_energy(at(4000), 104)
    assert restored.check(at(4000)) == []  # power unknown until next reading
    restored.update_power(at(4000), 0)
    ((event, session),) = restored.check(at(4120))
    assert event is SessionEvent.ENDED
    assert session.energy_kwh == pytest.approx(4.0)
    assert len(session.tranches) == 2


def test_summary_payload():
    machine = meter_machine(price=0.25)
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_energy(at(3600), 103.7)
    machine.update_power(at(3600), 0)
    ((_, session),) = machine.check(at(3720))
    summary = session.summary()
    assert summary["duration_s"] == 3600
    assert summary["energy_kwh"] == 3.7
    assert summary["cost"] == 0.93
    assert summary["avg_price"] == 0.25
    assert summary["tranches"][0]["to"] == at(3600).isoformat()


def test_reset_totals_records_reset_time_and_survives_snapshot():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    machine.check(at(30))
    machine.update_energy(at(600), 101)
    machine.force_stop(at(600))
    assert machine.totals.last_reset is None

    machine.reset_totals(at(700))
    assert machine.totals.count == 0
    assert machine.totals.last_reset == at(700)

    restored = SessionMachine(CONFIG, use_energy_meter=True)
    restored.restore(machine.as_dict())
    assert restored.totals.last_reset == at(700)


def test_restore_snapshot_without_last_reset():
    """Snapshots written by v0.1.0 have no last_reset key."""
    machine = meter_machine()
    data = machine.as_dict()
    del data["totals"]["last_reset"]
    restored = SessionMachine(CONFIG, use_energy_meter=True)
    restored.restore(data)
    assert restored.totals.last_reset is None


def _charge(machine: SessionMachine, t: float, kwh: float, odometer=None):
    """Run a full session from ``t`` consuming ``kwh``; return its outcome."""
    if odometer is not None:
        machine.update_odometer(at(t), odometer)
    machine.update_power(at(t), 3700)
    machine.check(at(t + 30))
    machine.update_energy(at(t + 3600), machine._meter_kwh + kwh)
    machine.update_power(at(t + 3600), 0)
    return machine.check(at(t + 3720))


def test_distance_and_consumption_since_previous_charge():
    machine = meter_machine()
    ((_, first),) = _charge(machine, 0, 10, odometer=800)
    assert first.odometer_km == 800
    assert first.distance_km is None
    assert first.kwh_per_100km is None
    assert "distance_km" in first.summary()

    ((_, second),) = _charge(machine, 86400, 22.5, odometer=950)
    assert second.distance_km == 150
    assert second.kwh_per_100km == pytest.approx(15)
    assert second.cost_per_100km == pytest.approx(22.5 * 0.25 / 150 * 100)
    summary = second.summary()
    assert summary["distance_km"] == 150
    assert summary["kwh_per_100km"] == 15
    assert summary["cost_per_100km"] == 3.75


def test_no_odometer_keeps_summary_unchanged():
    machine = meter_machine()
    ((_, session),) = _charge(machine, 0, 10)
    assert session.odometer_km is None
    assert "distance_km" not in session.summary()


def test_odometer_refreshed_while_charging_replaces_stale_reading():
    machine = meter_machine()
    _charge(machine, 0, 10, odometer=800)
    # Stale cloud value at plug-in, refreshed once the car wakes up.
    machine.update_odometer(at(86000), 800)
    machine.update_power(at(86400), 3700)
    machine.check(at(86430))
    assert machine.session.distance_km == 0
    assert machine.session.kwh_per_100km is None
    machine.update_odometer(at(86500), 950)
    assert machine.session.distance_km == 150


def test_odometer_ignored_during_stop_delay():
    machine = meter_machine()
    _charge(machine, 0, 10, odometer=800)
    machine.update_odometer(at(86000), 950)
    machine.update_power(at(86400), 3700)
    machine.check(at(86430))
    machine.update_energy(at(90000), machine._meter_kwh + 20)
    machine.update_power(at(90000), 0)
    # Unplugged and driving before the stop delay elapsed.
    machine.update_odometer(at(90060), 955)
    ((_, session),) = machine.check(at(90120))
    assert session.distance_km == 150
    ((_, third),) = _charge(machine, 172800, 10, odometer=1000)
    assert third.distance_km == 50


def test_unknown_odometer_invalidates_the_reference():
    machine = meter_machine()
    _charge(machine, 0, 10, odometer=800)
    machine._odometer_km = None  # odometer never reported during this one
    ((_, second),) = _charge(machine, 86400, 10)
    assert second.distance_km is None
    ((_, third),) = _charge(machine, 172800, 10, odometer=1100)
    assert third.distance_km is None


def test_discarded_session_keeps_the_reference():
    machine = meter_machine()
    _charge(machine, 0, 10, odometer=800)
    ((event, _),) = _charge(machine, 86400, 0.01, odometer=900)
    assert event is SessionEvent.DISCARDED
    ((_, kept),) = _charge(machine, 172800, 20, odometer=950)
    assert kept.distance_km == 150


def test_decreasing_odometer_gives_no_distance():
    machine = meter_machine()
    _charge(machine, 0, 10, odometer=800)
    ((_, session),) = _charge(machine, 86400, 10, odometer=10)
    assert session.distance_km is None
    ((_, next_one),) = _charge(machine, 172800, 10, odometer=110)
    assert next_one.distance_km == 100


def test_odometer_survives_restore():
    machine = meter_machine()
    _charge(machine, 0, 10, odometer=800)
    machine.update_power(at(86400), 3700)
    machine.update_odometer(at(86410), 950)
    restored = SessionMachine(CONFIG, use_energy_meter=True, price=0.25)
    restored.restore(machine.as_dict())
    assert restored.session.distance_km == 150
    assert restored.last_session.odometer_km == 800
    restored.update_odometer(at(86420), 960)
    assert restored.session.distance_km == 160


def test_sessions_stored_without_odometer_still_load():
    machine = meter_machine()
    ((_, session),) = _charge(machine, 0, 10)
    data = session.as_dict()
    del data["odometer_km"], data["distance_km"]
    assert ChargeSession.from_dict(data).distance_km is None


def connected_machine() -> SessionMachine:
    machine = SessionMachine(
        CONFIG, use_energy_meter=True, price=0.25, use_connection=True
    )
    machine.update_energy(at(0), 100.0)
    return machine


def test_connection_keeps_charge_and_preheating_in_one_session():
    machine = connected_machine()
    machine.update_power(at(0), 0)
    assert events(machine.update_connected(at(0), True)) == [SessionEvent.STARTED]
    assert machine.session_active
    assert not machine.charging
    machine.update_power(at(60), 3700)
    assert machine.charging
    machine.update_energy(at(600), 102.0)
    machine.update_power(at(600), 0)
    assert machine.session_active
    assert not machine.charging
    assert machine.check(at(3600)) == []
    machine.update_price(at(3600), 0.30)
    machine.update_power(at(7200), 4000)
    machine.update_energy(at(7800), 102.69)
    machine.update_power(at(7800), 0)
    assert machine.update_connected(at(8000), False) == []
    assert machine.next_deadline() == at(8120)
    # A late meter reading still belongs to the session.
    machine.update_energy(at(8060), 102.70)
    ((event, session),) = machine.check(at(8120))
    assert event is SessionEvent.ENDED
    assert session.energy_kwh == pytest.approx(2.70)
    assert session.cost == pytest.approx(0.71)
    assert machine.totals.count == 1
    assert not machine.session_active


def test_unknown_connection_does_not_finalize():
    machine = connected_machine()
    machine.update_connected(at(0), True)
    machine.update_energy(at(60), 101.0)
    machine.update_connected(at(120), False)
    machine.update_connected(at(130), None)
    assert machine.next_deadline() is None
    assert machine.check(at(600)) == []
    machine.update_connected(at(610), True)
    assert machine.check(at(900)) == []
    assert machine.session_active


def test_connection_restore_during_a_pause():
    machine = connected_machine()
    machine.update_connected(at(0), True)
    machine.update_energy(at(60), 101.0)
    restored = connected_machine()
    restored.restore(machine.as_dict())
    restored.update_energy(at(100), 101.5)
    restored.update_power(at(100), 0)
    assert restored.update_connected(at(100), True) == []
    assert restored.check(at(1000)) == []
    assert restored.session.energy_kwh == pytest.approx(1.5)
    assert restored.session_active
    assert not restored.charging


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("connected", [False, True])
def test_connected_odometer_refresh_after_unknown_connection(restart, connected):
    machine = connected_machine()
    machine.update_odometer(at(0), 3900)
    machine.update_connected(at(0), True)
    machine.update_energy(at(60), 101.0)
    machine.update_connected(at(120), False)
    machine.check(at(240))

    machine.update_connected(at(600), True)
    machine.update_energy(at(660), 102.0)
    assert machine.session.distance_km == 0
    if restart:
        snapshot = machine.as_dict()
        machine = connected_machine()
        machine.restore(snapshot)
    else:
        machine.update_connected(at(700), None)

    machine.update_odometer(at(720), 3950)
    assert machine.session.distance_km == 0
    assert machine.update_connected(at(730), connected) == []
    session = machine.session
    if not connected:
        ((event, session),) = machine.check(at(850))
        assert event is SessionEvent.ENDED
    assert session.distance_km == (50 if connected else 0)
    assert session.energy_kwh == 1
    assert session.cost == 0.25


def test_connected_empty_session_discarded_but_small_consumption_kept():
    machine = connected_machine()
    machine.update_connected(at(0), True)
    machine.update_connected(at(30), False)
    assert events(machine.check(at(150))) == [SessionEvent.DISCARDED]
    assert machine.totals.count == 0
    machine.update_connected(at(180), True)
    machine.update_energy(at(200), 100.02)
    machine.update_connected(at(240), False)
    assert events(machine.check(at(360))) == [SessionEvent.ENDED]
    assert machine.totals.energy_kwh == pytest.approx(0.02)


def test_connected_meter_source_rebase_preserves_accumulated_energy():
    machine = connected_machine()
    machine.update_connected(at(0), True)
    machine.update_energy(at(60), 101.0)
    machine.reset_meter_baseline()
    machine.update_energy(at(70), 883.556)
    machine.update_energy(at(80), 884.056)
    assert machine.session.energy_kwh == pytest.approx(1.5)


def test_connected_mode_ignores_odometer_after_unplug():
    machine = connected_machine()
    machine.update_odometer(at(0), 3900)
    machine.update_connected(at(0), True)
    machine.update_energy(at(60), 101.0)
    machine.update_connected(at(120), False)
    machine.update_odometer(at(150), 3910)
    ((event, session),) = machine.check(at(240))
    assert event is SessionEvent.ENDED
    assert session.odometer_km == 3900


def test_charging_duration_and_live_totals_include_preconditioning():
    machine = connected_machine()
    machine.update_power(at(0), 0)
    machine.update_connected(at(0), True)
    assert machine.active_session.avg_price is None
    machine.update_power(at(60), 3700)
    machine.update_energy(at(600), 102.0)
    machine.update_power(at(600), 0)
    assert machine.active_session.charging_seconds == 540
    assert machine.total_energy_including_active == pytest.approx(2)
    assert machine.total_cost_including_active == pytest.approx(0.5)
    machine.update_price(at(3600), 0.30)
    machine.update_power(at(7200), 4000)
    machine.update_energy(at(7800), 102.7)
    machine.update_power(at(7800), 0)
    assert machine.active_session.charging_seconds == 1140
    assert machine.active_session.avg_price == pytest.approx(0.71 / 2.7)
    machine.update_connected(at(8000), False)
    ((event, session),) = machine.check(at(8120))
    assert event is SessionEvent.ENDED
    assert session.charging_seconds == 1140
    assert session.duration().total_seconds() == 8120
    assert not session.charging_duration_incomplete
    assert machine.total_energy_including_active == pytest.approx(2.7)
    assert machine.total_cost_including_active == pytest.approx(0.71)
    assert machine.active_session is None


def test_charging_duration_power_mode_excludes_pause_and_stop_delay():
    machine = SessionMachine(CONFIG, use_energy_meter=False, price=0.25)
    machine.update_power(at(0), 3600)
    machine.check(at(30))
    machine.update_power(at(300), 0)
    machine.update_power(at(360), 3600)
    machine.update_power(at(660), 0)
    ((event, session),) = machine.check(at(780))
    assert event is SessionEvent.ENDED
    assert session.charging_seconds == 600
    assert session.duration().total_seconds() == 660
    assert session.energy_kwh == pytest.approx(0.6)
    assert session.cost == pytest.approx(0.15)


def test_duration_survives_restart_but_marks_unobserved_time_incomplete():
    machine = connected_machine()
    machine.update_power(at(0), 0)
    machine.update_connected(at(0), True)
    machine.update_power(at(10), 3700)
    machine.check(at(100))
    restored = connected_machine()
    restored.restore(machine.as_dict())
    restored.update_power(at(200), 3700)
    restored.update_connected(at(200), True)
    restored.update_power(at(300), 0)
    assert restored.active_session.charging_seconds == 190
    assert restored.active_session.charging_duration_incomplete


def test_legacy_and_manual_sessions_have_unknown_charging_duration():
    session = ChargeSession.begin(at(0), 0.25)
    session.add_energy(2)
    old = session.as_dict()
    del old["charging_seconds"], old["charging_duration_incomplete"]
    restored = ChargeSession.from_dict(old)
    assert restored.charging_seconds is None
    assert restored.energy_kwh == 2
    assert restored.cost == 0.5
    assert restored.summary()["charging_duration_incomplete"]
    manual = ChargeSession.entered(at(0), at(300), 2, 4)
    assert manual.charging_seconds is None


def test_unknown_power_does_not_invent_duration():
    machine = connected_machine()
    machine.update_power(at(0), 0)
    machine.update_connected(at(0), True)
    machine.update_power(at(60), 3700)
    machine.update_power(at(120), None)
    machine.check(at(240))
    machine.update_power(at(300), 3700)
    machine.update_power(at(360), 0)
    assert machine.active_session.charging_seconds == 120
    assert machine.active_session.charging_duration_incomplete


def test_live_totals_do_not_count_pending_or_double_count_finished_session():
    machine = meter_machine()
    machine.update_power(at(0), 3700)
    machine.update_energy(at(10), 101)
    assert machine.total_energy_including_active == 0
    machine.check(at(30))
    assert machine.total_energy_including_active == 1
    assert machine.total_cost_including_active == 0.25
    machine.update_power(at(60), 0)
    machine.check(at(180))
    assert machine.total_energy_including_active == 1
    assert machine.total_cost_including_active == 0.25
    assert machine.totals.count == 1


def _recorded_session(
    distance, energy, cost, *, energy_estimated=False, price_estimated=False
):
    """Build a completed measured or manually entered session."""
    session = ChargeSession.entered(
        at(0), at(60), cost, energy, energy_estimated=energy_estimated
    )
    session.distance_km = distance
    session.price_estimated = price_estimated
    return session


def test_distance_statistics_are_weighted():
    sessions = [
        _recorded_session(20, 6.4, 1.7),
        _recorded_session(100, 18, 4),
        _recorded_session(80, 14, 3.6),
    ]
    energy = distance_statistics(sessions, cost=False)
    cost = distance_statistics(sessions, cost=True)
    assert energy.count == cost.count == 3
    assert energy.distance_km == cost.distance_km == 200
    assert energy.per_100km == pytest.approx(19.2)
    assert cost.per_100km == pytest.approx(4.65)


def test_distance_statistics_include_known_stationary_energy_and_skip_unknown():
    sessions = [
        _recorded_session(100, 18, 4),
        _recorded_session(0, 2, 0.6),
        _recorded_session(None, 100, 100),
        _recorded_session(-10, 100, 100),
        ChargeSession.begin(at(100), 0.3),
    ]
    energy = distance_statistics(sessions, cost=False)
    cost = distance_statistics(sessions, cost=True)
    assert energy.count == cost.count == 2
    assert energy.per_100km == pytest.approx(20)
    assert cost.per_100km == pytest.approx(4.6)


def test_distance_statistics_filter_estimates_by_metric():
    sessions = [
        _recorded_session(100, 18, 4),
        _recorded_session(100, 99, 5, energy_estimated=True),
        _recorded_session(50, 10, 99, price_estimated=True),
    ]
    unknown_price = _recorded_session(50, 10, 2)
    unknown_price.tranches[0].price = None
    sessions.append(unknown_price)
    energy = distance_statistics(sessions, cost=False)
    cost = distance_statistics(sessions, cost=True)
    assert energy.count == 3
    assert energy.per_100km == pytest.approx(19)
    assert cost.count == 2
    assert cost.per_100km == pytest.approx(4.5)


def test_distance_statistics_use_last_ten_eligible_sessions():
    sessions = [_recorded_session(100, 99, 99)]
    sessions += [_recorded_session(100, 20, 5) for _ in range(10)]
    sessions += [_recorded_session(None, 100, 100)]
    recent = distance_statistics(sessions, cost=True, limit=10)
    total = distance_statistics(sessions, cost=True)
    assert recent.count == 10
    assert recent.per_100km == pytest.approx(5)
    assert total.count == 11
    assert total.per_100km == pytest.approx(149 / 11)


def test_distance_statistics_unknown_without_distance():
    zero = _recorded_session(0, 1, 0.3)
    assert distance_statistics([], cost=False).per_100km is None
    assert distance_statistics([zero], cost=True).per_100km is None
    assert distance_statistics([zero], cost=False).amount == 1
