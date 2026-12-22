"""Legacy settings remain inert, and the user controls first-hit notifications."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import json
from unittest.mock import Mock

import pytest

from backend.cli import main
from backend.store import Store, migrate
from backend.worker import Worker


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    config = tmp_path / "config.py"
    config.write_text(
        "FROM_CITY='TPE'\nTO_CITY='NRT'\nSTART_DATE='2030-03-04'\nEND_DATE='2030-03-04'\n"
        "RESOURCE_TYPES=['Ct']\nSCHEDULE_INTERVAL_MINUTES=120\nTARGET_PRICE=4000.25\n"
        "LINE_CHANNEL_ACCESS_TOKEN='do-not-copy'\nraise RuntimeError('do-not-execute')\n"
    )

    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2030, 3, 1, tzinfo=tz)

    monkeypatch.setattr("backend.cli.datetime", Clock)
    return ["--data-dir", str(tmp_path), "add", "--legacy", str(config)]


def test_dry_run_offline_and_sanitized(legacy, tmp_path, capsys):
    assert main(legacy + ["--dry-run"]) == 0
    captured = capsys.readouterr()
    assert "do-not" not in captured.out + captured.err
    preview = json.loads(captured.out)
    assert preview["dry_run"] and not preview["expired"]
    spec = preview["spec"]
    assert spec["sources"] == ["Ct"] and spec["mode"] == "detail"
    assert spec["interval_minutes"] == 120 and spec["rolling_days"] is None
    assert spec["target_price_minor"] == 400025 and not spec["notify_first"]
    assert "EZTRAVEL_ALLOW_LIVE" in captured.out
    assert "首筆" in captured.out
    assert not (tmp_path / "monitor.sqlite3").exists()
    (tmp_path / "config.py").write_text("FROM_CITY='do-not-leak'\n")
    assert main(legacy + ["--dry-run"]) == 1
    captured = capsys.readouterr()
    assert "do-not" not in captured.err and not captured.out


@pytest.mark.parametrize(
    "flags,first",
    [([], False), (["--no-notify-first"], False), (["--notify-first"], True)],
)
def test_real_worker_uses_previewed_first_hit_policy(
    tmp_path, legacy, capsys, flags, first
):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    assert main(legacy + flags + ["--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert not Store(path).list_tasks()
    assert main(legacy + flags) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["spec"] == preview["spec"]
    assert created["spec"]["alert_ttl_minutes"] == 60
    assert any("60 分鐘" in note and "觀測時間" in note for note in preview["notes"])
    assert created["spec"]["notify_first"] is first
    channels = Mock()
    channels.enabled.return_value = ["line"]
    channels.send.return_value = True
    price = 400025
    provider = Mock()
    provider.fetch.side_effect = lambda spec, day, source, now: dict(
        observed_at=now,
        status="price",
        price_minor=price,
        complete=True,
        verified=False,
        requests=0,
    )
    now = datetime(2030, 3, 1, tzinfo=UTC)
    worker = Worker(
        tmp_path,
        now=lambda: now,
        channels=channels,
        provider_factory=lambda *args, **kwargs: nullcontext(provider),
    )
    assert worker.tick()["status"] == "succeeded"
    assert channels.send.call_count == int(first)
    assert len(worker.store.list_events()) == int(first)
    if first:
        assert worker.store.list_events()[0]["rule"] == "first,target"
    price -= 1
    now += timedelta(hours=2)
    assert worker.tick()["status"] == "succeeded"
    assert channels.send.call_count == int(first) + 1
    assert worker.store.list_events()[0]["rule"] == "target"


def test_legacy_options_cannot_change_json_task(tmp_path, legacy):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    file = tmp_path / "task.json"
    file.write_text(
        json.dumps(dict(name="trip", origin="TPE", destination="NRT", rolling_days=1))
    )
    for option in ("--dry-run", "--notify-first", "--no-notify-first"):
        assert main(legacy[:3] + ["--json", str(file), option]) == 1
    assert not Store(path).list_tasks()


def test_legacy_preview_expired_and_default_timezone_notes(tmp_path, legacy, capsys):
    config = tmp_path / "config.py"
    assert main(legacy + ["--dry-run"]) == 0
    valid_preview = json.loads(capsys.readouterr().out)
    assert any("預設時區為 Asia/Taipei" in note for note in valid_preview["notes"])

    config.write_text(
        "FROM_CITY='TPE'\nTO_CITY='NRT'\nSTART_DATE='2029-01-01'\nEND_DATE='2029-01-02'\n"
    )
    assert main(legacy + ["--dry-run"]) == 0
    expired_preview = json.loads(capsys.readouterr().out)
    assert expired_preview["expired"] is True
    notes_text = "\n".join(expired_preview["notes"])
    assert "Asia/Taipei" in notes_text
    assert "next_run_at = null" in notes_text
    assert "無法手動執行" in notes_text
    assert "匯入後排程預設啟用" not in notes_text

    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    assert main(legacy) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["next_run_at"] is None


@pytest.mark.parametrize(
    "snippet",
    [
        "if True:\n    TARGET_PRICE = 1000\n",
        "RESOURCE_TYPES = ['Ct']\nRESOURCE_TYPES.append('EzTravel')\n",
        "TARGET_PRICE = 1000\ndel TARGET_PRICE\n",
        "from other import *\n",
    ],
)
def test_legacy_rejects_conditional_mutating_and_opaque_config(
    tmp_path, legacy, snippet
):
    config = tmp_path / "config.py"
    base = (
        "FROM_CITY='TPE'\nTO_CITY='NRT'\nSTART_DATE='2030-03-04'\nEND_DATE='2030-03-04'\n"
    )
    config.write_text(base + snippet)
    assert main(legacy + ["--dry-run"]) == 1
    assert not (tmp_path / "monitor.sqlite3").exists()


@pytest.mark.parametrize("notify_first", [False, True])
def test_legacy_without_target_price_notes(tmp_path, legacy, capsys, notify_first):
    config = tmp_path / "config.py"
    config.write_text(
        "FROM_CITY='TPE'\nTO_CITY='NRT'\nSTART_DATE='2030-03-04'\nEND_DATE='2030-03-04'\n"
    )
    flags = ["--notify-first"] if notify_first else []
    assert main(legacy + flags + ["--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["spec"]["target_price_minor"] is None
    assert preview["spec"]["notify_first"] is notify_first
    notes_text = "\n".join(preview["notes"])
    assert "未設定門檻，只記錄票價" in notes_text
    if notify_first:
        assert "notify_first=true" in notes_text
        assert "目前尚無有效門檻" in notes_text
    else:
        assert "notify_first=true" not in notes_text


@pytest.mark.parametrize("minutes,valid", [(4, False), (5, True), (15, True), (60, True)])
def test_legacy_import_interval_boundaries(tmp_path, minutes, valid):
    from backend.cli import legacy_spec

    path = tmp_path / "legacy.py"
    path.write_text(
        "FROM_CITY='TPE'\nTO_CITY='NRT'\nSTART_DATE='2030-03-04'\n"
        f"END_DATE='2030-03-04'\nSCHEDULE_INTERVAL_MINUTES={minutes}\n"
    )
    if valid:
        assert legacy_spec(path).interval_minutes == minutes
    else:
        with pytest.raises(ValueError):
            legacy_spec(path)
