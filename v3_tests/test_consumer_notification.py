"""Consumer notification regressions use synthetic offers and local delivery only."""

import pytest

from backend.alert_rendering import render_alert
from backend.alerts import FareView, _offer_line, deliver_due
from backend.contracts import Itinerary
from v3_tests.test_offer_telegram import DAY, NOW, collect


def offer(**updates):
    row = dict(
        price_minor=41000, source="Ct", observed_at=NOW.isoformat(),
        flight=dict(airline="XA", flight_number="XA234",
                    departure=f"{DAY}T06:00:00", arrival=f"{DAY}T10:30:00"),
    )
    row.update(updates)
    return row


def leg(departure_city, departure_airport, arrival_city, arrival_airport,
        number, departure, arrival, **updates):
    return dict(
        departure_city=departure_city, departure_airport=departure_airport,
        arrival_city=arrival_city, arrival_airport=arrival_airport,
        airline="XA", flight_number=number, departure=f"{DAY}T{departure}:00",
        arrival=f"{DAY}T{arrival}:00", stop_count=0, **updates,
    )


def test_offer_displays_actual_airports_and_segment_times():
    legs = [
        leg("TPE", "TSA", "HKG", "HKG", "XA234", "06:00", "08:00"),
        leg("HKG", "HKG", "TYO", "NRT", "XA235", "09:00", "12:00",
            transfer_minutes=60),
    ]
    itinerary = Itinerary.model_validate(dict(kind="connecting", legs=legs))
    text = _offer_line(1, offer(itinerary=itinerary.model_dump()))
    for value in ("TSA", "HKG", "NRT", "XA234", "XA235", "06:00", "08:00", "09:00", "12:00", "轉機"):
        assert value in text
    assert "TPE" not in text


def test_stopover_keeps_flight_times_and_actual_airports():
    first = leg("TPE", "TPE", "TYO", "NRT", "XA234", "06:00", "10:30")
    first["stop_count"] = 1
    itinerary = Itinerary.model_validate(dict(kind="stopover", legs=[first]))
    text = _offer_line(1, offer(itinerary=itinerary.model_dump()))
    for value in ("TPE", "NRT", "XA234", "06:00", "10:30", "經停"):
        assert value in text


def test_same_price_sources_keep_distinct_conditions():
    first = _offer_line(1, offer(checked_baggage=False, refundable=False))
    second = _offer_line(2, offer(source="EzTravel", checked_baggage=True,
                                 baggage_kg=20, refundable=True))
    assert "TWD 410.00" in first and "TWD 410.00" in second
    assert "不含免費託運行李" in first and "不可退票" in first
    assert "含免費託運行李" in second and "可退票" in second
    assert "Ct" in first and "EzTravel" in second


def test_overseas_disclosure_requires_explicit_evidence():
    assert "海外供應商" not in _offer_line(1, offer())
    assert "海外供應商" not in _offer_line(1, offer(overseas=False))
    assert "海外供應商" in _offer_line(1, offer(overseas=True))


def test_multiple_channels_receive_consumer_price(tmp_path):
    store = collect(tmp_path)
    sent = {}
    deliver_due(store, NOW, lambda channel, text: sent.setdefault(channel, text) == text)
    assert set(sent) == {"line", "telegram"}
    for text in sent.values():
        assert text.splitlines()[1].startswith("TWD 410.00")
        assert "XA234" in text
    assert "不含免費託運行李" in sent["telegram"]
    assert "含免費託運行李" in sent["telegram"]


def test_email_price_appears_once_above_multiple_details():
    view = FareView("TSA → HND", "直飛明細價", "TWD 410.00", ("XA234", "不可退票"),
                    "以訂購頁為準", "https://example.invalid/booking")
    html = render_alert("email", view, view.plain_text()).email_html
    assert html.count(view.amount) == html.count(view.source_mode) == 1
    box, details = html.split("</div>", 1)
    assert box.index(view.amount) < box.index(view.source_mode)
    assert all(item in details for item in view.details)


def test_line_flex_amount_precedes_source_mode():
    view = FareView("TSA → HND", "直飛明細價", "TWD 410.00", ("XA234",),
                    "以訂購頁為準", "https://example.invalid/booking")
    flex = render_alert("line", view, view.plain_text()).line_flex
    price_box = flex["contents"]["body"]["contents"][1]
    assert price_box["type"] == "box"
    assert [item["text"] for item in price_box["contents"]] == [view.amount, view.source_mode]


