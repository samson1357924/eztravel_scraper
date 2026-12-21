import json
from concurrent.futures import ThreadPoolExecutor
import pytest
import request_ledger


def test_missing_policy_defaults_and_general_reserve(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    policy = request_ledger.read_policy(ledger)
    assert policy == {
        "version": 0,
        "daily_limit": 800,
        "warning_percent": 80,
        "reserve_percent": 10,
    }
    assert request_ledger.general_limit(policy) == 720
    assert request_ledger.general_limit({**policy, "daily_limit": 9}) == 9
    request_ledger.record_attempt(ledger)
    # A readable legacy ledger may have ignored fields right up to the read limit.
    legacy = {**json.loads(ledger.read_text()), "extra": ""}
    legacy["extra"] = "x" * (request_ledger.MAX_LEDGER_BYTES - len(json.dumps(legacy)))
    ledger.write_text(json.dumps(legacy))
    request_ledger.update_policy(
        ledger, version=0, daily_limit=1000, warning_percent=75, reserve_percent=15
    )
    assert request_ledger.read_used(ledger) == 1
    assert request_ledger.read_policy(ledger)["version"] == 1
    assert json.loads(ledger.read_text())["policy_required"] is True
    (tmp_path / ".request_ledger.json.policy.json").unlink()
    with pytest.raises(OSError):
        request_ledger.read_policy(ledger)
    with pytest.raises(OSError):
        request_ledger.record_attempt(ledger, budget="general")


def test_policy_update_is_versioned_and_does_not_reset_usage(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    request_ledger.record_attempt(ledger)
    with pytest.raises(request_ledger.PolicyConflict):
        request_ledger.update_policy(
            ledger, version=1, daily_limit=900, warning_percent=80, reserve_percent=10
        )
    assert request_ledger.read_used(ledger) == 1
    with pytest.raises(ValueError):
        request_ledger.update_policy(
            ledger, version=0, daily_limit=0, warning_percent=80, reserve_percent=10
        )


def test_named_budgets_and_holdback_are_atomic(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    request_ledger.update_policy(
        ledger, version=0, daily_limit=10, warning_percent=80, reserve_percent=20
    )
    assert request_ledger.read_used(ledger) == 0
    path = tmp_path / ".request_ledger.json.policy.json"
    backup = path.rename(tmp_path / "backup")
    with pytest.raises(OSError):
        request_ledger.record_attempt(ledger, budget="general")
    backup.replace(path)
    assert request_ledger.check_planned(ledger, 8, budget="general")[1]
    assert not request_ledger.check_planned(ledger, 9, budget="general")[1]
    for _ in range(8):
        request_ledger.record_attempt(ledger, budget="general")
    with pytest.raises(request_ledger.BudgetExhausted):
        request_ledger.record_attempt(ledger, budget="general")
    assert request_ledger.read_used(ledger) == 8


def test_malformed_policy_fails_closed(tmp_path):
    ledger = tmp_path / ".request_ledger.json"
    request_ledger.update_policy(
        ledger, version=0, daily_limit=800, warning_percent=80, reserve_percent=10
    )
    (tmp_path / ".request_ledger.json.policy.json").write_text(
        json.dumps({"version": 1})
    )
    with pytest.raises(OSError):
        request_ledger.read_policy(ledger)
    with pytest.raises(OSError):
        request_ledger.record_attempt(ledger, budget="general")


def test_concurrent_policy_updates_allow_one_version(tmp_path):
    ledger = tmp_path / ".request_ledger.json"

    def update():
        try:
            return request_ledger.update_policy(
                ledger,
                version=0,
                daily_limit=900,
                warning_percent=80,
                reserve_percent=10,
            )
        except request_ledger.PolicyConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(lambda _: update(), range(2)))
    assert sum(row is not None for row in rows) == 1
    assert request_ledger.read_policy(ledger)["version"] == 1


def test_mixed_concurrent_attempts_share_one_limit(tmp_path):
    ledger = tmp_path / "ledger"
    request_ledger.update_policy(
        ledger, version=0, daily_limit=10, warning_percent=80, reserve_percent=20
    )

    def attempt(mode):
        try:
            return mode, request_ledger.record_attempt(ledger, budget=mode)
        except request_ledger.BudgetExhausted:
            return mode, None

    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(attempt, ["general", "notification"] * 12))
    assert sorted(n for _, n in results if n is not None) == list(range(1, 11))
    assert all(n <= 8 for mode, n in results if mode == "general" and n is not None)
    assert request_ledger.read_used(ledger) == 10


def test_reduction_and_holdback_rechecked_before_record(tmp_path):
    ledger = tmp_path / "ledger"
    request_ledger.record_attempt(ledger, budget="general")
    assert request_ledger.planned_fits_budget(ledger, 1, budget="general", holdback=1)
    request_ledger.update_policy(
        ledger, version=0, daily_limit=2, warning_percent=80, reserve_percent=10
    )
    assert not request_ledger.planned_fits_budget(
        ledger, 1, budget="general", holdback=1
    )
    with pytest.raises(request_ledger.BudgetExhausted):
        request_ledger.record_attempt(ledger, budget="general", holdback=1)
    assert request_ledger.record_attempt(ledger, budget="notification") == 2
    request_ledger.update_policy(
        ledger, version=1, daily_limit=1, warning_percent=80, reserve_percent=10
    )
    with pytest.raises(request_ledger.BudgetExhausted):
        request_ledger.record_attempt(ledger, budget="notification")
    assert request_ledger.read_used(ledger) == 2


def test_rollback_preserves_usage_under_current_policy(tmp_path):
    ledger = tmp_path / "ledger"
    for day in ("2026-01-01", "2026-01-02"):
        request_ledger.record_attempt(ledger, today=day, budget="general")
    request_ledger.update_policy(
        ledger, version=0, daily_limit=2, warning_percent=80, reserve_percent=50
    )
    with pytest.raises(request_ledger.BudgetExhausted):
        request_ledger.record_attempt(ledger, today="2026-01-01", budget="general")
    assert (
        request_ledger.record_attempt(ledger, today="2026-01-01", budget="notification")
        == 2
    )
    assert request_ledger.read_used(ledger, today="2026-01-02") == 1


@pytest.mark.parametrize("damage", ["corrupt", "symlink"])
def test_policy_repair_preserves_usage(tmp_path, damage):
    ledger = tmp_path / "ledger"
    path = tmp_path / "ledger.policy.json"
    request_ledger.update_policy(
        ledger, version=0, daily_limit=10, warning_percent=80, reserve_percent=20
    )
    request_ledger.record_attempt(ledger, budget="general")
    backup = path.rename(tmp_path / "backup")
    with pytest.raises(OSError):
        request_ledger.read_policy(ledger)
    with pytest.raises(OSError):
        request_ledger.check_planned(ledger, 1, budget="general")
    if damage == "corrupt":
        path.write_bytes(b"{")
    else:
        path.symlink_to(backup)
    with pytest.raises(OSError):
        request_ledger.check_planned(ledger, 1, budget="general")
    with pytest.raises(OSError):
        request_ledger.record_attempt(ledger, budget="notification")
    with pytest.raises(OSError):
        request_ledger.update_policy(
            ledger, version=1, daily_limit=20, warning_percent=80, reserve_percent=20
        )
    backup.replace(path)
    assert request_ledger.read_policy(ledger)["version"] == 1
    assert request_ledger.record_attempt(ledger, budget="general") == 2
    saved = ledger.rename(tmp_path / "saved-ledger")
    with pytest.raises(OSError):
        request_ledger.read_used(ledger)
    with pytest.raises(OSError):
        request_ledger.check_planned(ledger, 1, budget="general")
    with pytest.raises(OSError):
        request_ledger.record_attempt(ledger, budget="notification")
    with pytest.raises(OSError):
        request_ledger.update_policy(
            ledger, version=1, daily_limit=20, warning_percent=80, reserve_percent=20
        )
    assert not ledger.exists()
    saved.replace(ledger)
    assert request_ledger.read_used(ledger) == 2
    assert request_ledger.read_policy(ledger)["version"] == 1


def test_version_cannot_exceed_javascript_safe_integer(tmp_path):
    ledger = tmp_path / "ledger"
    path = tmp_path / "ledger.policy.json"
    request_ledger.update_policy(
        ledger, version=0, daily_limit=800, warning_percent=80, reserve_percent=10
    )
    policy = dict(
        version=2**53 - 1, daily_limit=800, warning_percent=80, reserve_percent=10
    )
    path.write_text(json.dumps(policy))
    assert request_ledger.read_policy(ledger) == policy
    with pytest.raises(ValueError):
        request_ledger.update_policy(ledger, **policy)
    assert request_ledger.read_policy(ledger) == policy
    policy["version"] += 1
    path.write_text(json.dumps(policy))
    with pytest.raises(OSError):
        request_ledger.read_policy(ledger)
