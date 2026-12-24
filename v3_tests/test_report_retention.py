"""Pure retention tests: no production state, network, or notification channels."""

import copy
import json

import pytest

from backend.report_retention import compact, prepare, stats


TASK = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"


def daily(day, scope="direct", task=TASK):
    suffix = f":{scope}" if scope else ""
    return f"daily:{task}:{day}{suffix}"


def test_compact_preserves_gaps_scopes_and_nonterminal_evidence():
    retry = {"revision": "a" * 32, "attempt": 1, "retry": "2025-01-05T00:00:00+00:00"}
    unsent = {"status": "unsent", "revision": "a" * 32}
    legacy = daily("2025-01-01", None)
    end = f"end:{TASK}:2025-01-01T00:00:00+00:00:direct"
    auto = f"auto:{TASK}:direct"
    preserved = {
        legacy: "closed", end: "closed", auto: end,
        daily("2025-01-05"): retry, daily("2025-01-06"): unsent,
        "unrecognized": {"anything": True},
        daily("2025-01-07", "unknown"): "closed",
        daily("2025-01-08", "direct", TASK.upper()): "closed",
    }
    saved = {"version": 1, "slots": {
        **preserved,
        daily("2025-01-01"): "closed",
        daily("2025-01-02"): "closed",
        daily("2025-01-04"): "closed",
        daily("2025-01-01", "all"): "closed",
        daily("2025-01-01", "direct", OTHER): "closed",
    }}
    original = copy.deepcopy(saved)
    compacted = compact(saved)
    assert saved == original
    saved = compacted
    assert saved["slots"] == preserved
    assert saved["daily_ranges"] == {
        f"{TASK}:direct": [["2025-01-01", "2025-01-02"], ["2025-01-04", "2025-01-04"]],
        f"{TASK}:all": [["2025-01-01", "2025-01-01"]],
        f"{OTHER}:direct": [["2025-01-01", "2025-01-01"]],
    }
    once = copy.deepcopy(saved)
    saved = compact(saved)
    assert saved == once

    restored = json.loads(json.dumps(saved))
    restored = prepare(restored)
    slots = restored["slots"]
    for key in (daily("2025-01-01"), daily("2025-01-02"), daily("2025-01-04"), daily("2025-01-01", "all")):
        assert key in slots
        assert slots.get(key) == "closed"
        assert slots[key] == "closed"
    for key in (daily("2025-01-03"), daily("2025-01-01", "connecting"), daily("2024-12-31")):
        assert key not in slots
        assert slots.get(key) is None
        with pytest.raises(KeyError):
            slots[key]
    assert slots[daily("2025-01-05")] == retry
    assert slots[daily("2025-01-06")] == unsent


@pytest.mark.parametrize("ranges", [
    None, [], {"invalid": [["2025-01-01", "2025-01-01"]]},
    {f"{TASK}:direct": []},
    {f"{TASK}:direct": [["2025-02-30", "2025-03-01"]]},
    {f"{TASK}:direct": [["2025-01-02", "2025-01-01"]]},
    {f"{TASK}:direct": [["2025-01-01", "2025-01-03"], ["2025-01-03", "2025-01-04"]]},
    {f"{TASK}:direct": [["2025-01-04", "2025-01-05"], ["2025-01-01", "2025-01-02"]]},
])
def test_invalid_ranges_rejected(ranges):
    saved = {"version": 2, "slots": {}, "daily_ranges": ranges}
    with pytest.raises(ValueError):
        prepare(saved)


def test_existing_archived_day_cannot_overlap_live_slot():
    saved = {"version": 2, "slots": {daily("2025-01-02"): {"status": "unsent", "revision": "a" * 32}},
             "daily_ranges": {f"{TASK}:direct": [["2025-01-01", "2025-01-03"]]}}
    with pytest.raises(ValueError):
        prepare(saved)


def test_stats_counts_preserved_and_archived_evidence():
    saved = {"version": 1, "slots": {
        daily("2025-01-01"): "closed",
        daily("2025-01-02"): "closed",
        daily("2025-01-03"): {"revision": "a" * 32, "attempt": 1, "retry": "2025-01-03T00:00:00+00:00"},
        daily("2025-01-04"): {"status": "unsent", "revision": "a" * 32},
        daily("2025-01-05", None): "closed",
        "unknown": "value",
    }}
    saved = compact(saved)
    counts = stats(saved)
    assert counts["slots"] == 4
    assert counts["archived_days"] == 2
    assert counts["ranges"] == 1
    assert counts["retry"] == 1
    assert counts["unsent"] == 1
    assert counts["legacy"] == 1
    assert counts["unrecognized"] == 1


def test_compact_does_not_mutate_existing_archive():
    saved = {"version": 2, "slots": {daily("2025-01-02"): "closed"},
             "daily_ranges": {f"{TASK}:direct": [["2025-01-01", "2025-01-01"]]}}
    before = copy.deepcopy(saved)
    result = compact(saved)
    assert saved == before
    assert result["daily_ranges"][f"{TASK}:direct"] == [["2025-01-01", "2025-01-02"]]


@pytest.mark.parametrize("key,value", [
    (daily("2025-01-01"), {"revision": "a" * 32, "attempt": 3, "retry": "2025-01-03T00:00:00+00:00"}),
    (daily("2025-01-01"), {"revision": "a" * 32, "attempt": 1, "retry": "invalid"}),
    (daily("2025-01-01"), {"attempt": 1, "retry": "2025-01-03T00:00:00+00:00"}),
    (daily("2025-01-01"), {"status": "unsent"}),
    (daily("2025-01-01"), {"status": "unsent", "revision": "garbage"}),
    (daily("2025-01-01"), {"revision": "garbage", "attempt": 1, "retry": "2025-01-03T00:00:00+00:00"}),
    (f"end:{TASK}:not-a-date:direct", "closed"),
    (f"auto:{TASK}:direct", f"end:{OTHER}:2025-01-01T00:00:00+00:00:direct"),
    (f"auto:{TASK}:direct", f"end:{TASK}:not-a-date:direct"),
])
def test_stats_reports_malformed_evidence_without_removing_it(key, value):
    saved = {"version": 1, "slots": {key: value}}
    before = copy.deepcopy(saved)
    assert stats(saved)["unrecognized"] == 1
    assert saved == before
    assert compact(saved)["slots"][key] == value


@pytest.mark.parametrize("source, target, unknown", [
    (":direct", ":connecting", 1),
    ("", ":direct", 0),
    (":direct", "", 0),
    (":direct", ":direct", 0),
])
def test_stats_auto_scope_links(source, target, unknown):
    end = f"end:{TASK}:2025-01-01T00:00:00+00:00{target}"
    saved = {"version": 1, "slots": {end: "closed", f"auto:{TASK}{source}": end}}
    assert stats(saved)["unrecognized"] == unknown
