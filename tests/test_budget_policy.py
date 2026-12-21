import json
from concurrent.futures import ThreadPoolExecutor
import pytest
import request_ledger

def test_missing_policy_defaults_and_general_reserve(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    policy = request_ledger.read_policy(ledger)
    assert policy == {"version": 0, "daily_limit": 800, "warning_percent": 80, "reserve_percent": 10}
    assert request_ledger.general_limit(policy) == 720
    request_ledger.record_attempt(ledger)
    request_ledger.update_policy(ledger, version=0, daily_limit=1000, warning_percent=75, reserve_percent=15)
    assert request_ledger.read_used(ledger) == 1
    assert request_ledger.read_policy(ledger)["version"] == 1

def test_policy_update_is_versioned_and_does_not_reset_usage(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    request_ledger.record_attempt(ledger)
    with pytest.raises(request_ledger.PolicyConflict):
        request_ledger.update_policy(ledger, version=1, daily_limit=900, warning_percent=80, reserve_percent=10)
    assert request_ledger.read_used(ledger) == 1
    with pytest.raises(ValueError):
        request_ledger.update_policy(ledger, version=0, daily_limit=0, warning_percent=80, reserve_percent=10)

def test_named_budgets_and_holdback_are_atomic(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    request_ledger.update_policy(ledger, version=0, daily_limit=10, warning_percent=80, reserve_percent=20)
    assert request_ledger.check_planned(ledger, 8, budget="general")[1]
    assert not request_ledger.check_planned(ledger, 9, budget="general")[1]
    for _ in range(8): request_ledger.record_attempt(ledger, budget="general")
    with pytest.raises(request_ledger.BudgetExhausted): request_ledger.record_attempt(ledger, budget="general")
    assert request_ledger.read_used(ledger) == 8

def test_malformed_policy_fails_closed(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    request_ledger.record_attempt(ledger)
    (tmp_path / ".request_ledger.json.policy.json").write_text(json.dumps({"version": 1}))
    with pytest.raises(OSError): request_ledger.read_policy(ledger)
    with pytest.raises(OSError): request_ledger.record_attempt(ledger, budget="general")

def test_concurrent_policy_updates_allow_one_version(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    def update():
        try: return request_ledger.update_policy(ledger, version=0, daily_limit=900, warning_percent=80, reserve_percent=10)
        except request_ledger.PolicyConflict: return None
    with ThreadPoolExecutor(max_workers=2) as pool: rows = list(pool.map(lambda _: update(), range(2)))
    assert sum(row is not None for row in rows) == 1
    assert request_ledger.read_policy(ledger)["version"] == 1
