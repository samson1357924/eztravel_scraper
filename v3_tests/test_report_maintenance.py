"""Offline report maintenance with synthetic files and no database."""

import fcntl
import hashlib
import json
import os
import stat

import pytest

from backend import maintenance, report_files, report_maintenance

TASK = "0123456789abcdef0123456789abcdef"
REVISION = "b" * 32
CLOSED = {f"daily:{TASK}:2025-01-{day:02}:direct": "closed" for day in range(1, 21)}
RETRY = {
    f"daily:{TASK}:2025-01-21:direct": {
        "revision": REVISION,
        "attempt": 1,
        "retry": "2025-01-21T00:00:00+00:00",
    }
}
RAW = (
    json.dumps({"version": 1, "slots": {**CLOSED, **RETRY}}, indent=4) + "\n"
).encode()


@pytest.fixture
def path(tmp_path):
    primary = tmp_path / "reports.json"
    primary.write_bytes(RAW)
    primary.chmod(0o600)
    return primary


def command(path, capsys, *flags, error=False):
    args = ["compact-reports", str(path.parent), *flags]
    if error:
        with pytest.raises(SystemExit) as exc:
            maintenance.main(args)
        assert exc.value.code == 2
    else:
        maintenance.main(args)
    out, err = capsys.readouterr()
    for private in (TASK, REVISION):
        assert private not in out + err
    if not error:
        return json.loads(out)


@pytest.mark.parametrize("flags", [(), ("--dry-run",)])
def test_preview_creates_nothing(path, capsys, flags):
    before = path.stat()
    preview = command(path, capsys, *flags)
    assert preview["dry_run"] and preview["changed"] and not preview["backup"]
    assert preview["before"]["primary_bytes"] == len(RAW)
    assert preview["before"]["slots"] == 21
    assert preview["after"]["slots"] == preview["after"]["ranges"] == 1
    assert preview["after"]["archived_days"] == 20
    assert list(path.parent.iterdir()) == [path]
    assert path.stat().st_ctime_ns == before.st_ctime_ns
    assert path.read_bytes() == RAW


def test_apply_exact_backup_and_noop(path, capsys):
    result = command(path, capsys, "--apply")
    assert result["changed"] and not result["dry_run"]
    (backup,) = path.parent.glob("reports.json.bak.*")
    assert backup.name == result["backup"]
    assert backup.read_bytes() == RAW and not backup.stat().st_mode & 0o077
    mirror = report_files.mirror_path(path)
    assert mirror.read_bytes() == path.read_bytes()
    assert result["after"]["primary_bytes"] == path.stat().st_size
    assert result["after"]["mirror_bytes"] == mirror.stat().st_size
    assert result["after"]["marker_bytes"] == report_files.marker_path(path).stat().st_size
    assert result["before"]["generation"] == 0 and result["after"]["generation"] == 1
    saved = report_files.read(path, required=True)
    for key, value in {**CLOSED, **RETRY}.items():
        assert saved["slots"][key] == value
    times = [p.stat().st_ctime_ns for p in (path, mirror, backup)]
    repeat = command(path, capsys, "--apply")
    assert not repeat["changed"] and not repeat["backup"]
    assert list(path.parent.glob("reports.json.bak.*")) == [backup]
    assert times == [p.stat().st_ctime_ns for p in (path, mirror, backup)]


@pytest.mark.parametrize(
    "name",
    [
        "monitor.sqlite3.worker.lock",
        "reports.json.run.lock",
        "reports.json.lock",
    ],
)
def test_contention(path, capsys, name):
    with (path.parent / name).open("wb") as held:
        os.fchmod(held.fileno(), 0o600)
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        command(path, capsys, "--apply", error=True)
    assert path.read_bytes() == RAW
    assert not list(path.parent.glob("reports.json.bak.*"))
    assert command(path, capsys, "--apply")["changed"]


