"""One Telegram dispatch per matched price, irrespective of comparison depth."""

from datetime import UTC, datetime, timedelta

import pytest

from backend.alerts import deliver_due, evaluate_run
from backend.contracts import TaskSpec
from backend.store import Store, migrate


NOW = datetime(2027, 1, 1, tzinfo=UTC)
DAY = NOW.date() + timedelta(days=40)
MINUTE = timedelta(minutes=1)


def collect(tmp_path, *, observe=False, partial=False, legacy=False, offset=0, best=True, sold=False, channels=None):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="private", origin="TPE", destination="NRT", start_date=DAY, end_date=DAY,
        direct_only=True, history_low=True, notify_first=True, best_fare=best,
        target_price_minor=None if best else 45000, observe=observe, alert_ttl_minutes=10,
    )
    task = store.create_task(spec, NOW)
    key = task["id"]
    rid = store.enqueue(key, NOW)["id"]
    assert store.claim(NOW)["id"] == rid
    flight = dict(
        airline="XA", flight_number="XA234", departure=f"{DAY}T06:00:00",
        arrival=f"{DAY}T10:30:00",
    )
    one = dict(
        price_minor=41000, source="Ct", overseas=True, tax_included=True, flight=flight,
        ticketing_minutes=60, checked_baggage=False, refundable=False,
        change_fee_minor=12300, change_currency="TWD",
    )
    two = dict(one, price_minor=55000, checked_baggage=True, baggage_kg=20)
    store.record_price(
        rid, DAY, "Ct", NOW, "price", 41000, flight=flight,
        offers=None if legacy else [one, two],
    )
    if partial:
        store.record_price(rid, DAY, "EzTravel", NOW, "error", complete=False)
    elif sold:
        store.record_price(rid, DAY, "EzTravel", NOW - offset * MINUTE, "sold_out")
    else:
        store.record_price(
            rid, DAY, "EzTravel", NOW - offset * MINUTE, "price", 51000,
            offers=None if legacy else [dict(price_minor=51000, source="EzTravel")],
        )
    store.finish(rid, "partial" if partial else "succeeded", NOW, completed=2)
    events = evaluate_run(store, rid, NOW, channels or (["telegram", "line"] if best else ["telegram"]))
    assert len(events) == (0 if observe else 1)
    return store


def test_telegram_only_same_flight_distinct_conditions_and_booking_link(tmp_path):
    store = collect(tmp_path)
    sent = {}
    deliver_due(store, NOW, lambda ch, text: sent.setdefault(ch, text) == text)
    assert set(sent) == {"telegram", "line"}
    assert "#1" not in sent["line"]
    text = sent["telegram"]
    assert len(text.encode("utf-16-le")) <= 8192
    assert text.count("XA234") == 2 and text.count("查價") == 3
    for part in (
        "#1 TWD 410.00", "#2 TWD 510.00", "#3 TWD 550.00", "直飛", "direct=true",
        "Ct · 海外供應商 · 含稅", "EzTravel · 供應商未知", "託運未知", "退票未知",
        "不可退票", "託運 20 kg", "無免費託運", "改票 TWD 123.00 起",
        "付款後 1 小時出票", "06:00", "10:30", "未保證可下單",
    ):
        assert part in text
    assert not deliver_due(store, NOW, lambda *_: False)


def test_retry_drops_expired_companion_and_marks_incomplete(tmp_path):
    store = collect(tmp_path, best=False, offset=9)
    sent = []
    deliver_due(store, NOW, lambda _, text: sent.append(text) or False)
    deliver_due(Store(store.path), NOW + MINUTE, lambda _, text: sent.append(text) or True)
    first, retry = sent
    assert "EzTravel" in first and "EzTravel" not in retry
    assert "資料不完整" in retry and "#2 TWD 550.00" in retry


def test_partial_and_legacy_fares_do_not_invent_ranks(tmp_path):
    for legacy in (True, False):
        sent = []
        store = collect(tmp_path / str(legacy), partial=True, legacy=legacy, best=False)
        deliver_due(store, NOW, lambda _, text: sent.append(text) or True)
        text, = sent
        assert "direct=true" in text and "#3" not in text
        if legacy:
            assert "#1" not in text
        else:
            assert "資料不完整" in text


def test_observation_still_silent(tmp_path):
    store = collect(tmp_path, observe=True)
    assert not deliver_due(store, NOW, lambda *_: False)


def test_sold_out_companion_must_still_be_fresh(tmp_path):
    store = collect(tmp_path, best=False, offset=9, sold=True)
    sent = []
    deliver_due(store, NOW, lambda _, text: sent.append(text) or False)
    deliver_due(store, NOW + MINUTE, lambda _, text: sent.append(text) or True)
    first, retry = sent
    assert "同輪最低方案" in first and "資料不完整" in retry


def test_unavailable_comparison_preserves_primary_alert(tmp_path, monkeypatch):
    store = collect(tmp_path, best=False, sold=True)

    def unavailable(*args, **kwargs):
        raise OSError("temporary read failure")

    monkeypatch.setattr("backend.alerts.comparison", unavailable)
    sent = []
    result = deliver_due(store, NOW, lambda _, text: sent.append(text) is None)
    assert result[0]["status"] == "sent"
    assert len(sent) == 1 and "#1" not in sent[0] and "direct=true" in sent[0]


@pytest.mark.parametrize("best", [False, True])
def test_expired_comparison_falls_back_before_sending(tmp_path, monkeypatch, best):
    from types import SimpleNamespace
    from backend.channels import Channels
    import backend.channels as channels

    store = collect(tmp_path, best=best, offset=9, sold=True, channels=["telegram"])
    sent = []
    from backend.schema import deliveries
    from sqlalchemy import update
    with store.write() as conn:
        conn.execute(update(deliveries).values(channel_revision="bound"))
    sender = Channels.__new__(Channels)
    monkeypatch.setattr(sender, "_recipient", lambda *_: {"binding": "bound", "values": {}})
    monkeypatch.setattr(channels, "_bound", lambda _: True)

    def provider(_config, text, *, subject, send_gate):
        if send_gate():
            sent.append(text)
            return SimpleNamespace(telegram="sent")
        return SimpleNamespace(telegram="failed")

    monkeypatch.setattr(channels, "send_notification", provider)
    times = iter([NOW + timedelta(seconds=59), NOW + MINUTE, NOW + MINUTE, NOW + MINUTE])
    result = deliver_due(store, NOW, sender, clock=lambda: next(times))
    if best:
        assert not sent and result[0]["failure_reason"] == "expired"
    else:
        assert result[0]["status"] == "sent"
        assert len(sent) == 1 and "同輪最低方案" not in sent[0]
