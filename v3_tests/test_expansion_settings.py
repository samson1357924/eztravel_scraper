import pytest
from pydantic import ValidationError

from backend.contracts import PreservedSettingsError, TaskSpec


def task(**kwargs):
    return TaskSpec(name='test', origin='TPE', destination='TYO', rolling_days=1, **kwargs)


def test_baggage_default_and_strictness():
    assert 'notify_baggage' not in task().model_dump()
    with pytest.raises(ValidationError):
        task(notify_baggage=1)


def test_baggage_policy_and_preservation():
    previous = task(enrichment='never', notify_baggage=True)
    assert previous.notify_conditions
    assert task().preserve_enrichment(previous).notify_baggage
    assert not task(notify_baggage=False).preserve_enrichment(previous).notify_baggage
    with pytest.raises(ValidationError):
        task(enrichment='manual', notify_baggage=True)
    with pytest.raises(PreservedSettingsError):
        task(enrichment='manual').preserve_enrichment(previous)
    with pytest.raises(ValidationError):
        task(mode='calendar', notify_baggage=True)
