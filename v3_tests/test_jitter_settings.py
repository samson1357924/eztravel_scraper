import pytest
from pydantic import ValidationError

from backend.contracts import TaskSpec, PreservedSettingsError


def task(**values):
    return TaskSpec(name="test", origin="TPE", destination="KIX", rolling_days=7, **values)


def test_defaults_and_preservation_on_older_client_update():
    previous = task(schedule_jitter_enabled=True, schedule_jitter_ratio=0.1,
                    request_jitter_enabled=True, request_delay_min_seconds=2,
                    request_delay_max_seconds=3)
    updated = task().preserve_enrichment(previous)
    assert updated.schedule_jitter_enabled and updated.schedule_jitter_ratio == 0.1
    assert updated.request_jitter_enabled and updated.request_delay_min_seconds == 2
    assert updated.request_delay_max_seconds == 3
    assert not task(schedule_jitter_enabled=False).preserve_enrichment(previous).schedule_jitter_enabled


@pytest.mark.parametrize("field,value", [
    ("schedule_jitter_enabled", 1), ("schedule_jitter_ratio", -0.1),
    ("schedule_jitter_ratio", 0.251), ("schedule_jitter_max_seconds", 3601),
    ("request_delay_min_seconds", 0.99), ("request_delay_max_seconds", 61),
    ("request_delay_max_seconds", float("nan")),
])
def test_invalid_jitter_values(field, value):
    with pytest.raises(ValidationError):
        task(**{field: value})


def test_invalid_and_conflicting_preserved_range():
    with pytest.raises(ValidationError):
        task(request_delay_min_seconds=3, request_delay_max_seconds=2)
    previous = task(request_delay_min_seconds=3, request_delay_max_seconds=4)
    with pytest.raises(PreservedSettingsError):
        task(request_delay_max_seconds=2).preserve_enrichment(previous)


def test_default_snapshot_remains_readable_and_response_exposes_settings():
    from backend.dto import TaskSnapshot

    saved = task().model_dump(mode="json")
    assert "schedule_jitter_enabled" not in saved
    assert "request_delay_min_seconds" not in saved
    response = TaskSnapshot.model_validate(saved).model_dump(mode="json")
    assert response["schedule_jitter_enabled"] is False
    assert response["request_delay_min_seconds"] == 1
