"""One Telegram dispatch per matched price, irrespective of comparison depth."""

from datetime import UTC, datetime, timedelta

import pytest

from backend.alerts import deliver_due, evaluate_run
from backend.contracts import TaskSpec
from backend.store import Store, migrate


NOW = datetime(2027, 1, 1, tzinfo=UTC)
DAY = NOW.date() + timedelta(days=40)
MINUTE = timedelta(minutes=1)


def collect(tmp_path, *, observe=False, partial=False, legacy=False, offset=0, best=True, sold=False, channels=None, terms=None, notify_baggage=False):
    path = tmp_path / "db"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(
        name="private", notify_baggage=notify_baggage, origin="TPE", destination="NRT", start_date=DAY, end_date=DAY,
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
    other = dict(price_minor=51000, source="EzTravel")
    if terms:
        for offer, condition in zip((one, other, two), terms, strict=True):
            offer.update(condition)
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
            offers=None if legacy else [other],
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
        "來源 Ct", "海外供應商 · 含稅", "來源 EzTravel", "供應商未知", "行李資訊未知", "退票未知",
        "不可退票", "含免費託運行李", "不含免費託運行李", "改票 TWD 123.00 起",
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

    def provider(_config, text, *, subject, send_gate, rich=None):
        rendered.append(rich)
        if send_gate():
            sent.append(text)
            return SimpleNamespace(telegram="sent")
        return SimpleNamespace(telegram="failed")

    rendered = []
    monkeypatch.setattr(channels, "send_notification", provider)
    times = iter([NOW + timedelta(seconds=59), NOW + MINUTE, NOW + MINUTE, NOW + MINUTE])
    result = deliver_due(store, NOW, sender, clock=lambda: next(times))
    if best:
        assert not sent and result[0]["failure_reason"] == "expired"
    else:
        assert result[0]["status"] == "sent"
        assert len(sent) == 1 and "同輪最低方案" not in sent[0]
        before, after = rendered
        assert "同輪最低方案" in before.telegram_text
        assert "同輪最低方案" not in after.telegram_text
        for rich in rendered:
            link, = [e for e in rich.telegram_entities if e["type"] == "text_link"]
            assert sent[0].endswith(link["url"])


def test_enriched_comparison_includes_scoped_conditions(tmp_path):
    terms = [
        dict(condition_status="partial", baggage_evidence="detail", change_tag="TWD123起", baggage=[
            dict(segment=1, passenger="adult", check_in="無", carry_on="1件", combined_kg=7),
            dict(segment=2, passenger="child", sequence=0, personal="1件"),
        ], penalties=[
            dict(kind="service", usage="全程未使用", service_for="change", fee="TWD350"),
            dict(kind="change", usage="全程未使用", passenger="adult", period="起飛前48小時或之前",
                 fee="TWD123/人", allowed=True),
            dict(kind="refund", passenger="adult", period="起飛後",
                 allowed=False, restriction="不可退票及退稅"),
            dict(kind="change", passenger="child", allowed=True),
            dict(kind="change", passenger="infant", fee="USD12/人"),
        ]),
        dict(refundable=False, baggage=[dict(segment=1, passenger="adult", check_in="無")]),
        dict(refundable=True, refund_tag="JPY2500起", change_tag="不可改票",
             change_fee_minor=None, change_currency=None),
    ]
    store = collect(tmp_path, terms=terms, notify_baggage=True)
    sent = {}
    deliver_due(store, NOW, lambda ch, text: sent.setdefault(ch, text) == text)
    assert "改票服務費 TWD350" in sent["line"] and "JPY2500" not in sent["line"]
    text = sent["telegram"]
    first, rest = text.split("#2")
    second, third = rest.split("#3")
    for fact in (
        "改票費 TWD123起", "航段 1 · 成人 · 不含免費託運行李 · 手提 1件 · 個人物品 未知",
        "手提與個人物品合計上限 7 kg", "航段 2 · 兒童 · 序號 0", "個人物品 1件",
        "全程未使用 · 改票服務費 TWD350", "成人 · 起飛前48小時或之前 · 改票 TWD123/人",
        "起飛後 · 不可退票及退稅", "兒童 · 時段未知 · 可改票 · 費用未知",
        "嬰兒 · 時段未知 · 改票許可未知 · USD12/人",
    ):
        assert fact in first
    assert "不可退票 · 改票費未知" in second
    assert "退改明細未知" in second
    assert "可退票 · 退票費 JPY2500起 · 不可改票" in third
    assert "direct=true" in third.splitlines()[-1]


def test_oversize_details_keep_all_summaries_and_booking_link(tmp_path):
    terms = dict(condition_status="matched", baggage_evidence="detail", checked_baggage=True, baggage_kg=None,
        baggage=[dict(segment=i, passenger="adult", sequence=i, check_in="2件每件23KG",
                      carry_on="1件每件10KG", personal="1件", combined_kg=10)
                 for i in range(8)],
        penalties=[dict(kind="change", usage="機票完全未使用", passenger="child",
                        period=f"班機起飛前{1000+i}小時或之前", fee="JPY123456789.99起/人")
                   for i in range(12)],
    )
    store = collect(tmp_path, notify_baggage=True, channels=["telegram"], terms=[terms] * 3)
    sent = []
    deliver_due(store, NOW, lambda _, text: sent.append(text) or True)
    text, = sent
    assert len(text.encode("utf-16-le")) <= 8192
    for part in ("#1 TWD 410.00", "#2 TWD 510.00", "#3 TWD 550.00", "明細過長", "按旅客與航段"):
        assert part in text
    assert "direct=true" in text.splitlines()[-1]


@pytest.mark.parametrize("size", [4000, 4001, 4096])
def test_comparison_fits_transport_before_link_is_truncated(monkeypatch, size):
    from backend import alerts

    event = dict(payload=dict(task_id="trip", departure_date=DAY), run_id="run")
    group = dict(offers=[{}], complete=True, coverage=["Ct"])
    monkeypatch.setattr(alerts, "comparison", lambda *a, **kw: group)
    monkeypatch.setattr(alerts, "_offer_line", lambda *_: "#1")
    monkeypatch.setattr(alerts, "_condition_lines", lambda *_: ["費" * count])
    original = "票價提醒\nhttps://example.invalid/booking"
    count = 1

    def prepare():
        variants, coverage = alerts._telegram_variants(None, event, NOW, original)
        return alerts._prepare_alert("telegram", None, original, variants, coverage)

    sample, _, _ = prepare()
    count += size - len(sample)
    text, rich, coverage = prepare()
    assert rich is None
    assert coverage == ["Ct"]
    assert len(text) <= 4000 and text.endswith(original.splitlines()[-1])
    assert ("明細過長" in text) == (size > 4000)
    if size == 4000:
        assert len(text) == 4000
    else:
        # If even the compact version overflows, preserve the primary alert.
        summary = "#" * (size - len(text) + 2)
        monkeypatch.setattr(alerts, "_offer_line", lambda *_: summary)
        fallback, rich, coverage = prepare()
        assert fallback.startswith("票價提醒\n") and fallback.endswith(original.splitlines()[-1])
        assert "WebUI 查看全部" in fallback and "#" not in fallback
        assert rich is None and not coverage


def test_telegram_limit_counts_utf16_units_too():
    from backend.alert_rendering import fits_telegram

    assert fits_telegram("🛫" * 2048)
    assert not fits_telegram("🛫" * 2048 + "A")


@pytest.mark.parametrize("fallback", [None, "unsupported", "error"])
def test_fare_delivery_wire_formats(tmp_path, monkeypatch, fallback):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from backend.channels import Channels

    channels = Channels(tmp_path)
    channels.update("line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fixture", LINE_USER_ID="abc"))
    channels.update("telegram", True, dict(TELEGRAM_BOT_TOKEN="123456:fixture_token", TELEGRAM_CHAT_ID="123"))
    channels.update("email", True, dict(
        GMAIL_USER="sender@example.org", GMAIL_PASSWORD="fixture", TO_EMAIL="to@example.org",
    ))
    store = collect(tmp_path, channels=channels.enabled_revisions())
    if fallback:
        error = ValueError("cannot render") if fallback == "error" else None
        monkeypatch.setattr("backend.alerts.render_alert", Mock(return_value=None, side_effect=error))
    posts = []

    def post(url, *, json, **kwargs):
        posts.append(json)
        return SimpleNamespace(status_code=200, json=lambda: {"ok": True})

    smtp = Mock()
    smtp.send_message.return_value = {}
    monkeypatch.setattr("notification_util._http_post", post)
    monkeypatch.setattr("notification_util.smtplib.SMTP", lambda *a, **kw: smtp)
    results = deliver_due(store, NOW, channels)
    assert [result["status"] for result in results] == ["sent"] * 3
    assert len(posts) == 2
    line, = next(body["messages"] for body in posts if "messages" in body)
    tg = next(body for body in posts if "chat_id" in body)
    assert tg["disable_web_page_preview"] and "parse_mode" not in tg
    assert "#3" in tg["text"]
    smtp.send_message.assert_called_once()
    email = smtp.send_message.call_args.args[0]
    parts = email.get_payload()
    assert parts[0].get_content_type() == "text/plain"
    plain = parts[0].get_payload(decode=True).decode()
    assert "#1" not in plain and "direct=true" in plain
    if fallback:
        assert line == {"type": "text", "text": plain}
        assert "entities" not in tg and "direct=true" in tg["text"]
        assert len(parts) == 1
    else:
        assert line["type"] == "flex" and line["altText"]
        assert line["contents"]["type"] == "bubble"
        assert any(e["type"] == "text_link" and "direct=true" in e["url"] for e in tg["entities"])
        assert email.get_content_type() == "multipart/alternative"
        assert len(parts) == 2 and parts[1].get_content_type() == "text/html"
        assert "direct=true" in parts[1].get_payload(decode=True).decode()


