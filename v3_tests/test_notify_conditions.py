"""Isolated worker and bound channels with synthetic HTTP and notification transports."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests

from backend import channels, detail
from backend.contracts import TaskSpec
from backend.store import migrate
from backend.worker import Worker
from v3_tests.test_channels import LINE
from v3_tests.test_worker_conditions import (
    DAY, NOW, check_count, listings, offer, prices, ranked, result,
)


@pytest.mark.parametrize("case", ["silent", "observe", "disabled", "eligible", "malformed", "no_budget", "partial"])
def test_notification_only_transport_and_accounting(tmp_path, monkeypatch, case):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setattr(detail.time, "sleep", Mock())
    rows = [offer(n) for n in (100, 150, 170, 200)]
    http = Mock(side_effect=[
        *listings(rows), prices(rows), result({"rebookTag": "TWD30起"}),
        result(None),
        # The second source is a prices call. A penalties object here is invalid.
        result({"rebookTag": "TWD20起"} if case == "malformed" else []),
    ])
    monkeypatch.setattr(requests, "post", http)
    if case in ("no_budget", "partial"):
        monkeypatch.setattr(detail.request_ledger, "DAILY_REQUEST_BUDGET",
                            2 if case == "no_budget" else 4)
    sent = []

    def notify(provider, body, *, send_gate, **kwargs):
        assert send_gate()
        sent.append(body)
        return SimpleNamespace(line="sent", telegram="sent" if len(sent) > 2 else "failed")

    monkeypatch.setattr(channels, "send_notification", notify)
    now = NOW
    worker = Worker(tmp_path, now=lambda: now)
    if case != "disabled":
        worker.channels.update("line", True, LINE)
        worker.channels.update("telegram", True, dict(TELEGRAM_BOT_TOKEN="fake", TELEGRAM_CHAT_ID="chat"))
    spec = TaskSpec(
        name="test", origin="AAA", destination="BBB", direct_only=True, start_date=DAY,
        end_date=DAY, enabled=False, notify_first=case != "silent", best_fare=case != "silent",
        history_low=case != "silent", observe=case == "observe", enrichment="notify",
    )
    task = worker.store.create_task(spec, NOW)
    run = worker.store.enqueue(task["id"], NOW)
    worker.tick()
    done = worker.store.get_run(run["id"])
    assert done["status"] == "succeeded"
    expected = {"eligible": 6, "malformed": 6, "partial": 4}.get(case, 2)
    check_count(tmp_path, http, done, expected)
    if case in ("silent", "observe", "disabled"):
        assert not sent
        return
    assert len(sent) == 2
    assert len(worker.store.list_events(task["id"])) == 1
    if expected > 2:
        endpoints = ["list", "list", "prices", "penalties", "penalties", "prices"]
        assert [call.args[0].split("/")[-1] for call in http.call_args_list] == endpoints[:expected]
        third = ranked(worker, done)[2]
        if case == "malformed":
            assert "baggage_kg" not in third and third["condition_status"] == "unmatched"
        else:
            assert third["baggage_kg"] == 15
    now += timedelta(minutes=2)
    worker.tick()
    assert len(sent) == 3
    assert len(worker.store.list_events(task["id"])) == 1
    check_count(tmp_path, http, worker.store.get_run(run["id"]), expected)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            data = path.read_bytes()
            for row in rows:
                for key in ("remarkId", "routeSearchToken"):
                    assert row[key].encode() not in data
