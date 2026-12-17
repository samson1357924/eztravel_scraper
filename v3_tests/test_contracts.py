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
    ],
)
def test_invalid(extra):
    values = dict(name="test", origin="TPE", destination="NRT")
    values.update(extra)
    with pytest.raises(ValidationError):
        TaskSpec(**values)
