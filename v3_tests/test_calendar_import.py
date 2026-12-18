"""The importer only consumes private, offline JSON supplied on stdin."""

from datetime import UTC, datetime, timedelta
from io import BytesIO
import json
from types import SimpleNamespace

import pytest

from backend.calendar import Export, OfflineCalendar
from backend.calendar_import import MAX_BYTES, import_calendar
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