@pytest.mark.parametrize("directory", [False, True])
def test_backup_sync_failure_prevents_publication(path, capsys, monkeypatch, directory):
    sync = os.fsync
    seen = []

    def fail(fd):
        is_dir = stat.S_ISDIR(os.fstat(fd).st_mode)
        seen.append(is_dir)
        if is_dir == directory:
            raise OSError(TASK)
        sync(fd)

    monkeypatch.setattr(os, "fsync", fail)
    command(path, capsys, "--apply", error=True)
    assert directory in seen
    assert path.read_bytes() == RAW
    assert not report_files.mirror_path(path).exists()


def test_interrupt_after_mirror_blocks_future_writes(path, capsys, monkeypatch):
    write = report_files.atomic_write_json

    def interrupt(target, *args, **kwargs):
        if target == path:
            raise KeyboardInterrupt
        return write(target, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(report_files, "atomic_write_json", interrupt)
        with pytest.raises(KeyboardInterrupt):
            maintenance.main(["compact-reports", str(path.parent), "--apply"])
    (backup,) = path.parent.glob("reports.json.bak.*")
    assert backup.read_bytes() == path.read_bytes() == RAW
    mirror = report_files.mirror_path(path)
    current = mirror.read_bytes()
    assert json.loads(current)["version"] == 2
    command(path, capsys, "--apply", error=True)
    assert path.read_bytes() == RAW and mirror.read_bytes() == current


@pytest.mark.parametrize(
    "problem", ["missing", "corrupt", "symlink", "stale", "unsafe"]
)
def test_reject_invalid_storage(path, capsys, problem):
    if problem == "missing":
        path.unlink()
    elif problem == "corrupt":
        path.write_text('{"' + TASK + '":')
    elif problem == "symlink":
        target = path.rename(path.with_name("original"))
        path.symlink_to(target)
    elif problem == "stale":
        command(path, capsys, "--apply")
        path.write_bytes(RAW)
    else:
        path.parent.chmod(0o777)

    def snapshot():
        return {
            p.name: p.read_bytes()
            for p in path.parent.iterdir()
            if not p.name.endswith(".lock")
        }

    before = snapshot()
    command(path, capsys, "--apply", error=True)
    assert snapshot() == before
    if problem == "symlink":
        assert path.is_symlink()


def test_recompact_new_closure_keeps_distinct_backups(path, capsys):
    original = path.parent / command(path, capsys, "--apply")["backup"]
    with report_files.sender_lock(path):
        saved = report_files.read(path, required=True)
        saved["slots"][next(iter(RETRY))] = "closed"
        report_files.publish(path, saved)
    intermediate = path.read_bytes()
    result = command(path, capsys, "--apply")
    assert result["after"]["archived_days"] == 21
    recent = path.parent / result["backup"]
    assert recent.read_bytes() == intermediate
    assert original.read_bytes() == RAW
    mirror = report_files.mirror_path(path)
    current = mirror.read_bytes()
    path.write_bytes(intermediate)
    command(path, capsys, "--apply", error=True)
    assert mirror.read_bytes() == current and path.read_bytes() == intermediate



def test_missing_marker_repair_writes_marker_only(path, capsys):
    command(path, capsys, "--apply")
    saved = json.loads(path.read_bytes())
    # Non-canonical but semantically identical v2 bytes must not be rewritten.
    primary = (json.dumps(saved, ensure_ascii=False, indent=2) + "\n").encode()
    path.write_bytes(primary)
    report_files.mirror_path(path).write_bytes(primary)
    marker = report_files.marker_path(path)
    marker.unlink()
    before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
    backups = sorted(path.parent.glob("reports.json.bak.*"))

    preview = command(path, capsys)
    assert preview["dry_run"] and not preview["changed"]
    assert preview["repair_marker"] is True
    assert preview["backup"] is None
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()} == before

    result = command(path, capsys, "--apply")
    assert not result["dry_run"] and not result["changed"]
    assert result["repair_marker"] is True
    assert result["backup"] is None
    assert path.read_bytes() == primary
    assert report_files.mirror_path(path).read_bytes() == primary
    saved_marker = json.loads(report_files.marker_path(path).read_bytes())
    assert saved_marker == {
        "version": 2, "generation": 1, "digest": hashlib.sha256(b"1\n" + primary).hexdigest(),
    }
    assert sorted(path.parent.glob("reports.json.bak.*")) == backups

    repeat = command(path, capsys, "--apply")
    assert not repeat["changed"] and not repeat["repair_marker"]
    assert path.read_bytes() == primary
    assert report_files.mirror_path(path).read_bytes() == primary