def test_flight_lines_legacy_fallback_missing_number_and_missing_keys():
    from backend.alerts import _flight_lines

    legacy, = _flight_lines({})
    assert legacy == "班號未知 · 航段與機場未知 · 時間未知 → 時間未知"

    missing_num, = _flight_lines({"flight": {"airline": "XA"}})
    assert missing_num.startswith("航空公司 XA · 班號未知 · ")

    prefixed, = _flight_lines({"flight": {"airline": "XA", "flight_number": "123"}})
    assert prefixed.startswith("XA 123 · ")

    malformed = list(_flight_lines({
        "itinerary": {
            "legs": [
                {"flight_number": "XA100"},
                {"flight_number": "XA101", "airline": "XA", "transfer_minutes": 0},
            ]
        }
    }))
    assert "轉機 第 1 段" in malformed[0] and "機場未知 → 機場未知" in malformed[0]
    assert "轉機 第 2 段（轉機 0 分鐘）" in malformed[1]
    assert "None" not in malformed[1] and "機場未知 → 機場未知" in malformed[1]


def test_unknown_flight_number_keeps_only_valid_carrier_codes():
    row = leg("TPE", "TSA", "TYO", "NRT", None, "06:00", "10:30")
    itinerary = Itinerary.model_validate(dict(kind="direct", legs=[row]))
    text = _offer_line(1, offer(flight=None, itinerary=itinerary.model_dump()))
    assert "航空公司 XA · 班號未知 · 直飛 · TSA → NRT" in text
    for invalid in ("<script>", "UNKNOWN", 123, None):
        flight = dict(airline="XA", flight_number=invalid)
        assert "航空公司 XA · 班號未知" in _offer_line(1, offer(flight=flight))
        flight["airline"] = invalid
        assert "班號未知 · 航段與機場未知" in _offer_line(1, offer(flight=flight))
        assert "航空公司" not in _offer_line(1, offer(flight=flight))


@pytest.mark.parametrize("malformed", [dict(itinerary={"legs": [None]}), dict(flight="invalid")])
def test_invalid_optional_flight_does_not_block_alert(tmp_path, monkeypatch, malformed):
    store = collect(tmp_path)
    group = dict(offers=[offer(**malformed)], complete=True, coverage=[])
    monkeypatch.setattr("backend.alerts.comparison", lambda *a, **kw: group)
    sent = {}
    deliver_due(store, NOW, lambda channel, text: sent.setdefault(channel, text) == text)
    assert set(sent) == {"line", "telegram"}
    for text in sent.values():
        assert "TWD 410.00" in text and "#1" not in text and "invalid" not in text


@pytest.mark.parametrize("stamp,price,matches", [
    ("2027-01-01T08:00:00+08:00", 41000, True),
    ("2026-12-31T23:59:00+00:00", 41000, False),
    (NOW.isoformat(), 40999, False),
])
def test_telegram_ranking_must_match_alert_observation(tmp_path, stamp, price, matches):
    import json

    store = collect(tmp_path, best=False, channels=("line", "telegram"))
    task = store.list_tasks()[0]["id"]
    row, = store.list_prices(task, source="Ct")
    row["offers"][0]["price_minor"] = price
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE price_observations SET observed_at=?, price_minor=?, offers=? WHERE source='Ct'",
            (stamp, price, json.dumps(row["offers"]).encode()),
        )
    sent = {}
    deliver_due(store, NOW, lambda channel, text: sent.setdefault(channel, text) == text)
    assert set(sent) == {"line", "telegram"}
    assert ("同輪最低方案" in sent["telegram"]) == matches
    for text in sent.values():
        assert "TWD 410.00" in text
        assert ("XA234" in text) == matches
        assert ("不可退票" in text) == matches


def test_pending_revocation_masks_winner_and_ranking_on_retry(tmp_path):
    from backend.expansion_jobs import record_revocation
    from v3_tests.test_offer_telegram import MINUTE

    terms = dict(condition_status="matched", refund_tag="JPY456起")
    store = collect(tmp_path, channels=("line", "telegram", "email"), terms=[terms, {}, {}])
    initial = {}

    def retry(channel, text):
        initial[channel] = text
        return False

    deliver_due(store, NOW, retry)
    task = store.list_tasks()[0]["id"]
    row, = store.list_prices(task, source="Ct")
    enriched = row["offers"][0]
    original = {k: v for k, v in enriched.items() if k not in terms}
    record_revocation(tmp_path, task, row["run_id"], DAY.isoformat(), 1, [(original, enriched)])
    sent = {}
    deliver_due(store, NOW + MINUTE, lambda channel, text: sent.setdefault(channel, text) == text)
    assert set(initial) == set(sent) == {"line", "telegram", "email"}
    assert "同輪最低方案" in sent["telegram"]
    for channel, text in sent.items():
        assert "JPY456起" in initial[channel] and "JPY456起" not in text
        assert "XA234" in text and "不可退票" in text


