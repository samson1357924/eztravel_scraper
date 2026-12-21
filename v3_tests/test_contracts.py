from datetime import datetime, timezone
import pytest
from pydantic import ValidationError
from backend.contracts import TaskSpec


def test_rolling_and_immutable():
    task = TaskSpec(name=" test ", origin="TPE", destination="NRT", rolling_days=2)
    assert task.name == "test"
    assert tuple(
        map(str, task.dates(datetime(2025, 1, 1, 17, tzinfo=timezone.utc)))
    ) == ("2025-01-02", "2025-01-03")
    with pytest.raises(ValidationError):
        task.name = "changed"


@pytest.mark.parametrize(
    "extra",
    [
        dict(rolling_days=2, start_date="2025-01-01"),
        dict(rolling_days=63),
        dict(rolling_days=True),
        dict(rolling_days=2, interval_minutes="60"),
        dict(rolling_days=2, origin="bad"),
        dict(rolling_days=2, enabled=1),
        dict(start_date="2025-1-1", end_date="2025-01-02"),
        dict(rolling_days=2, alert_ttl_minutes=0),
        dict(rolling_days=2, alert_ttl_minutes=10081),
        dict(rolling_days=2, alert_ttl_minutes=True),
        dict(rolling_days=2, alert_ttl_minutes="60"),
    ],
)
def test_invalid(extra):
    values = dict(name="test", origin="TPE", destination="NRT")
    values.update(extra)
    with pytest.raises(ValidationError):
        TaskSpec(**values)


@pytest.mark.parametrize("ttl", [1, 10080])
def test_alert_ttl_minutes_boundaries_accepted(ttl):
    spec = TaskSpec(
        name="test",
        origin="TPE",
        destination="NRT",
        rolling_days=2,
        alert_ttl_minutes=ttl,
    )
    assert spec.alert_ttl_minutes == ttl


def test_alert_fresh_validates_now_and_stored_timestamps():
    spec = TaskSpec(name="test", origin="TPE", destination="NRT", rolling_days=2)
    now = datetime(2025, 1, 2, 12, tzinfo=timezone.utc)
    row = {"departure_date": "2025-01-03", "observed_at": "2025-01-02T11:00:00+00:00"}
    assert spec.alert_fresh(row, now, created_at="2025-01-02T11:30:00+00:00")
    with pytest.raises(ValueError, match="timezone-aware"):
        spec.alert_fresh(row, now.replace(tzinfo=None))
    assert not spec.alert_fresh(
        {**row, "observed_at": "2025-01-02T11:00:00"}, now
    )
    assert not spec.alert_fresh(row, now, created_at="2025-01-02T11:30:00")


@pytest.mark.parametrize("mode,interval,valid", [
    ("detail", 4, False), ("detail", 5, True), ("detail", 15, True),
    ("detail", 60, True), ("calendar", 5, False),
    ("calendar", 15, False), ("calendar", 60, True),
])
def test_interval_boundaries(mode, interval, valid):
    values = dict(name="test", origin="TPE", destination="NRT",
                  rolling_days=2, mode=mode, interval_minutes=interval)
    if valid:
        assert TaskSpec(**values).interval_minutes == interval
    else:
        with pytest.raises(ValidationError):
            TaskSpec(**values)


def test_interval_default_remains_60():
    assert TaskSpec(name="test", origin="TPE", destination="NRT", rolling_days=2).interval_minutes == 60
