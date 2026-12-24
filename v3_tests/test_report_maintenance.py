"""Offline report maintenance with synthetic files and no database."""

import fcntl
import json
import os
import stat

import pytest

from backend import maintenance, report_files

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
    assert saved_marker == {"version": 2, "digest": report_files._digest(primary)}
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
    assert saved_marker == {"version": 2, "digest": report_files._digest(primary)}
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
