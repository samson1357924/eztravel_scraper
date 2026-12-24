"""Exercise the scheduler with a fake wall clock and an actual restart file."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

import cli_policy
from timing_policy import SlotSampler


ON = (True, 0.025, 120)
OFF = (False, 0.025, 120)
START = datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def isolated_scheduler_paths(tmp_path, monkeypatch):
    # Import lazily so collection never opens the default scheduler log.
    monkeypatch.setenv("SCHEDULER_LOG_PATH", str(tmp_path / "schedule.log"))
    monkeypatch.setenv("SCHEDULER_STATE_PATH", str(tmp_path / "state"))


def scheduler(tmp_path, *values):
    import run_schedule

    draws = iter(values)
    return run_schedule.NominalSchedule(tmp_path / "slots", SlotSampler(lambda a, b: next(draws)))


def test_no_drift_over_midnight(tmp_path):
    slots = scheduler(tmp_path, -45, 45, -45)
    assert slots.start(START, 30, True)
    for n, offset in enumerate((-45, 45, -45), 1):
        target = START + n * 1800 + offset
        assert not slots.claim(target - 1, 30, ON, 0)
        assert slots.claim(target, 30, ON, 0)
        assert slots.nominal == START + (n + 1) * 1800


def test_restart_redraw_without_duplicate_or_persisted_target(tmp_path):
    slots = scheduler(tmp_path, 42)
    slots.start(START, 30, True)
    assert not slots.claim(START + 1801, 30, ON, 0)
    assert json.loads(slots.path.read_text()) == {"nominal": START + 1800, "minutes": 30, "last_dispatch": START}
    restarted = scheduler(tmp_path, -45)
    assert not restarted.start(START + 1802, 30, True)
    assert restarted.claim(START + 1802, 30, ON, 0)
    again = scheduler(tmp_path, -45)
    assert not again.start(START + 1803, 30, True)
    assert not again.claim(START + 1803, 30, ON, 0)
    again.path.write_text('{"nominal": 123, "minutes": false}')
    with pytest.raises(ValueError):
        scheduler(tmp_path).start(START, 30, True)


def test_early_restart_skip_expired_and_disable(tmp_path):
    slots = scheduler(tmp_path, -45)
    slots.start(START, 30, True)
    assert slots.claim(START + 1755, 30, ON, 0)
    again = scheduler(tmp_path, 39, 44)
    assert not again.start(START + 1756, 30, True)
    assert not again.claim(START + 1756, 30, ON, 0)
    assert not again.claim(START + 5450, 30, ON, 0)
    assert again.nominal == START + 7200
    assert again.claim(START + 7200, 30, OFF, 0)


def test_legacy_off_and_hot_enable(tmp_path):
    slots = scheduler(tmp_path, 10)
    assert slots.start(START, 30, False)
    assert not slots.path.exists()
    assert not slots.claim(START + 10, 30, ON, START + 1800)
    assert slots.target == START + 1810
    assert slots.claim(START + 3601, 30, (True, 0, 120), 0)
    assert slots.nominal == START + 5400


def test_timeout_uses_upper_bound():
    import run_schedule


    cfg = SimpleNamespace(START_DATE="2026-06-01", END_DATE="2026-06-30")
    before = run_schedule._compute_job_timeout_seconds(cfg)
    cfg.REQUEST_JITTER_ENABLED = True
    assert run_schedule._compute_job_timeout_seconds(cfg) == before + 30
    cfg.REQUEST_DELAY_MIN_SECONDS = 5
    with pytest.raises(ValueError):
        cli_policy.request_jitter(cfg)
    with pytest.raises(ValueError):
        cli_policy.schedule_jitter(SimpleNamespace(SCHEDULE_JITTER_ENABLED=1))


@pytest.mark.parametrize("interval,short", [(5, False), (1, True)])
def test_minimum_dispatch_gap_survives_restart_and_disable(tmp_path, monkeypatch, interval, short):
    monkeypatch.setenv("EZTRAVEL_ALLOW_SHORT_INTERVAL", "1" if short else "0")
    step = interval * 60
    options = True, 0.25, 3600
    slots = scheduler(tmp_path, step / 4, -step / 4)
    assert slots.start(START, interval, True)
    assert slots.claim(START + 1.25 * step, interval, options, 0)
    assert not slots.claim(START + 1.75 * step, interval, options, 0)
    restarted = scheduler(tmp_path, -step / 4)
    assert not restarted.start(START + 1.8 * step, interval, True)
    assert not restarted.claim(START + 1.8 * step, interval, options, 0)
    assert not restarted.claim(START + 2 * step, interval, OFF, 0)
    assert restarted.claim(START + 2.25 * step, interval, OFF, 0)
    assert restarted.nominal == START + 3 * step


def test_dispatch_floor_on_first_early_draw_and_delayed_poll(tmp_path, monkeypatch):
    monkeypatch.delenv("EZTRAVEL_ALLOW_SHORT_INTERVAL", raising=False)
    slots = scheduler(tmp_path, -7.5, -7.5)
    assert slots.start(START, 5, True)
    assert not slots.claim(START + 293, 5, ON, 0)
    assert slots.claim(START + 301, 5, ON, 0)
    assert not slots.claim(START + 600, 5, ON, 0)
    assert slots.claim(START + 601, 5, ON, 0)
    assert slots.nominal == START + 900


@pytest.mark.parametrize("key,value", [
    ("SCHEDULE_JITTER_RATIO", -1), ("SCHEDULE_JITTER_MAX_SECONDS", float("inf")),
    ("REQUEST_DELAY_MIN_SECONDS", 5), ("REQUEST_DELAY_MAX_SECONDS", False),
])
def test_disabled_python_bounds_are_validated_like_json(key, value):
    check = cli_policy.request_jitter if key.startswith("REQUEST") else cli_policy.schedule_jitter
    with pytest.raises(ValueError):
        check(SimpleNamespace(**{key: value}))


def run_loop(tmp_path, monkeypatch, ticks, *, enabled=False, interval=30):
    """Drive the real schedule.Job and main loop without starting a child."""
    from datetime import timedelta
    import run_schedule

    now = START
    ticks = iter(ticks)
    dispatched = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now, tz)

    def advance(_delay):
        nonlocal now
        try:
            now = START + next(ticks)
        except StopIteration:
            raise KeyboardInterrupt from None

    def settings():
        hot = now >= START + 1801
        return SimpleNamespace(
            SCHEDULE_INTERVAL_MINUTES=interval if hot else 30,
            SCHEDULE_JITTER_ENABLED=enabled or hot,
            SCHEDULE_JITTER_RATIO=0.25,
            SCHEDULE_JITTER_MAX_SECONDS=3600,
        )

    schedule = run_schedule.schedule
    registry = schedule.Scheduler()
    for name in ("every", "run_pending", "cancel_job", "jobs"):
        monkeypatch.setattr(schedule, name, getattr(registry, name))
    monkeypatch.setattr(schedule, "datetime", SimpleNamespace(datetime=Clock, timedelta=timedelta))
    monkeypatch.setattr(run_schedule, "time", SimpleNamespace(time=lambda: now, sleep=advance))
    monkeypatch.setattr(run_schedule, "initialize_cli", lambda: run_schedule.EXIT_OK)
    monkeypatch.setattr(run_schedule, "INTERVAL_MINUTES", 30)
    monkeypatch.setattr(run_schedule, "_initial_jitter", ON if enabled else OFF)
    monkeypatch.setattr(run_schedule, "_SAFETY_STOPPED", False)
    monkeypatch.setattr(run_schedule, "_PENDING_ROLLBACK_JOBS", [])
    monkeypatch.setattr(run_schedule, "STATE_PATH", tmp_path / "state")
    monkeypatch.setattr(run_schedule, "job", lambda: dispatched.append(now - START))
    monkeypatch.setattr(run_schedule.sanitize_util, "get_config", settings)
    monkeypatch.setattr(run_schedule.sanitize_util, "config_source_changed", lambda: False)
    monkeypatch.setattr(run_schedule.timing_policy, "SlotSampler", lambda: SlotSampler(lambda low, high: low))
    with pytest.raises(SystemExit) as stopped:
        run_schedule.main()
    assert stopped.value.code == 0
    assert not registry.jobs
    return dispatched, json.loads((tmp_path / "state.slots").read_text())


@pytest.mark.parametrize("minutes", [5, 1])
def test_main_reschedule_and_hot_enable_keep_last_ordinary_dispatch(tmp_path, monkeypatch, minutes):
    monkeypatch.setenv("EZTRAVEL_ALLOW_SHORT_INTERVAL", "1" if minutes == 1 else "0")
    step = minutes * 60
    # Dispatch the ordinary job, then replace it one second later. The new
    # job has no last_run and its earliest possible draw is below the floor.
    ticks = [1800, 1801, 1801 + step * 0.75, 1800 + step - 1, 1800 + step]
    calls, state = run_loop(tmp_path, monkeypatch, ticks, interval=minutes)
    assert calls == [0, 1800, 1800 + step]
    assert state == {"minutes": minutes, "nominal": START + 1801 + 2 * step,
                     "last_dispatch": START + 1800 + step}


def test_zero_width_across_multiple_rounds_keeps_only_latest_nominal(tmp_path):
    slots = scheduler(tmp_path)
    assert slots.start(START, 30, True)
    zero = True, 0, 120
    late = START + 8 * 1800 + 120
    assert slots.claim(late, 30, zero, 0)
    assert slots.nominal == START + 9 * 1800
    assert not slots.claim(late, 30, zero, 0)
    restarted = scheduler(tmp_path)
    assert not restarted.start(late, 30, True)
    assert not restarted.claim(late, 30, zero, 0)
    assert restarted.claim(START + 9 * 1800, 30, zero, 0)


@pytest.mark.parametrize("directory", [False, True])
def test_main_does_not_dispatch_when_slot_sync_fails(tmp_path, monkeypatch, directory):
    import os
    import stat

    sync = os.fsync
    attempts = []

    def fail_next_save(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode) == directory:
            attempts.append(fd)
            if len(attempts) == 2:
                raise OSError("simulated storage failure")
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail_next_save)
    calls, state = run_loop(tmp_path, monkeypatch, [1800], enabled=True)
    assert len(attempts) == 2
    assert calls == [0]
    # A directory sync error occurs after atomic replacement. Never revert
    # the visible reservation or launch on an unconfirmed commit.
    assert state["nominal"] == START + (3600 if directory else 1800)


def test_late_wake_coalesces_spacing_floor_in_next_window(tmp_path, monkeypatch):
    monkeypatch.delenv("EZTRAVEL_ALLOW_SHORT_INTERVAL", raising=False)
    slots = scheduler(tmp_path, 0, 0, 7.5)
    assert slots.start(START, 5, True)
    assert not slots.claim(START + 299, 5, ON, 0)
    assert slots.claim(START + 599, 5, ON, 0)
    assert not slots.claim(START + 600, 5, ON, 0)
    assert slots.target == START + 899
    # A late poll lands in the next window. Don't draw again and delay
    # until 907.5, or leave nominal 900 unconsumed after dispatch.
    assert slots.claim(START + 901, 5, ON, 0)
    assert slots.nominal == START + 1200
    assert not slots.claim(START + 902, 5, ON, 0)
    assert slots.target == START + 1207.5


@pytest.mark.parametrize("lag", [0, 1])
def test_spacing_across_nominal_on_hot_enable_after_clock_rollback(tmp_path, monkeypatch, lag):
    monkeypatch.delenv("EZTRAVEL_ALLOW_SHORT_INTERVAL", raising=False)
    slots = scheduler(tmp_path, 0, 7.5)
    assert slots.start(START, 30, False)
    # The clock moved back 301 seconds before enabling a 5-minute cadence.
    first = START - 1
    assert not slots.claim(first - 300, 5, ON, first)
    assert slots.target == START + 300
    if lag:
        slots = scheduler(tmp_path, 7.5, 7.5)
        assert not slots.start(START + 299, 5, True)
    assert not slots.claim(START + 299, 5, ON, first)
    assert slots.claim(START + 300 + lag, 5, ON, first)
    assert slots.nominal == START + 599
    restarted = scheduler(tmp_path, 0)
    assert not restarted.start(START + 302, 5, True)
    assert not restarted.claim(START + 302, 5, ON, 0)
    assert restarted.nominal == START + 599


@pytest.mark.parametrize("options", [ON, OFF])
@pytest.mark.parametrize("lag", [0, 1])
def test_clock_rollback_consumes_all_elapsed_rounds_once(tmp_path, monkeypatch, options, lag):
    monkeypatch.delenv("EZTRAVEL_ALLOW_SHORT_INTERVAL", raising=False)
    slots = scheduler(tmp_path, 0, 45)
    assert slots.start(START, 5, True)
    # The clock rolls back across four 30-minute slots at an interval change.
    first = START - 4 * 1800
    assert not slots.claim(first - 1800, 30, options, first)
    assert not slots.claim(START + 299, 30, options, first)
    wake = START + 300 + lag
    assert slots.claim(wake, 30, options, first)
    assert slots.nominal == START + 1800
    restarted = scheduler(tmp_path, 0)
    assert not restarted.start(wake + 1, 30, options[0])
    assert not restarted.claim(wake + 300, 30, options, first)
    assert restarted.claim(START + 1800, 30, options, first)
    assert restarted.nominal == START + 3600
