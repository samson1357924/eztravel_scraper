"""Sender integration across explicit report compaction and interrupted writes."""

from datetime import timedelta
import json

import pytest

from backend import report_files, reports
from backend.channels import ConfigUnavailable
from backend.report_retention import compact
from backend.reports import send_reports
from backend.store import Store, migrate
from v3_tests.test_reports import HOUR, NOW, Telegram, _edit, create

DAY = timedelta(days=1)


@pytest.fixture
def ledger(tmp_path):
    db = tmp_path / "monitor.sqlite3"
    migrate(db)
    return Store(db), Telegram(), tmp_path / "reports.json"


def compress(path):
    with report_files.sender_lock(path):
        saved = compact(report_files.read(path, required=True))
        report_files.publish(path, saved)
    assert path.read_bytes() == path.with_name("reports.current.json").read_bytes()
    return json.loads(path.read_text())


def test_restart_scope_roundtrip_reenable_and_clock_rollback(ledger):
    store, telegram, path = ledger
    direct = create(store)
    key = create(store, direct)
    for day in (NOW, NOW + DAY):
        assert send_reports(store, telegram, day) == 1
    assert json.loads(path.read_text())["version"] == 1
    assert not path.with_name("reports.current.json").exists()
    saved = compress(path)
    assert saved["daily_ranges"] and not saved["slots"]
    store = Store(store.path)
    assert not send_reports(store, telegram, NOW + DAY)
    assert not send_reports(store, telegram, NOW)
    other = create(store)
    _edit(store, other, NOW, direct_only=False)
    _edit(store, key, NOW, direct_only=False, pair_with=other)
    assert send_reports(store, telegram, NOW) == 1
    assert not compress(path)["slots"]
    _edit(store, key, NOW, direct_only=True, pair_with=direct)
    _edit(store, key, NOW, enabled=False)
    assert not send_reports(store, telegram, NOW)
    _edit(store, key, NOW, enabled=True)
    telegram.revision = "new"
    assert not send_reports(Store(store.path), telegram, NOW + HOUR)
    assert len(telegram.messages) == 3
    assert send_reports(store, telegram, NOW + 2 * DAY) == 1


@pytest.mark.parametrize("unsent", [True, False])
def test_bound_daily_attempt_survives_compaction(ledger, unsent, monkeypatch):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    due = NOW + DAY

    def unavailable(*args, **kwargs):
        raise ConfigUnavailable()

    with monkeypatch.context() as patch:
        if unsent:
            patch.setattr(telegram, "send_bound", unavailable)
        else:
            patch.setattr(telegram, "success", False)
        assert not send_reports(store, telegram, due)
    saved = compress(path)
    marker, = saved["slots"].values()
    assert saved["daily_ranges"] and marker["revision"] == telegram.revision
    if unsent:
        assert marker["status"] == "unsent"
    else:
        assert marker["attempt"] == 1
        assert not send_reports(store, telegram, due + timedelta(minutes=4))
        due += timedelta(minutes=5)
    store = Store(store.path)
    telegram.revision = "rotated"
    assert not send_reports(store, telegram, due)
    telegram.revision = "binding"
    assert send_reports(store, telegram, due) == 1
    assert not send_reports(Store(store.path), telegram, due)


@pytest.mark.parametrize("automatic", [False, True])
def test_end_and_auto_survive_compaction(ledger, automatic, monkeypatch):
    store, telegram, path = ledger
    create(store, observe=True, observe_until=None if automatic else NOW)
    end = NOW + 7 * DAY
    assert send_reports(store, telegram, end) == 1
    before = json.loads(path.read_text())["slots"]
    assert "closed" in before.values()
    assert any(key.startswith("auto:") for key in before) == automatic
    assert compress(path)["slots"] == before
    monkeypatch.setattr(reports, "samples", lambda *_: pytest.fail("rescanned closed summary"))
    assert not send_reports(Store(store.path), telegram, end + HOUR)


