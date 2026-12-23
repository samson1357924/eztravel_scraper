"""The importer only consumes private, offline JSON supplied on stdin."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
import os
import stat
from types import SimpleNamespace

import pytest

from backend.calendar import Criteria, Export, OfflineCalendar
from backend.calendar_import import MAX_BYTES, PublishedDurabilityUnknown, import_calendar
from backend.cli import main


def window(*, age=3, price=1234, month="2028-02-01", day="2028-02-29"):
    return json.dumps(
        {
            "criteria": {"origin": "TPE", "destination": "NRT"},
            "first_month": month,
            "observed_at": (datetime.now(UTC) - timedelta(hours=age)).isoformat(),
            "currency": "TWD",
            "verified": False,
            "days": [{"date": day, "status": "price", "price_minor": price}],
        }
    ).encode()


def publish(root, raw):
    preview = import_calendar(root, BytesIO(raw))
    result = import_calendar(root, BytesIO(raw), preview["digest"])
    assert result == preview | {"committed": True}
    return root / "calendar" / result["target"]


def test_cli_preview_and_confirm(tmp_path, capsys, monkeypatch):
    args = ["--data-dir", str(tmp_path), "import-calendar"]
    raw = window(month="2027-12-01", day="2028-01-01")

    def invoke(extra, body=raw):
        monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(body)))
        return main(args + extra)

    assert invoke([]) == 0
    result = json.loads(capsys.readouterr().out)
    assert not list(tmp_path.iterdir())
    assert result["action"] == "create" and not result["committed"]
    assert result["counts"] == {"price": 1, "missing": 61}
    assert result["source_requests"] is None and result["http_requests"] == 0
    confirm = ["--confirm", result["digest"]]
    assert invoke(confirm, raw + b" ") == 1
    assert not list(tmp_path.iterdir())
    assert invoke(confirm) == 0
    path = tmp_path / "calendar" / result["target"]
    assert path.read_bytes() == raw
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert invoke(confirm) == 1


def test_preview_binds_previous_window_and_refreshes_worker(tmp_path):
    original = window()
    path = publish(tmp_path, original)
    first = path.stat().st_ino
    publish(tmp_path, original)
    assert path.stat().st_ino == first
    calendar = OfflineCalendar(path.parent, timedelta(days=7))
    assert calendar.import_file(path.name).days[0].price_minor == 1234
    latest = window(age=1, price=3456)
    preview = import_calendar(tmp_path, BytesIO(latest))
    assert preview["action"] == "replace"
    intermediate = window(age=2, price=2345)
    publish(tmp_path, intermediate)
    with pytest.raises(ValueError):
        import_calendar(tmp_path, BytesIO(latest), preview["digest"])
    assert path.read_bytes() == intermediate
    publish(tmp_path, latest)
    assert calendar.import_file(path.name).days[0].price_minor == 3456


def test_bad_inputs_and_manual_newer_file_leave_original(tmp_path):
    raw = window()
    path = publish(tmp_path, raw)
    for data in (
        b"x" * (MAX_BYTES + 1),
        b"{",
        raw.replace(b'"TWD"', b'"USD"'),
        raw.replace(b'"TWD"', b'"USD","currency":"TWD"'),
        window(price=True),
        window(day="2027-02-29"),
        window(age=8 * 24),
        window(age=-2),
        window(age=4),
        raw.replace(b'price_minor": 1234', b'price_minor": 3456'),
    ):
        with pytest.raises(ValueError):
            import_calendar(tmp_path, BytesIO(data))
        assert path.read_bytes() == raw
    (path.parent / "manual.json").write_bytes(window(age=1))
    with pytest.raises(ValueError):
        import_calendar(tmp_path, BytesIO(window(age=2)))
    assert Export.from_bytes(path.read_bytes()).days[0].price_minor == 1234


@pytest.mark.parametrize("link", ["root", "directory", "file"])
def test_refuse_links(tmp_path, link):
    root = tmp_path / "data"
    root.mkdir(mode=0o700)
    raw = window()
    path = publish(root, raw)
    victim = {"root": root, "directory": path.parent, "file": path}[link]
    moved = tmp_path / "moved"
    victim.rename(moved)
    victim.symlink_to(moved)
    with pytest.raises((OSError, ValueError)):
        import_calendar(root, BytesIO(window(age=1)))
    assert path.read_bytes() == raw


def test_publish_failure_leaves_original_and_no_temporary_files(tmp_path, monkeypatch):
    original = window()
    path = publish(tmp_path, original)

    def full(*a, **kw):
        raise OSError("no space")

    monkeypatch.setattr("os.replace", full)
    with pytest.raises(OSError):
        publish(tmp_path, window(age=1))
    assert list(tmp_path.iterdir()) == [path.parent]
    assert list(path.parent.iterdir()) == [path]
    assert path.read_bytes() == original


def test_durability_unknown_cli_and_repreview(tmp_path, capsys, monkeypatch):
    original = window(age=3, price=1234)
    path = publish(tmp_path, original)
    updated = window(age=1, price=5678)

    real_fsync = os.fsync

    def fail_dir_fsync(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("dir sync failed")
        return real_fsync(fd)

    preview = import_calendar(str(tmp_path), BytesIO(updated))
    assert preview["action"] == "replace"

    monkeypatch.setattr("os.fsync", fail_dir_fsync)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(updated)))
    exit_code = main(
        ["--data-dir", str(tmp_path), "import-calendar", "--confirm", preview["digest"]]
    )
    captured = capsys.readouterr()
    assert exit_code == 1
    assert captured.out == ""
    assert (
        "PublishedDurabilityUnknown: export published but directory sync failed; "
        "inspect storage and re-preview before retrying"
    ) in captured.err
    assert "check input and permissions" not in captured.err
    assert path.read_bytes() == updated
    assert [p.name for p in tmp_path.iterdir()] == ["calendar"]

    repreview = import_calendar(tmp_path, BytesIO(updated))
    assert repreview["action"] == "unchanged"
    assert repreview["committed"] is False
    # Confirming unchanged does not sync directories.
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(updated)))
    assert (
        main(
            [
                "--data-dir",
                str(tmp_path),
                "import-calendar",
                "--confirm",
                repreview["digest"],
            ]
        )
        == 0
    )


def test_durability_unknown_when_root_fsync_fails(tmp_path, monkeypatch):
    original = window(age=3, price=1234)
    path = publish(tmp_path, original)
    updated = window(age=1, price=2222)
    real_fsync = os.fsync
    dir_syncs = 0

    def fail_second_dir_fsync(fd):
        nonlocal dir_syncs
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            dir_syncs += 1
            if dir_syncs == 2:
                raise OSError("root sync failed")
        return real_fsync(fd)

    preview = import_calendar(tmp_path, BytesIO(updated))
    monkeypatch.setattr("os.fsync", fail_second_dir_fsync)
    with pytest.raises(PublishedDurabilityUnknown):
        import_calendar(tmp_path, BytesIO(updated), preview["digest"])
    assert path.read_bytes() == updated


def test_unlink_failure_preserves_original_error_and_next_publish_cleans_orphans(
    tmp_path, monkeypatch
):
    original = window(age=3, price=1234)
    path = publish(tmp_path, original)
    updated = window(age=1, price=3456)
    preview = import_calendar(tmp_path, BytesIO(updated))

    def fail_replace(*_a, **_kw):
        raise OSError("replace failed")

    def fail_unlink(*_a, **_kw):
        raise OSError("unlink failed")

    monkeypatch.setattr("os.replace", fail_replace)
    monkeypatch.setattr("os.unlink", fail_unlink)
    with pytest.raises(OSError, match="replace failed"):
        import_calendar(tmp_path, BytesIO(updated), preview["digest"])
    assert path.read_bytes() == original
    orphans = [p for p in tmp_path.iterdir() if p.name.startswith(".import-")]
    assert len(orphans) == 1

    monkeypatch.undo()
    # Non-regular or non-.import- entries must survive orphan cleanup.
    keep_file = tmp_path / "keep.txt"
    keep_file.write_text("ok")
    symlink_orphan = tmp_path / ".import-symlink"
    symlink_orphan.symlink_to(keep_file)

    publish(tmp_path, updated)
    assert path.read_bytes() == updated
    assert not orphans[0].exists()
    assert keep_file.exists()
    assert symlink_orphan.is_symlink()


def test_fdopen_failure_does_not_leak_fds(tmp_path, monkeypatch):
    original = window(age=3, price=1234)
    publish(tmp_path, original)
    updated = window(age=1, price=2345)
    preview = import_calendar(tmp_path, BytesIO(updated))

    real_open = os.open
    real_fdopen = os.fdopen
    opened: list[int] = []

    def track_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def fail_fdopen_read(fd, mode, *args, **kwargs):
        if mode == "rb":
            raise RuntimeError("fdopen read boom")
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr("os.open", track_open)
    monkeypatch.setattr("os.fdopen", fail_fdopen_read)
    with pytest.raises(RuntimeError, match="fdopen read boom"):
        import_calendar(tmp_path, BytesIO(updated))
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)

    opened.clear()

    def fail_fdopen_write(fd, mode, *args, **kwargs):
        if mode == "wb":
            raise RuntimeError("fdopen write boom")
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr("os.fdopen", fail_fdopen_write)
    with pytest.raises(RuntimeError, match="fdopen write boom"):
        import_calendar(tmp_path, BytesIO(updated), preview["digest"])
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".import-")]


def test_cross_filesystem_calendar_rejected_at_preview(tmp_path, monkeypatch):
    publish(tmp_path, window(age=3))
    cal_dir = tmp_path / "calendar"
    cal_ino = cal_dir.stat().st_ino
    real_fstat = os.fstat

    def fake_fstat(fd):
        info = real_fstat(fd)
        if info.st_ino == cal_ino:
            values = list(info)
            values[2] = info.st_dev + 1
            return os.stat_result(values)
        return info

    monkeypatch.setattr("os.fstat", fake_fstat)
    with pytest.raises(ValueError, match="calendar must share filesystem"):
        import_calendar(tmp_path, BytesIO(window(age=1)))


def test_relaxed_data_dir_permissions_after_flock_rejected(tmp_path, monkeypatch):
    tmp_path.chmod(0o700)
    import fcntl

    real_flock = fcntl.flock

    def relax_during_flock(fd, op):
        real_flock(fd, op)
        tmp_path.chmod(0o755)

    monkeypatch.setattr("fcntl.flock", relax_during_flock)
    with pytest.raises(PermissionError, match="private directory required"):
        import_calendar(tmp_path, BytesIO(window(age=1)))


def test_oversize_existing_export_rejected_without_reading(tmp_path, monkeypatch):
    cal_dir = tmp_path / "calendar"
    cal_dir.mkdir(mode=0o700)
    big = cal_dir / "big.json"
    big.write_bytes(b"{}")
    os.truncate(big, MAX_BYTES + 1)

    real_fdopen = os.fdopen

    def guarded_fdopen(fd, mode, *args, **kwargs):
        stream = real_fdopen(fd, mode, *args, **kwargs)
        if mode == "rb":
            def forbid_read(*_a, **_kw):
                raise AssertionError("stream.read should not be called")

            monkeypatch.setattr(stream, "read", forbid_read)
        return stream

    monkeypatch.setattr("os.fdopen", guarded_fdopen)
    with pytest.raises(ValueError, match="invalid export size"):
        import_calendar(tmp_path, BytesIO(window(age=1)))


def test_inventory_rejects_file_mutated_during_read(tmp_path, monkeypatch):
    path = publish(tmp_path, window(age=3))
    real_fdopen = os.fdopen

    def mutating_fdopen(fd, mode, *args, **kwargs):
        stream = real_fdopen(fd, mode, *args, **kwargs)
        if mode == "rb":
            real_read = stream.read

            def mutate_and_read(n=-1):
                data = real_read(n)
                st = path.stat()
                os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
                return data

            monkeypatch.setattr(stream, "read", mutate_and_read)
        return stream

    monkeypatch.setattr("os.fdopen", mutating_fdopen)
    with pytest.raises(ValueError, match="export changed during read"):
        import_calendar(tmp_path, BytesIO(window(age=1)))


def test_hardlink_and_unexpected_target_rejected(tmp_path):
    raw = window(age=3)
    path = publish(tmp_path, raw)
    # Unexpected target mode
    path.chmod(0o644)
    with pytest.raises(ValueError, match="unexpected target"):
        import_calendar(tmp_path, BytesIO(window(age=1)))
    path.chmod(0o600)

    # Unexpected target content (different window/route inside target filename)
    wrong = window(age=3, month="2028-03-01", day="2028-03-02")
    path.write_bytes(wrong)
    with pytest.raises(ValueError, match="unexpected target"):
        import_calendar(tmp_path, BytesIO(window(age=1)))
    path.write_bytes(raw)

    # Hardlink (st_nlink != 1)
    hardlink = tmp_path / "hardlink.json"
    os.link(path, hardlink)
    try:
        with pytest.raises(ValueError, match="expected standalone export"):
            import_calendar(tmp_path, BytesIO(window(age=1)))
    finally:
        hardlink.unlink()


def test_directory_scan_limit_boundary(tmp_path):
    cal_dir = tmp_path / "calendar"
    cal_dir.mkdir(mode=0o700)
    limit = OfflineCalendar.scan_limit
    for i in range(limit - 1):
        (cal_dir / f"note-{i}.txt").touch()

    # 4095 non-target files -> creating the 4096th entry succeeds.
    target = publish(tmp_path, window(age=3))
    assert len(list(cal_dir.iterdir())) == limit
    # 4095 non-target + 1 target = 4096 -> replacing target succeeds.
    publish(tmp_path, window(age=2, price=2345))

    # 4096 non-target files (no target) -> creating a new target would be 4097 -> fail.
    target.unlink()
    (cal_dir / f"note-{limit - 1}.txt").touch()
    with pytest.raises(ValueError, match="calendar directory full"):
        import_calendar(tmp_path, BytesIO(window(age=1)))

    # 4096 non-target + 1 target = 4097 -> fail even when replacing.
    target.write_bytes(window(age=2, price=2345))
    target.chmod(0o600)
    with pytest.raises(ValueError, match="calendar directory full"):
        import_calendar(tmp_path, BytesIO(window(age=1)))


def test_display_twd_preview_and_confirm(tmp_path):
    raw = json.dumps(
        {
            "criteria": {"origin": "TPE", "destination": "NRT"},
            "first_month": "2028-02-01",
            "observed_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
            "currency": "TWD",
            "verified": False,
            "days": [
                {"date": "2028-02-01", "display_twd": "3,426"},
                {"date": "2028-02-02", "display_twd": ""},
                {"date": "2028-02-03", "display_twd": "查價"},
                {"date": "2028-02-04", "display_twd": "1.3萬"},
            ],
        }
    ).encode()
    preview = import_calendar(tmp_path, BytesIO(raw))
    assert preview["counts"] == {
        "price": 1,
        "blank": 1,
        "not_loaded": 2,
        "missing": 56,
    }
    path = publish(tmp_path, raw)
    calendar = OfflineCalendar(path.parent, timedelta(days=7))
    imported = calendar.import_file(path.name)
    assert imported.days[0].price_minor == 342600


def test_cli_rejects_empty_confirm_and_abbreviated_flag(tmp_path, monkeypatch):
    raw = window(age=1)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(raw)))
    assert main(["--data-dir", str(tmp_path), "import-calendar", "--confirm", ""]) == 1

    preview = import_calendar(tmp_path, BytesIO(raw))
    monkeypatch.setattr("sys.stdin", SimpleNamespace(buffer=BytesIO(raw)))
    with pytest.raises(SystemExit) as exc:
        main(["--data-dir", str(tmp_path), "import-calendar", "--conf", preview["digest"]])
    assert exc.value.code == 2


def test_cross_window_overlap_uses_newer_window_without_backfill(tmp_path):
    jan_feb = window(age=3, price=1111, month="2028-01-01", day="2028-02-29")
    publish(tmp_path, jan_feb)

    feb_mar = window(age=1, price=2222, month="2028-02-01", day="2028-03-01")
    preview = import_calendar(tmp_path, BytesIO(feb_mar))
    assert preview["counts"] == {"price": 1, "missing": 59}
    publish(tmp_path, feb_mar)

    now = datetime.now(UTC)
    calendar = OfflineCalendar(tmp_path / "calendar", timedelta(days=7))
    criteria = Criteria(origin="TPE", destination="NRT")
    from datetime import date

    start, end = date(2028, 2, 28), date(2028, 3, 1)
    calendar.scan(criteria, start, end, now, lambda _: None)
    rows = calendar.query(criteria, start, end, now)
    assert [(r.date.isoformat(), r.status, r.price_minor) for r in rows] == [
        ("2028-02-28", "missing", None),
        ("2028-02-29", "missing", None),
        ("2028-03-01", "price", 2222),
    ]


def test_stale_input_rejected_before_scanning_calendar(tmp_path, monkeypatch):
    def fail_inventory(*_a, **_kw):
        raise AssertionError("_inventory must not run for stale input")

    monkeypatch.setattr("backend.calendar_import._inventory", fail_inventory)
    cal_dir = tmp_path / "calendar"
    cal_dir.mkdir(mode=0o700)
    (cal_dir / "bad.json").symlink_to(tmp_path / "missing")

    with pytest.raises(ValueError, match="stale or future observation"):
        import_calendar(tmp_path, BytesIO(window(age=8 * 24)))
    with pytest.raises(ValueError, match="stale or future observation"):
        import_calendar(tmp_path, BytesIO(window(age=-2)))


def test_direct_window_is_separate_from_legacy(tmp_path):
    raw = window()
    legacy = publish(tmp_path, raw)
    payload = json.loads(raw)
    payload["criteria"]["direct_only"] = True
    direct = json.dumps(payload).encode()
    preview = import_calendar(tmp_path, BytesIO(direct))
    assert preview["criteria"]["direct_only"] is True
    assert preview["action"] == "create"
    with pytest.raises(ValueError, match="preview changed"):
        import_calendar(tmp_path, BytesIO(raw), preview["digest"])
    assert publish(tmp_path, direct).name == "TPE-NRT-2028-02-01-direct.json"
    assert legacy.read_bytes() == raw
    for invalid in ("true", 1, None):
        payload["criteria"]["direct_only"] = invalid
        with pytest.raises(ValueError):
            Export.model_validate(payload)