def test_legacy_marker_repair_writes_digest_marker_only(path, capsys):
    command(path, capsys, "--apply")
    saved = json.loads(path.read_bytes())
    primary = (json.dumps(saved, ensure_ascii=False, indent=2) + "\n").encode()
    path.write_bytes(primary)
    report_files.mirror_path(path).write_bytes(primary)
    marker = report_files.marker_path(path)
    marker.write_text('{"version":2}\n')
    before = {p.name: p.read_bytes() for p in path.parent.iterdir()}
    backups = sorted(path.parent.glob("reports.json.bak.*"))

    preview = command(path, capsys)
    assert preview["dry_run"] and not preview["changed"]
    assert preview["repair_marker"] is True
    assert preview["backup"] is None
    assert {p.name: p.read_bytes() for p in path.parent.iterdir()} == before

    result = command(path, capsys, "--apply")
    assert not result["dry_run"] and not result["changed"]
    assert result["repair_marker"] is True
    assert result["backup"] is None
    assert path.read_bytes() == primary
    assert report_files.mirror_path(path).read_bytes() == primary
    saved_marker = json.loads(marker.read_bytes())
    assert saved_marker == {
        "version": 2, "generation": 1, "digest": hashlib.sha256(b"1\n" + primary).hexdigest(),
    }
    assert sorted(path.parent.glob("reports.json.bak.*")) == backups

    repeat = command(path, capsys, "--apply")
    assert not repeat["changed"] and not repeat["repair_marker"]
    assert path.read_bytes() == primary
    assert report_files.mirror_path(path).read_bytes() == primary



def test_apply_fails_closed_when_mirror_missing_or_mismatched(path, capsys):
    command(path, capsys, "--apply")
    primary = path.read_bytes()
    marker = report_files.marker_path(path).read_bytes()
    mirror_path = report_files.mirror_path(path)
    mirror_bytes = mirror_path.read_bytes()
    backups = lambda: sorted(p.name for p in path.parent.glob("reports.json.bak.*"))

    mirror_path.unlink()
    before = backups()
    command(path, capsys, "--apply", error=True)
    assert path.read_bytes() == primary
    assert report_files.marker_path(path).read_bytes() == marker
    assert not mirror_path.exists()
    assert backups() == before

    mirror_path.write_bytes(mirror_bytes + b"x")
    command(path, capsys, "--apply", error=True)
    assert path.read_bytes() == primary
    assert report_files.marker_path(path).read_bytes() == marker
    assert mirror_path.read_bytes() == mirror_bytes + b"x"
    assert backups() == before


def test_invalid_marker_shapes_fail_closed(path, capsys):
    command(path, capsys, "--apply")
    marker = report_files.marker_path(path)
    original = marker.read_bytes()
    bad_markers = [
        b"{}",
        b'{"version":1}',
        b'{"version":999}',
        b'{"version":2.0}',
        b'{"version":true}',
        b'{"version":2,"version":2}',
        b'{"version":2,"digest":"x","extra":1}',
        b'{"version":2.0,"digest":"%s"}' % report_files._digest(path.read_bytes()).encode(),
        b'{"version":2,"digest":1}',
        b'{"digest":"%s"}' % report_files._digest(path.read_bytes()).encode(),
        b'null',
        b'[]',
    ]
    for bad in bad_markers:
        marker.write_bytes(bad)
        command(path, capsys, error=True)
        assert marker.read_bytes() == bad
    marker.write_bytes(original)
    command(path, capsys)

