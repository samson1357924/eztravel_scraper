"""Synthetic dispatch from an immutable event and its local fare catalog."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend import alerts
from backend.channels import Channels
from backend.contracts import TaskSpec
from backend.alert_rendering import fits_telegram
from backend.store import Store, migrate
from v3_tests.test_catalog_store import catalog, offer
from v3_tests.test_offer_telegram import DAY, MINUTE, NOW


def route_tpe_nrt():
    return {
        "kind": "direct",
        "legs": [{
            "departure_city": "TPE", "departure_airport": "TPE",
            "arrival_city": "NRT", "arrival_airport": "NRT",
            "departure": f"{DAY}T06:00:00", "arrival": f"{DAY}T10:30:00",
            "stop_count": 0,
        }],
    }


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
    rows = [offer(41000, itinerary=route_tpe_nrt(), ticketing_minutes=i) for i in range(1, 11)]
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
    observed = NOW.isoformat()
    rows = [dict(source="Ct"), dict(source="EzTravel", price_minor=41000, observed_at=observed)]
    event = dict(payload=dict(task_id="trip", departure_date=DAY, source="EzTravel",
                              price_minor=41000, observed_at=observed), run_id="run")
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


@pytest.mark.parametrize("case", ["rich_mid", "plain_mid", "rich_overflow", "plain_overflow"])
def test_channels_cutoff_above_three_and_companion_drop(tmp_path, monkeypatch, case):
    rich_mode = case.startswith("rich_")
    overflow = case.endswith("_overflow")
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    channels = Channels(tmp_path)
    channels.update("telegram", True, dict(TELEGRAM_BOT_TOKEN="123456:fixture_token", TELEGRAM_CHAT_ID="123"))
    spec = TaskSpec(
        name="fixture", origin="TPE", destination="NRT", start_date=DAY, end_date=DAY,
        telegram_offer_count=6, history_low=True, notify_first=True, best_fare=False,
        target_price_minor=50000, alert_ttl_minutes=10, enrichment="never",
    )
    key = store.create_task(spec, NOW)["id"]
    run = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    rows = [offer(41000, itinerary=route_tpe_nrt(), ticketing_minutes=i) for i in range(1, 7)]
    store.record_price(run, DAY, "Ct", NOW, "price", 41000, offers=rows[:3], catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW - 9 * MINUTE, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    assert len(alerts.evaluate_run(store, run, NOW, channels.enabled_revisions())) == 1

    if overflow:
        monkeypatch.setattr(alerts, "_offer_line", lambda rank, *_: f"#{rank}" + "案" * 4100)
    else:
        monkeypatch.setattr(alerts, "_offer_line", lambda rank, *_: f"#{rank}" + ("案" * 3900 if rank == 5 else "ok"))
    if not rich_mode:
        monkeypatch.setattr(alerts, "render_alert", Mock(side_effect=ValueError("plain fallback")))

    sent = []

    def provider(_config, text, *, subject, send_gate, rich=None):
        entry = [text, rich, None]
        sent.append(entry)
        entry[2] = send_gate()
        return SimpleNamespace(telegram="sent")

    monkeypatch.setattr("backend.channels.send_notification", provider)
    # Expire the sold-out companion right before send_gate() runs.
    times = iter([NOW + timedelta(seconds=59), NOW + MINUTE, NOW + MINUTE])
    result, = alerts.deliver_due(store, NOW, channels, clock=lambda: next(times))
    assert result["status"] == "sent"
    if overflow:
        # variants[-1] drops companion coverage so an expired companion does not block the alert.
        assert len(sent) == 1
        text, rich, allowed = sent[0]
        assert allowed is True
        assert "#1" not in text and "WebUI 查看全部" in text
        assert text.splitlines()[-1].startswith("https://")
        assert (rich is not None) is rich_mode
    else:
        # Companion expired during send_gate(), so the second attempt falls back cleanly without comparisons.
        assert len(sent) == 2
        before_text, before_rich, before_allowed = sent[0]
        after_text, after_rich, after_allowed = sent[1]
        assert before_allowed is False and after_allowed is True
        assert "#4" in before_text and "#5" not in before_text and "WebUI 查看全部" in before_text
        assert "同輪最低方案" not in after_text
        if rich_mode:
            link = before_rich.telegram_entities[-1]
            assert link["type"] == "text_link" and before_text.endswith(link["url"])
            assert after_rich is not None
        else:
            assert before_rich is None and after_rich is None


def test_notify_baggage_truncation_preserves_compact_bag_lines(tmp_path, monkeypatch):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="bag", origin="TPE", destination="NRT", start_date=DAY, end_date=DAY,
        telegram_offer_count=6, history_low=True, notify_first=True, best_fare=True,
        enrichment="never", notify_baggage=True,
    )
    key = store.create_task(spec, NOW)["id"]
    run = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    terms = dict(
        condition_status="matched", baggage_evidence="detail", checked_baggage=True,
        baggage=[dict(segment=1, passenger="adult", check_in="1件每件23KG",
                      carry_on="1件", personal="1件", combined_kg=7)],
        penalties=[dict(kind="change", usage="機票完全未使用", passenger="adult",
                        period=f"起飛前{10 + i}小時或之前", fee="TWD500/人", allowed=True)
                   for i in range(12)],
    )
    rows = [offer(41000, itinerary=route_tpe_nrt(), ticketing_minutes=i) for i in range(1, 7)]
    enriched = [dict(item, **terms) for item in rows[:3]]
    store.record_price(run, DAY, "Ct", NOW, "price", 41000, offers=rows[:3], catalog=catalog(*rows))
    store.record_price(run, DAY, "EzTravel", NOW, "sold_out")
    store.finish(run, "succeeded", NOW, completed=2)
    store.enrich_offers(run, DAY, "Ct", enriched, deferred="notify")
    assert len(alerts.evaluate_run(store, run, NOW, ["telegram"])) == 1

    orig_offer_line = alerts._offer_line
    monkeypatch.setattr(
        alerts, "_offer_line",
        lambda rank, item, detailed=False: (
            orig_offer_line(rank, item, detailed) + ("填" * 3500 if rank == 5 else "")
        ),
    )
    sent = []
    alerts.deliver_due(store, NOW, lambda _, text: sent.append(text) or True)
    body, = sent
    assert fits_telegram(body)
    assert "#4 TWD 410.00" in body and "#5 TWD 410.00" not in body
    assert "航段 1 · 成人 · 免費託運行李 1 件，每件 23 kg" in body
    assert "手提 1件" not in body
    assert "WebUI 查看全部" in body


@pytest.mark.parametrize("overflow_all", [False, True])
def test_displaced_winner_disclaimer_and_overflow_ordering(monkeypatch, overflow_all):
    obs = NOW.isoformat()
    event = dict(payload=dict(task_id="trip", departure_date=DAY, source="EzTravel", observed_at=obs), run_id="run")
    group = dict(offers=[dict(source="Ct")], complete=True, coverage=["Ct", "EzTravel"])
    monkeypatch.setattr(alerts, "comparison", lambda *a, **kw: group)
    monkeypatch.setattr(alerts, "_offer_line", lambda *_: "#1" + ("長" * 4100 if overflow_all else ""))
    monkeypatch.setattr(alerts, "_condition_lines", lambda *_: [])
    url = "https://example.invalid/booking"
    base = f"票價提醒\n\n來源 EzTravel · 觀測時間 {obs}\n\n尚未驗證，票價未保證可下單，請以訂購頁為準。\n{url}"
    winner = (
        f"票價提醒\n\nEZ777\n清單代碼 3\n來源 EzTravel · 觀測時間 {obs}\n\n"
        f"尚未驗證，票價未保證可下單，請以訂購頁為準。\n{url}"
    )
    variants, coverage = alerts._telegram_variants(None, event, NOW, base, winner_text=winner, limit=1)
    body, _, guarded = alerts._prepare_alert("telegram", None, winner, variants, coverage)
    assert body.endswith("\n" + url)
    if overflow_all:
        assert not guarded
        assert "同輪最低方案" not in body
        assert (
            body.index("EZ777")
            < body.index("WebUI 查看全部")
            < body.index("觀測時間")
            < body.index("未保證可下單")
        )
    else:
        assert guarded == group["coverage"]
        assert (
            body.index("EZ777")
            < body.index("同輪最低方案")
            < body.index("觀測時間")
            < body.index("未保證可下單")
        )
