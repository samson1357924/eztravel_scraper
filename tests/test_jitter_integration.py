"""Exercise the scheduler with a fake wall clock and an actual restart file."""
from datetime import datetime, timezone
import json
from types import SimpleNamespace

import pytest

import cli_policy
import run_schedule
from timing_policy import SlotSampler


ON = (True, 0.025, 120)
OFF = (False, 0.025, 120)
START = datetime(2026, 12, 31, 23, 30, tzinfo=timezone.utc).timestamp()


def scheduler(tmp_path, *values):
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
    assert json.loads(slots.path.read_text()) == {"nominal": START + 1800, "minutes": 30}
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
    cfg = SimpleNamespace(START_DATE="2026-06-01", END_DATE="2026-06-30")
    before = run_schedule._compute_job_timeout_seconds(cfg)
    cfg.REQUEST_JITTER_ENABLED = True
    assert run_schedule._compute_job_timeout_seconds(cfg) == before + 30
    cfg.REQUEST_DELAY_MIN_SECONDS = 5
    with pytest.raises(ValueError):
        cli_policy.request_jitter(cfg)
    with pytest.raises(ValueError):
        cli_policy.schedule_jitter(SimpleNamespace(SCHEDULE_JITTER_ENABLED=1))
