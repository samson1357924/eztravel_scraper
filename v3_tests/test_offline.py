import socket

import pytest


def test_external_dns_is_disabled():
    with pytest.raises(OSError, match="network disabled"):
        socket.getaddrinfo("192.0.2.1", 443, flags=socket.AI_NUMERICHOST)


@pytest.mark.parametrize("first", ["run_schedule", "scraper", "backend.api"])
def test_cold_imports_do_not_touch_runtime_state(tmp_path, first):
    """Start a clean interpreter without the CLI suite's fake config module."""
    import os
    from pathlib import Path
    import shutil
    import subprocess
    import sys

    root = Path(__file__).resolve().parents[1]
    for directory in (root, root / "backend"):
        target = tmp_path / directory.relative_to(root)
        target.mkdir(exist_ok=True)
        for path in directory.glob("*.py"):
            if path.name not in {"config.py", "credentials.py"}:
                shutil.copyfile(path, target / path.name)

    (tmp_path / "config.py").write_text("raise SystemExit(17)\n")
    (tmp_path / "config.json").write_text("{")
    probe = """
import importlib
import logging
import os
import sys

attempts = []
def guard(event, args):
    if event == "open":
        path, _, flags = args
        sensitive = isinstance(path, (str, bytes)) and os.path.basename(
            os.fsdecode(path)
        ) in {"config.json", "config.py", "channels.json"}
        if not sensitive and not flags & (os.O_CREAT | os.O_TRUNC | os.O_WRONLY | os.O_RDWR):
            return
    elif event not in {"socket.connect", "socket.getaddrinfo", "subprocess.Popen",
                       "os.chmod", "os.mkdir", "os.remove", "os.rename", "sqlite3.connect"}:
        return
    attempts.append(event)
    raise AssertionError(event)

sys.path.insert(0, os.getcwd())
sys.addaudithook(guard)
handlers = logging.root.handlers[:]
importlib.import_module(sys.argv[1])
if sys.argv[1] == "run_schedule":
    assert "scraper" not in sys.modules
import scraper, run_schedule, backend.worker, backend.api, backend.cli, backend.detail
assert logging.root.handlers == handlers
assert not attempts, attempts
print("ready")
"""
    result = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe, first],
        cwd=tmp_path,
        env=dict(os.environ, SCHEDULER_LOG_PATH=str(tmp_path / "scheduler.log")),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "ready"
    assert not result.stderr


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo"])
def test_scheduler_refuses_unsafe_log(tmp_path, kind):
    import os
    import run_schedule

    target = tmp_path / "existing"
    target.write_text("unchanged")
    target.chmod(0o640)
    log = tmp_path / "schedule.log"
    if kind == "symlink":
        log.symlink_to(target)
    elif kind == "hardlink":
        log.hardlink_to(target)
    else:
        os.mkfifo(log)
    with pytest.raises(OSError):
        run_schedule.SecureRotatingFileHandler(log)
    assert target.read_text() == "unchanged"
    assert target.stat().st_mode & 0o777 == 0o640


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_child_source_change_prevents_old_recipient_notification(monkeypatch, stream):
    import subprocess
    from unittest.mock import Mock
    import run_schedule
    import sanitize_util

    result = subprocess.CompletedProcess([], 1, "", "")
    setattr(result, stream, sanitize_util.SOURCE_CHANGED_MESSAGE + "\n")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=result))
    monkeypatch.setattr(
        sanitize_util,
        "config_source_changed",
        lambda child_reported=False: child_reported,
    )
    notify = Mock()
    monkeypatch.setattr(run_schedule, "notify_failure", notify)
    assert (
        run_schedule.run_script("unused", "test", 30) == run_schedule.EXIT_CONFIG_ERROR
    )
    notify.assert_not_called()


def test_reread_failure_stops_next_scheduler_job(monkeypatch):
    import run_schedule
    import scraper
    from unittest.mock import Mock

    monkeypatch.setattr(run_schedule, "_SAFETY_STOPPED", False)
    child = Mock()
    monkeypatch.setattr(run_schedule.subprocess, "run", child)
    signal = scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_STATE_REREAD_FAILED
    run_schedule._latch_cooldown_persistence_failure((signal + "\n").encode())
    run_schedule.run_script("unused", "test")
    child.assert_not_called()