@pytest.mark.parametrize("fallback", [False, True])
def test_only_link_label_counts_towards_rich_comparison(tmp_path, monkeypatch, fallback):
    from types import SimpleNamespace
    from unittest.mock import Mock
    from backend.channels import Channels

    channels = Channels(tmp_path)
    channels.update("telegram", True, dict(TELEGRAM_BOT_TOKEN="123456:fixture_token", TELEGRAM_CHAT_ID="123"))
    store = collect(tmp_path, channels=channels.enabled_revisions())
    # Three sets of terms cross 4000 characters only with the full booking URL.
    monkeypatch.setattr("backend.alerts._condition_lines", lambda *_: ["費" * 1110])
    if fallback:
        monkeypatch.setattr("backend.alerts.render_alert", Mock(side_effect=ValueError))
    post = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {"ok": True}))
    monkeypatch.setattr("notification_util._http_post", post)
    result, = deliver_due(store, NOW, channels)
    assert result["status"] == "sent"
    post.assert_called_once()
    payload = post.call_args.kwargs["json"]
    text = payload["text"]
    assert len(text) <= 4000 and "#3" in text
    if fallback:
        assert "entities" not in payload and "明細過長" in text
        assert text.endswith("&direct=true&adults=1&cabintype=any")
    else:
        link, = [entity for entity in payload["entities"] if entity["type"] == "text_link"]
        assert len(text) - link["length"] + len(link["url"]) > 4000
        assert "費" * 1110 in text and "明細過長" not in text


