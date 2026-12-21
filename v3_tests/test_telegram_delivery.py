"""Synthetic dispatch from an immutable event and its local fare catalog."""

from unittest.mock import Mock

import pytest

from backend import alerts
from backend.contracts import TaskSpec
from backend.alert_rendering import fits_telegram
from backend.store import Store, migrate
from v3_tests.test_catalog_store import catalog, offer
from v3_tests.test_offer_telegram import DAY, MINUTE, NOW


def queued(tmp_path, count):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="fixture", origin="TPE", destination="NRT", start_date=DAY, end_date=DAY,
        telegram_offer_count=count, history_low=True, notify_first=True, best_fare=True,
        enrichment="manual",
    )
    task = store.create_task(spec, NOW)
    key = task["id"]
    run = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    rows = [offer(41000, ticketing_minutes=i) for i in range(1, 11)]
    store.record_price(run, DAY, "Ct", NOW, "price", 41000, offers=rows[:3], catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    assert len(alerts.evaluate_run(store, run, NOW, ["telegram", "line"])) == 1
    store.update_task(key, spec.model_copy(update={"telegram_offer_count": 3}), task["version"], NOW)
    return store


@pytest.mark.parametrize("count", [1, 2, 6, 10])
def test_snapshot_retry_and_channel_isolation(tmp_path, count):
    store = queued(tmp_path, count)
    sent = []
    supplement = Mock()

    def send(channel, text):
        sent.append((channel, text))
        return channel == "line"

    alerts.deliver_due(store, NOW, send, supplement=supplement)
    first = dict(sent)
    assert len(sent) == 2 and "#" not in first["line"]
    body = first["telegram"]
    assert body.count("#") == count and "班號未知" in body
    for rank in range(1, count + 1):
        assert f"#{rank} TWD 410.00" in body
    retry = Mock(return_value=True)
    alerts.deliver_due(Store(store.path), NOW + MINUTE, retry, supplement=supplement)
    retry.assert_called_once_with("telegram", body)
    supplement.assert_not_called()


def test_utf16_truncation_keeps_whole_prefix(tmp_path, monkeypatch):
    store = queued(tmp_path, 10)
    monkeypatch.setattr(alerts, "_offer_line", lambda rank, *_: f"#{rank}" + "🛫" * 530 + "END")
    sent = {}
    alerts.deliver_due(store, NOW, lambda ch, text: sent.setdefault(ch, text) == text)
    body = sent["telegram"]
    assert fits_telegram(body) and body.count("END") == body.count("#") == 3
    assert "#3" in body and "WebUI 查看全部" in body
    assert body.splitlines()[-1].startswith("https://")


@pytest.mark.parametrize("count", [1, 2])
def test_displaced_winner_kept_on_count_or_size_limit(monkeypatch, count):
    rows = [dict(source="Ct"), dict(source="EzTravel")]
    event = dict(payload=dict(task_id="trip", departure_date=DAY, source="EzTravel"), run_id="run")
    group = dict(offers=rows[:count], complete=True, coverage=["Ct", "EzTravel"])
    monkeypatch.setattr(alerts, "comparison", lambda *a, **kw: group)
    monkeypatch.setattr(alerts, "_offer_line", lambda rank, *_: "#1" if rank == 1 else "#2" * 2100)
    monkeypatch.setattr(alerts, "_condition_lines", lambda *_: [])
    url = "https://example.invalid/booking"
    base = f"票價提醒\n\n觀測時間\n{url}"
    winner = f"票價提醒\nEZ777\n\n觀測時間\n{url}"
    variants, coverage = alerts._telegram_variants(None, event, NOW, base, winner_text=winner, limit=count)
    body, _, guarded = alerts._prepare_alert("telegram", None, winner, variants, coverage)
    assert guarded == group["coverage"]
    assert "EZ777" in body and "#1" in body and "#2" not in body
    assert ("WebUI 查看全部" in body) == (count == 2)