def test_backup_temp_uses_resolved_directory_with_symlink_parent(
    path, capsys, monkeypatch
):
    root = path.parent
    private = root / "a"
    private.mkdir(mode=0o700)
    nested = private / "b"
    nested.mkdir(mode=0o700)
    link = root / "link"
    link.symlink_to(nested, target_is_directory=True)
    path.rename(private / path.name)
    actual_link = os.link
    parents = []

    def observe(source, destination, *args, **kwargs):
        parents.append(os.path.dirname(os.path.realpath(source, strict=True)))
        return actual_link(source, destination, *args, **kwargs)

    monkeypatch.setattr(os, "link", observe)
    result = command(link / ".." / path.name, capsys, "--apply")
    assert parents == [str(private.resolve())]
    assert (private / result["backup"]).read_bytes() == RAW


def test_recompaction_backs_up_matching_marker_and_detects_interruption(path, capsys, monkeypatch):
    command(path, capsys, "--apply")
    marker = report_files.marker_path(path)
    assert json.loads(marker.read_bytes())["generation"] == 1
    with report_files.sender_lock(path):
        state = report_files.read(path)
        state["slots"][next(iter(RETRY))] = "closed"
        report_files.publish(path, state)
    original = path.read_bytes()
    old_marker = marker.read_bytes()
    assert json.loads(old_marker)["generation"] == 2
    with monkeypatch.context() as patch:
        def stop(*args, **kwargs):
            raise KeyboardInterrupt

        patch.setattr(report_files, "publish", stop)
        with pytest.raises(KeyboardInterrupt):
            maintenance.main(["compact-reports", str(path.parent), "--apply"])
    assert path.read_bytes() == original and marker.read_bytes() == old_marker
    assert next(path.parent.glob("reports.json.bak.2.*")).read_bytes() == original
    assert next(path.parent.glob("reports.json.migrated.bak.2.*")).read_bytes() == old_marker
    with pytest.raises(ValueError):
        report_files.read(path)
    command(path, capsys, "--apply", error=True)


def test_interruption_before_marker_backup_preserves_evidence(path, capsys, monkeypatch):
    command(path, capsys, "--apply")
    with report_files.sender_lock(path):
        state = report_files.read(path)
        state["slots"][next(iter(RETRY))] = "closed"
        report_files.publish(path, state)
    marker = report_files.marker_path(path)
    original = path.read_bytes()
    marker_raw = marker.read_bytes()
    backup = report_maintenance._backup
    calls = []

    def interrupt_second(target, raw, identifier):
        calls.append(target)
        if len(calls) == 2:
            raise OSError("interrupted before marker backup")
        return backup(target, raw, identifier)

    with monkeypatch.context() as patch:
        patch.setattr(report_maintenance, "_backup", interrupt_second)
        command(path, capsys, "--apply", error=True)
    assert calls == [path, marker]
    assert path.read_bytes() == report_files.mirror_path(path).read_bytes() == original
    assert marker.read_bytes() == marker_raw
    assert next(path.parent.glob("reports.json.bak.2.*")).read_bytes() == original
    assert not list(path.parent.glob("reports.json.migrated.bak.2.*"))
    with pytest.raises(ValueError, match="backup conflicts"):
        report_files.read(path)
    command(path, capsys, error=True)

    # An operator may only do this after independently verifying freshness.
    restored = path.parent / "verified-restore"
    restored.mkdir(mode=0o700)
    restored_primary = restored / path.name
    restored_primary.write_bytes(original)
    report_files.mirror_path(restored_primary).write_bytes(original)
    report_files.marker_path(restored_primary).write_bytes(marker_raw)
    for target in restored.iterdir():
        target.chmod(0o600)
    assert report_files.read(restored_primary) == state
    assert command(restored_primary, capsys, "--apply")["changed"]