@pytest.mark.parametrize("reason", ["expired", "recipient_changed"])
def test_failed_render_still_checks_recipient_and_expiry(tmp_path, monkeypatch, reason):
    from backend.channels import Channels

    channels = Channels(tmp_path)
    channels.update("line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fixture", LINE_USER_ID="abc"))
    store = collect(tmp_path, channels=channels.enabled_revisions())
    now = NOW

    def broken(*_):
        nonlocal now
        if reason == "expired":
            now += 10 * MINUTE
        else:
            channels.update("line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fixture", LINE_USER_ID="xyz"))
        raise ValueError("cannot render")

    monkeypatch.setattr("backend.alerts.render_alert", broken)
    monkeypatch.setattr("notification_util._http_post", lambda *a, **kw: pytest.fail("unexpected send"))
    result, = deliver_due(store, NOW, channels, clock=lambda: now)
    assert result["failure_reason"] == reason and result["attempts"] == 0


def test_provider_error_does_not_resend_as_plain_text(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend.channels import Channels

    channels = Channels(tmp_path)
    channels.update("line", True, dict(LINE_CHANNEL_ACCESS_TOKEN="fixture", LINE_USER_ID="abc"))
    store = collect(tmp_path, channels=channels.enabled_revisions())
    post = Mock(side_effect=ValueError("unknown outcome"))
    monkeypatch.setattr("notification_util._http_post", post)
    result, = deliver_due(store, NOW, channels)
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["messages"][0]["type"] == "flex"
    assert result["status"] == "retry" and result["attempts"] == 1