def test_telegram_variants_degrade_cleanly_on_malformed_record(monkeypatch):
    from backend import alerts

    event = dict(payload=dict(task_id="trip", departure_date=DAY, source="Ct",
                              price_minor=41000, observed_at=NOW.isoformat()), run_id="run")
    group = dict(offers=[{"source": "Ct"}], complete=True, coverage=["Ct"])
    monkeypatch.setattr(alerts, "comparison", lambda *a, **kw: group)
    original = "票價提醒\n\n來源 Ct · 觀測時間 2027-01-01\n\n未保證可下單\nhttps://example.invalid/booking"
    assert alerts._telegram_variants(None, event, NOW, original, winner_text=original) == ((), [])


def test_telegram_ordering_for_in_top_3_and_displaced_winner(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import backend.channels as channels
    from backend.alerts import evaluate_run
    from backend.contracts import TaskSpec
    from backend.store import Store, migrate
    import notification_util
    from v3_tests.test_offer_telegram import MINUTE

    for displaced in (False, True):
        for rich in (False, True):
            case_dir = tmp_path / f"d{int(displaced)}-r{int(rich)}"
            case_dir.mkdir(mode=0o700)
            path = case_dir / "db"
            migrate(path)
            store = Store(path)
            spec = TaskSpec(
                name="trip", origin="TPE", destination="NRT", start_date=DAY, end_date=DAY,
                direct_only=True, notify_first=True,
                target_price_minor=52000 if displaced else 42000,
                alert_ttl_minutes=10, best_fare=False,
            )
            key = store.create_task(spec, NOW)["id"]
            rid = store.enqueue(key, NOW)["id"]
            store.claim(NOW)
            if displaced:
                store.record_price(rid, DAY, "Ct", NOW - MINUTE, "price", 41000, offers=[
                    dict(source="Ct", price_minor=n, baggage_code=1) for n in (41000, 42000, 43000)
                ])
                store.record_price(rid, DAY, "EzTravel", NOW, "price", 51000, offers=[
                    dict(source="EzTravel", price_minor=51000, baggage_code=3)
                ])
            else:
                store.record_price(rid, DAY, "Ct", NOW, "price", 41000, offers=[
                    dict(source="Ct", price_minor=41000, baggage_code=1)
                ])
                store.record_price(rid, DAY, "EzTravel", NOW - MINUTE, "price", 45000, offers=[
                    dict(source="EzTravel", price_minor=45000, baggage_code=3)
                ])
            store.finish(rid, "succeeded", NOW, completed=2)
            target_source = "EzTravel" if displaced else "Ct"

            if not rich:
                events = evaluate_run(store, rid, NOW, ["telegram"])
                assert len(events) == (2 if displaced else 1)
                plain_sent = []
                deliver_due(store, NOW, lambda _, text: plain_sent.append(text) or True)
                body = next(item for item in plain_sent if target_source in item and "同輪最低方案" in item)
            else:
                rich_channels = channels.Channels(case_dir)
                rich_channels.update(
                    "telegram", True,
                    dict(TELEGRAM_BOT_TOKEN="123456:fixture_token", TELEGRAM_CHAT_ID="123"),
                )
                events = evaluate_run(store, rid, NOW, rich_channels.enabled_revisions())
                assert len(events) == (2 if displaced else 1)
                post = Mock(return_value=SimpleNamespace(status_code=200, json=lambda: {"ok": True}))
                orig_post = notification_util._http_post
                notification_util._http_post = post
                try:
                    results = deliver_due(store, NOW, rich_channels)
                finally:
                    notification_util._http_post = orig_post
                assert all(r["status"] == "sent" for r in results)
                payload = next(
                    call.kwargs["json"]
                    for call in post.call_args_list
                    if target_source in call.kwargs["json"]["text"]
                )
                body = payload["text"]
                assert payload["entities"][-1]["type"] == "text_link"

            assert body.index("同輪最低方案") < body.index("觀測時間") < body.index("未保證可下單")
            if displaced:
                assert body.count("清單代碼 3") == 1
                assert body.index("清單代碼 3") < body.index("同輪最低方案")