@pytest.mark.parametrize("change", [True, False])
def test_digest_only_upgrade_and_repair_with_or_without_compaction(path, capsys, change):
    command(path, capsys, "--apply")
    marker = report_files.marker_path(path)
    if change:
        with report_files.sender_lock(path):
            state = report_files.read(path)
            state["slots"][next(iter(RETRY))] = "closed"
            report_files.publish(path, state)
    previous = path.read_bytes()
    old = json.dumps({"version": 2, "digest": report_files._digest(previous)}).encode()
    marker.write_bytes(old)
    with pytest.raises(ValueError):
        report_files.read(path)
    preview = command(path, capsys)
    assert preview["repair_marker"] and preview["changed"] is change
    assert marker.read_bytes() == old
    result = command(path, capsys, "--apply")
    assert result["repair_marker"] and result["changed"] is change
    if change:
        assert (path.parent / result["backup"]).read_bytes() == previous
        assert (path.parent / result["marker_backup"]).read_bytes() == old
        assert path.read_bytes() != previous
    else:
        assert result["backup"] is result["marker_backup"] is None
        assert path.read_bytes() == previous
    checked = command(path, capsys)
    assert not checked["changed"] and not checked["repair_marker"]
    assert report_files.read(path)["version"] == 2


@pytest.mark.parametrize("missing", ["fcntl", "O_NOFOLLOW"])
def test_missing_lock_support_stops_apply_and_sender(path, capsys, monkeypatch, missing):
    if missing == "fcntl":
        monkeypatch.setattr(report_files.state_util, "fcntl", None)
    else:
        monkeypatch.delattr(os, missing)
    command(path, capsys, "--apply", error=True)
    with pytest.raises(OSError), report_files.sender_lock(path):
        pytest.fail("lock unexpectedly granted")
    assert path.read_bytes() == RAW


def test_backup_and_marker_restore_in_new_private_directory(path, capsys):
    command(path, capsys, "--apply")
    with report_files.sender_lock(path):
        state = report_files.read(path)
        state["slots"][next(iter(RETRY))] = "closed"
        report_files.publish(path, state)
    previous_marker = report_files.marker_path(path).read_bytes()
    result = command(path, capsys, "--apply")
    restored = path.parent / "restore"
    restored.mkdir(mode=0o700)
    primary = restored / "reports.json"
    previous = (path.parent / result["backup"]).read_bytes()
    primary.write_bytes(previous)
    report_files.mirror_path(primary).write_bytes(previous)
    marker = report_files.marker_path(primary)
    marker.write_bytes((path.parent / result["marker_backup"]).read_bytes())
    for target in restored.iterdir():
        target.chmod(0o600)
    assert marker.read_bytes() == previous_marker
    assert report_files.read(primary, required=True) == state
    assert command(primary, capsys, "--apply")["changed"]
    assert command(primary, capsys)["changed"] is False


@pytest.mark.parametrize("generation", [True, None, 0, -1, 1.0, "1", 2, 2**63])
def test_modified_generation_cannot_authorize_a_restore(path, capsys, generation):
    command(path, capsys, "--apply")
    marker = report_files.marker_path(path)
    marker.write_text(json.dumps(dict(json.loads(marker.read_bytes()), generation=generation)))
    before = marker.read_bytes()
    with pytest.raises(ValueError):
        report_files.read(path)
    command(path, capsys, "--apply", error=True)
    assert marker.read_bytes() == before


def test_upgrade_with_original_unnumbered_backup(path, capsys):
    first = command(path, capsys, "--apply")
    backup = path.parent / first["backup"]
    legacy = backup.rename(path.parent / ("reports.json.bak." + "a" * 32))
    marker = report_files.marker_path(path)
    marker.write_bytes(b'{"version":2}')
    assert command(path, capsys)["repair_marker"]
    assert command(path, capsys, "--apply")["repair_marker"]
    assert legacy.read_bytes() == RAW
    assert report_files.read(path, required=True)["version"] == 2


@pytest.mark.parametrize("number", ["0.12345678901234567890123456789", "1e-400"])
def test_inexact_number_fails_before_backup(path, capsys, number):
    raw = ('{"version":1,"slots":{"unknown":[' + number + ']}}').encode()
    path.write_bytes(raw)
    command(path, capsys, error=True)
    command(path, capsys, "--apply", error=True)
    assert path.read_bytes() == raw
    assert not list(path.parent.glob("reports.json.bak.*"))