@pytest.mark.parametrize("damage", ["restore", "rollback", "lost", "missing", "broken", "stale"])
def test_inconsistent_pair_blocks_sender_without_overwrite(ledger, damage):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    old = path.read_bytes()
    compress(path)
    mirror = path.with_name("reports.current.json")
    previous = mirror.read_bytes()
    assert send_reports(store, telegram, NOW + DAY) == 1
    if damage == "restore":
        path.write_bytes(old)
    elif damage == "rollback":
        path.write_bytes(previous)
    elif damage == "lost":
        path.unlink()
    elif damage == "missing":
        mirror.unlink()
    elif damage == "broken":
        mirror.write_bytes(b"{")
    else:
        mirror.write_bytes(previous)

    def snapshot():
        return tuple(p.read_bytes() if p.exists() else None for p in (path, mirror))

    before = snapshot()
    with pytest.raises((ValueError, OSError)):
        send_reports(Store(store.path), telegram, NOW + DAY * 2)
    assert before == snapshot()
    assert len(telegram.messages) == 2


def test_interrupted_primary_after_durable_mirror(ledger, monkeypatch):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    compress(path)
    old = path.read_bytes()
    writer = reports.atomic_write_json

    def interrupt(target, saved, **kwargs):
        assert kwargs["require_dir_sync"]
        if target == path:
            raise OSError("interrupted")
        writer(target, saved, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(reports, "atomic_write_json", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            send_reports(store, telegram, NOW + DAY)
    assert path.read_bytes() == old != path.with_name("reports.current.json").read_bytes()
    with pytest.raises(ValueError):
        send_reports(Store(store.path), telegram, NOW + DAY)
    assert len(telegram.messages) == 1


def test_reservation_blocks_maintenance_until_retry_is_durable(ledger, monkeypatch):
    store, telegram, path = ledger
    create(store, create(store))

    def during_send(*args, **kwargs):
        assert list(report_files.read(path)["slots"].values()) == ["closed"]
        with pytest.raises(BlockingIOError):
            compress(path)
        return False

    monkeypatch.setattr(telegram, "send_bound", during_send)
    assert not send_reports(store, telegram, NOW)
    marker, = compress(path)["slots"].values()
    assert marker["attempt"] == 1


def test_missing_main_and_mirror_with_bak_fails_closed(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    compress(path)
    mirror = report_files.mirror_path(path)
    bak = path.with_name("reports.json.bak.deadbeef")
    bak.write_bytes(path.read_bytes())
    path.unlink()
    mirror.unlink()
    report_files.marker_path(path).unlink()

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if p.name.startswith("reports.json")
        }

    before = snapshot()
    with pytest.raises(ValueError, match="report state missing after migration"):
        report_files.read(path)
    with pytest.raises(ValueError, match="report state missing after migration"):
        report_files.read(path, required=True)
    with pytest.raises(ValueError, match="report state missing after migration"):
        send_reports(Store(store.path), telegram, NOW + DAY)
    assert snapshot() == before
    assert len(telegram.messages) == 1


def test_missing_main_and_mirror_with_marker_fails_closed(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    compress(path)
    mirror = report_files.mirror_path(path)
    path.unlink()
    mirror.unlink()
    assert report_files.marker_path(path).exists()
    assert not list(path.parent.glob("reports.json.bak.*"))

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if p.name.startswith("reports.json")
        }

    before = snapshot()
    with pytest.raises(ValueError, match="report state missing after migration"):
        report_files.read(path)
    with pytest.raises(ValueError, match="report state missing after migration"):
        send_reports(Store(store.path), telegram, NOW + DAY)
    assert snapshot() == before
    assert len(telegram.messages) == 1


def test_fresh_install_without_evidence_returns_empty_v1(tmp_path):
    path = tmp_path / "reports.json"
    assert not path.exists()
    assert not report_files.mirror_path(path).exists()
    assert not report_files.marker_path(path).exists()
    assert not list(tmp_path.glob("reports.json.bak.*"))

    state = report_files.read(path)
    assert state == {"version": 1, "slots": {}}
    with pytest.raises(FileNotFoundError):
        report_files.read(path, required=True)


def test_v1_primary_with_migration_marker_fails_closed(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    original_v1 = json.loads(path.read_bytes())
    compress(path)
    marker = report_files.marker_path(path)
    mirror = report_files.mirror_path(path)
    assert marker.exists()
    # Simulate a mixed restore: old v1 primary restored, mirror removed, marker left.
    path.write_bytes(json.dumps(original_v1, ensure_ascii=False).encode())
    mirror.unlink()

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if p.name.startswith("reports.json")
        }

    before = snapshot()
    with pytest.raises(ValueError, match="rolled back after migration"):
        report_files.read(path)
    with pytest.raises(ValueError, match="rolled back after migration"):
        report_files.read(path, required=True)
    with pytest.raises(ValueError, match="rolled back after migration"):
        report_files.publish(path, original_v1)
    with pytest.raises(ValueError, match="rolled back after migration"):
        send_reports(Store(store.path), telegram, NOW + DAY)
    assert snapshot() == before
    assert len(telegram.messages) == 1



def test_v1_primary_with_stray_mirror_fails_closed(tmp_path):
    path = tmp_path / "reports.json"
    mirror = report_files.mirror_path(path)
    state = {"version": 1, "slots": {}}
    path.write_text(json.dumps(state), encoding="utf-8")
    mirror.write_text("{}", encoding="utf-8")

    def snapshot():
        return {p.name: p.read_bytes() for p in tmp_path.iterdir()}

    before = snapshot()
    with pytest.raises(ValueError, match="unexpected report mirror"):
        report_files.read(path)
    with pytest.raises(ValueError, match="unexpected report mirror"):
        report_files.read(path, required=True)
    with pytest.raises(ValueError, match="unexpected report mirror"):
        report_files.publish(path, state)
    assert snapshot() == before


def test_v1_to_v2_publish_failure_before_marker_fails_closed(tmp_path, monkeypatch):
    path = tmp_path / "reports.json"
    v1 = {"version": 1, "slots": {}}
    v2 = {"version": 2, "slots": {}, "daily_ranges": {}}
    path.write_text(json.dumps(v1), encoding="utf-8")
    mirror = report_files.mirror_path(path)
    marker = report_files.marker_path(path)
    real = report_files.atomic_write_json

    def flaky(target, payload, *, require_dir_sync=False):
        real(target, payload, require_dir_sync=require_dir_sync)
        if str(target) == str(mirror):
            raise OSError("boom before marker")

    monkeypatch.setattr(report_files, "atomic_write_json", flaky)
    with pytest.raises(OSError, match="boom before marker"):
        report_files.publish(path, v2)

    assert json.loads(path.read_bytes()) == v1
    assert json.loads(mirror.read_bytes()) == report_files.prepare(v2)
    assert not marker.exists()
    with pytest.raises(ValueError, match="unexpected report mirror"):
        report_files.read(path)


def test_float_numbers_fail_closed(tmp_path):
    path = tmp_path / "reports.json"
    path.write_text(
        json.dumps({"version": 1, "slots": {"daily:x:2025-01-01:direct": 1.5}}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-integer number"):
        report_files.read(path)


def test_nested_unknown_float_fails_closed_before_publish_or_send(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    original = path.read_bytes()
    bad = json.loads(original)
    bad.setdefault("meta", {})["nested"] = [1, {"x": 1.0}]
    path.write_bytes(json.dumps(bad, ensure_ascii=False).encode())

    before = {p.name: p.read_bytes() for p in path.parent.iterdir() if p.name.startswith("reports.json")}
    with pytest.raises(ValueError, match="non-integer number"):
        report_files.read(path)
    with pytest.raises(ValueError, match="report state contains non-integer number"):
        send_reports(Store(store.path), telegram, NOW + DAY)
    after = {p.name: p.read_bytes() for p in path.parent.iterdir() if p.name.startswith("reports.json")}
    assert after == before
    assert len(telegram.messages) == 1

    clean = store.path.with_name("clean.json")
    clean.write_text(json.dumps({"version": 1, "slots": {}}), encoding="utf-8")
    with pytest.raises(ValueError, match="report state contains non-integer number"):
        report_files.publish(clean, {"version": 1, "slots": {}, "meta": {"nested": [1, {"x": 1.0}]}})
    assert json.loads(clean.read_text()) == {"version": 1, "slots": {}}
    assert not report_files.mirror_path(clean).exists()


def test_v1_primary_with_backup_residue_fails_closed(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    original_v1 = json.loads(path.read_bytes())
    compress(path)
    marker = report_files.marker_path(path)
    mirror = report_files.mirror_path(path)
    bak = path.with_name("reports.json.bak.deadbeef")
    bak.write_bytes(mirror.read_bytes())
    marker.unlink()
    # Simulate mixed restore: old v1 primary restored, mirror removed, bak left.
    path.write_bytes(json.dumps(original_v1, ensure_ascii=False).encode())
    mirror.unlink()

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if p.name.startswith("reports.json")
        }

    before = snapshot()
    with pytest.raises(ValueError, match="rolled back after migration"):
        report_files.read(path)
    with pytest.raises(ValueError, match="rolled back after migration"):
        report_files.publish(path, original_v1)
    with pytest.raises(ValueError, match="rolled back after migration"):
        send_reports(Store(store.path), telegram, NOW + DAY)
    assert snapshot() == before
    assert len(telegram.messages) == 1



def test_old_v2_pair_with_latest_marker_fails_closed(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    compress(path)
    old_primary = path.read_bytes()
    old_mirror = report_files.mirror_path(path).read_bytes()
    old_marker = report_files.marker_path(path).read_bytes()
    # Advance state to a newer consistent v2 pair + marker.
    create(store)
    assert send_reports(store, telegram, NOW + DAY) == 1
    marker = report_files.marker_path(path)
    assert marker.exists()
    assert marker.read_bytes() != old_marker
    # Restore older consistent pair but keep latest marker.
    path.write_bytes(old_primary)
    report_files.mirror_path(path).write_bytes(old_mirror)

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if p.name.startswith("reports.json")
        }

    before = snapshot()
    with pytest.raises(ValueError, match="migration marker mismatch"):
        report_files.read(path)
    with pytest.raises(ValueError, match="migration marker mismatch"):
        report_files.read(path, required=True)
    with pytest.raises(ValueError, match="migration marker mismatch"):
        send_reports(Store(store.path), telegram, NOW + 2 * DAY)
    assert snapshot() == before
    assert len(telegram.messages) == 2

def test_old_v2_pair_with_missing_marker_and_bak_fails_closed(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    compress(path)
    old_primary = path.read_bytes()
    old_mirror = report_files.mirror_path(path).read_bytes()
    create(store)
    assert send_reports(store, telegram, NOW + DAY) == 1
    # Roll back to an older consistent pair, but leave no digest marker.
    path.write_bytes(old_primary)
    report_files.mirror_path(path).write_bytes(old_mirror)
    report_files.marker_path(path).unlink()
    bak = path.with_name("reports.json.bak.deadbeef")
    bak.write_bytes(old_primary)

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if p.name.startswith("reports.json")
        }

    before = snapshot()
    with pytest.raises(ValueError, match="missing report migration marker"):
        report_files.read(path)
    with pytest.raises(ValueError, match="missing report migration marker"):
        report_files.read(path, required=True)
    with pytest.raises(ValueError, match="missing report migration marker"):
        send_reports(Store(store.path), telegram, NOW + 2 * DAY)
    assert snapshot() == before
    assert len(telegram.messages) == 2


def test_old_v2_pair_with_legacy_marker_and_bak_fails_closed(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    compress(path)
    old_primary = path.read_bytes()
    old_mirror = report_files.mirror_path(path).read_bytes()
    create(store)
    assert send_reports(store, telegram, NOW + DAY) == 1
    # Roll back to an older consistent pair, but leave only a legacy marker.
    path.write_bytes(old_primary)
    report_files.mirror_path(path).write_bytes(old_mirror)
    report_files.marker_path(path).write_text('{"version":2}\n')
    bak = path.with_name("reports.json.bak.deadbeef")
    bak.write_bytes(old_primary)

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if p.name.startswith("reports.json")
        }

    before = snapshot()
    with pytest.raises(ValueError, match="report migration marker missing digest"):
        report_files.read(path)
    with pytest.raises(ValueError, match="report migration marker missing digest"):
        report_files.read(path, required=True)
    with pytest.raises(ValueError, match="report migration marker missing digest"):
        send_reports(Store(store.path), telegram, NOW + 2 * DAY)
    assert snapshot() == before
    assert len(telegram.messages) == 2



def test_null_migration_marker_fails_closed(ledger):
    store, telegram, path = ledger
    create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    compress(path)
    marker = report_files.marker_path(path)
    marker.write_bytes(b"null")

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if p.name.startswith("reports.json")
        }

    before = snapshot()
    with pytest.raises(ValueError, match="invalid report migration marker"):
        report_files.read(path)
    with pytest.raises(ValueError, match="invalid report migration marker"):
        report_files.read(path, required=True)
    with pytest.raises(ValueError, match="invalid report migration marker"):
        send_reports(Store(store.path), telegram, NOW + DAY)
    assert snapshot() == before
    assert len(telegram.messages) == 1


def test_restoring_all_three_files_cannot_reopen_a_newer_backed_up_day(ledger):
    from backend.report_maintenance import compact_reports

    store, telegram, path = ledger
    key = create(store, create(store))
    assert send_reports(store, telegram, NOW) == 1
    compact_reports(path.parent, apply=True)
    files = path, report_files.mirror_path(path), report_files.marker_path(path)
    first = [p.read_bytes() for p in files]
    due = NOW + DAY
    assert send_reports(store, telegram, due) == 1
    result = compact_reports(path.parent, apply=True)
    backup = path.parent / result["backup"]
    assert json.loads(backup.read_bytes())["slots"][f"daily:{key}:{due.date()}:direct"] == "closed"
    assert not send_reports(Store(store.path), telegram, due)

    for target, original in zip(files, first):
        target.write_bytes(original)
    with pytest.raises(ValueError):
        send_reports(Store(store.path), telegram, due)
    for apply in (False, True):
        with pytest.raises(ValueError):
            compact_reports(path.parent, apply=apply)
    assert [p.read_bytes() for p in files] == first
    assert len(telegram.messages) == 2


def test_second_sender_is_blocked_during_delivery(ledger, monkeypatch):
    store, telegram, path = ledger
    create(store, create(store))
    send_bound = telegram.send_bound

    def check_exclusive(*args, **kwargs):
        with pytest.raises(BlockingIOError):
            send_reports(Store(store.path), telegram, NOW + DAY)
        return send_bound(*args, **kwargs)

    monkeypatch.setattr(telegram, "send_bound", check_exclusive)
    assert send_reports(store, telegram, NOW) == 1
    assert send_reports(store, telegram, NOW + DAY) == 1
    assert len(telegram.messages) == 2


def test_worker_resumes_after_sender_lock_contention(ledger, monkeypatch, capsys):
    from backend.worker import Worker

    store, telegram, path = ledger
    create(store, create(store))
    telegram.send_tests = lambda: None
    telegram.send = pytest.fail
    worker = Worker(path.parent, channels=telegram, now=lambda: NOW, provider_factory=pytest.fail)
    monkeypatch.setattr(worker.store, "enqueue_due", lambda *args, **kwargs: None)
    with report_files.sender_lock(path):
        worker.tick()
        assert "report_error" in capsys.readouterr().err
        assert not telegram.messages and not path.exists()
    worker._next_report = 0
    worker.tick()
    assert len(telegram.messages) == 1


@pytest.mark.parametrize("retry", [True, False])
def test_compacted_daily_does_not_block_later_independent_end(ledger, monkeypatch, retry):
    from backend.report_maintenance import compact_reports
    from v3_tests.test_report_precheck import assert_idle

    store, telegram, path = ledger
    key = create(store, create(store))
    telegram.success = not retry
    assert send_reports(store, telegram, NOW) == int(not retry)
    compact_reports(path.parent, apply=True)
    assert_idle(monkeypatch, store, telegram, NOW + timedelta(minutes=1))
    when = NOW + timedelta(minutes=2)
    _edit(store, key, NOW, observe=True, observe_until=when)
    telegram.success = True
    assert send_reports(store, telegram, when) == 1
    assert "票價觀察期結束" in telegram.messages[-1]
    assert_idle(monkeypatch, store, telegram, NOW + timedelta(minutes=4))
    assert send_reports(store, telegram, NOW + timedelta(minutes=5)) == int(retry)
