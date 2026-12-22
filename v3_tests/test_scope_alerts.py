"""Synthetic multi-scope alerts and delivery gates. No provider calls."""

from datetime import timedelta

import pytest

from backend.alerts import deliver_due, evaluate_run
from backend.database import Conflict
from backend.schema import monitor_tasks
from backend.store import Store, migrate
from v3_tests.test_scope_record import DAY, NOW, nonstop, projection, via
from v3_tests.test_scoped_round import task_spec


def setup(tmp_path, **flags):
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    spec = task_spec(sources=("Ct",), direct_only=True, retain_connecting=True, **flags)
    return store, store.create_task(spec, NOW)["id"], spec


def collect(store, key, spec, minute, direct, transfer, channels=("telegram",)):
    now = NOW + timedelta(minutes=minute)
    rid = store.enqueue(key, now)["id"]
    assert store.claim(now)["id"] == rid
    scopes = dict(direct=projection([nonstop()], direct), connecting=projection(via(), transfer))
    offers = sorted((row["offers"][0] for row in scopes.values()), key=lambda o: o["price_minor"])
    scopes["all"] = dict(price_minor=min(direct, transfer), status="price", complete=True, offers=offers)
    store.record_price(rid, DAY, "Ct", now, **scopes.pop(spec.fare_scope), other_scopes=scopes)
    store.finish(rid, "succeeded", now, completed=1, requests=1)
    events = evaluate_run(store, rid, now, channels)
    store.evaluation_complete(rid)
    return events


def switch(store, key, spec, minute, scope):
    changed = spec.model_copy(update=dict(direct_only=scope == "direct", connecting_only=scope == "connecting"))
    store.update_task(key, changed, store.get_task(key)["version"], NOW + timedelta(minutes=minute))
    return changed


def messages(store, minute):
    sent = {}
    deliver_due(store, NOW + timedelta(minutes=minute), lambda channel, text: sent.setdefault(channel, text) is text)
    return sent


def test_only_selected_scope_and_per_scope_dedupe(tmp_path):
    store, key, spec = setup(tmp_path, history_low=True, notify_first=True, target_price_minor=500000)
    first, = collect(store, key, spec, 0, 408200, 300000, ("telegram", "line", "email"))
    inactive, = store.list_prices(key, scope="connecting")
    with pytest.raises(Conflict):
        store.queue_event(inactive["id"], ["target"], ["telegram"], NOW)
    sent = messages(store, 0)
    assert len(sent) == 3
    assert all("直飛明細價" in text and "direct=true" in text and "3,000" not in text for text in sent.values())
    assert "同輪最低方案" in sent["telegram"]
    assert not collect(store, key, spec, 1, 408200, 290000)
    spec = switch(store, key, spec, 2, "connecting")

    second, = collect(store, key, spec, 4, 408200, 280000)
    assert "first" not in second["payload"]["reasons"]
    assert second["payload"]["baseline_minor"] == 290000
    text = messages(store, 4)["telegram"]
    assert "轉機明細價" in text and "direct=false" in text and "KUL" in text
    spec = switch(store, key, spec, 5, "direct")
    direct, = collect(store, key, spec, 6, 280000, 260000)
    assert direct["payload"]["baseline_minor"] == first["payload"]["price_minor"]
    assert direct["dedupe_key"] != second["dedupe_key"]


def test_summary_scope_and_old_delivery_recheck(tmp_path):
    store, key, spec = setup(tmp_path, daily_summary=True, notify_first=True)
    first, = collect(store, key, spec, 0, 408200, 300000)
    assert messages(store, 0)
    active = switch(store, key, spec, 1, "all")
    second, = collect(store, key, active, 2, 408200, 300000)
    assert first["dedupe_key"] != second["dedupe_key"]
    # Simulate a stale intent left by an older writer bypassing the edit lock.
    with store.write() as conn:
        conn.execute(monitor_tasks.update().values(spec=spec.model_dump(mode="json")))
    assert not messages(store, 2)
    assert store.list_deliveries(second["id"])[0]["status"] == "failed"


def test_switch_blocks_failed_channel_recovery(tmp_path):
    store, key, spec = setup(tmp_path, daily_summary=True, notify_first=True)
    revisions = {"telegram": "v1:" + "0" * 64}
    collect(store, key, spec, 0, 408200, 300000, channels=revisions)
    for minute in (0, 1, 6):
        failed, = deliver_due(store, NOW + timedelta(minutes=minute), lambda *_: False)
    assert failed["failure_reason"] == "exhausted"
    switch(store, key, spec, 7, "connecting")
    with pytest.raises(Conflict):
        store.recover_delivery(failed["id"], NOW + timedelta(minutes=8), revisions)


@pytest.mark.parametrize("reverse", [False, True, None])
def test_taipei_city_direct_alert_preserves_airports_and_city_link(tmp_path, reverse):
    from v3_tests.test_itinerary import classify

    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    spec = task_spec(sources=("Ct",), direct_only=True, notify_first=True, target_price_minor=500000)
    itinerary = classify([nonstop()])
    leg = itinerary["legs"][0]
    leg["arrival_airport"] = "TSA"
    if reverse:
        spec = spec.model_copy(update=dict(origin="TPE", destination="BKI"))
        leg.update(departure_airport="TSA", departure_city="TPE", arrival_airport="BKI", arrival_city="BKI")
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    offer = dict(price_minor=408200, source="Ct")
    if reverse is not None:
        offer["itinerary"] = itinerary
    store.record_price(rid, DAY, "Ct", NOW, status="price", complete=True, price_minor=408200, offers=[offer])
    store.finish(rid, "succeeded", NOW, completed=1, requests=1)
    assert evaluate_run(store, rid, NOW, ("telegram", "line", "email"))
    sent = messages(store, 0)
    assert len(sent) == 3
    if reverse is None:
        assert all(text.startswith("城市搜尋 BKI → TPE") and "TSA" not in text for text in sent.values())
        return
    actual = "TSA → BKI" if reverse else "BKI → TSA"
    for text in sent.values():
        assert text.startswith(actual)
        assert f"tickets-oneway-{spec.origin.lower()}-{spec.destination.lower()}/" in text
        assert "direct=true" in text
    assert sent["telegram"].count(actual) == 2


@pytest.mark.parametrize("scope", ["all", "connecting"])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("city,airport", [("TPE", "TSA"), ("BKK", "DMK"), ("LAX", "ONT"), ("SYD", "WSI")])
def test_city_alert_uses_winner_airports_for_other_scopes(tmp_path, scope, reverse, city, airport):
    from backend.alerts import _actual_airports, fare_view
    from backend.alert_rendering import render_alert

    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    spec = task_spec(sources=("Ct",), retain_connecting=True,
                     connecting_only=scope == "connecting", notify_first=True, target_price_minor=500000)
    spec = spec.model_copy(update={"origin": city, "destination": "BKI"} if reverse else {"destination": city})
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    direct = projection([nonstop()], 408200)
    connecting = projection(via(), 300000)
    for row in (direct, connecting):
        legs = row["offers"][0]["itinerary"]["legs"]
        if reverse:
            legs[0].update(departure_city=city, departure_airport=airport)
            legs[-1].update(arrival_city="BKI", arrival_airport="BKI")
        else:
            legs[-1].update(arrival_city=city, arrival_airport=airport)
    combined = dict(connecting, offers=[connecting["offers"][0], direct["offers"][0]])
    projections = {"all": combined, "direct": direct, "connecting": connecting}
    store.record_price(rid, DAY, "Ct", NOW, **projections.pop(scope), other_scopes=projections)
    store.finish(rid, "succeeded", NOW, completed=1, requests=1)
    event, = evaluate_run(store, rid, NOW, ("telegram", "line", "email"))
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET observed_at='2030-01-01T08:00:00+08:00' WHERE run_id=?", (rid,))
    airports = _actual_airports(store, event, spec)
    assert airports == ((airport, "BKI") if reverse else ("BKI", airport))
    view = fare_view(event["payload"], connecting_only=scope == "connecting", airports=airports)
    assert view.route_date.startswith(f"{airport} → BKI" if reverse else f"BKI → {airport}")
    assert f"tickets-oneway-{spec.origin.lower()}-{spec.destination.lower()}/" in view.url and "direct=false" in view.url
    for channel in ("telegram", "line", "email"):
        rich = render_alert(channel, view, view.plain_text())
        assert rich is not None
        if channel == "telegram":
            assert rich.telegram_text.startswith(view.route_date)
            assert next(e for e in rich.telegram_entities if e["type"] == "text_link")["url"] == view.url
        elif channel == "line":
            assert rich.line_flex["contents"]["body"]["contents"][0]["text"] == view.route_date
            assert rich.line_flex["contents"]["footer"]["contents"][0]["action"]["uri"] == view.url
        else:
            assert view.route_date in rich.email_html and view.url.replace("&", "&amp;") in rich.email_html
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE price_observations SET offers=NULL WHERE run_id=? AND selected=1", (rid,))
    assert _actual_airports(store, event, spec) is None
    fallback = fare_view(event["payload"], connecting_only=scope == "connecting")
    assert fallback.route_date.startswith(f"城市搜尋 {spec.origin} → {spec.destination}")
    assert "請確認機場" in fallback.disclaimer
    assert fallback.url == view.url


def test_taipei_calendar_alert_does_not_claim_detail_airport_coverage():
    from backend.alerts import format_alert

    text = format_alert(dict(
        origin="TPE", destination="BKI", departure_date=DAY.isoformat(), source="EzTravel",
        mode="calendar", reasons=["first"], baseline_minor=None, price_minor=419700, verified=False,
        observed_at=NOW.isoformat(),
    ))
    assert text.startswith("TPE → BKI") and "日曆參考價" in text
    assert "城市搜尋" not in text and "松山" not in text


@pytest.mark.parametrize("primary_price,airport", [(40, "BKK"), (120, "DMK")])
def test_unrestricted_city_winner_without_catalog(tmp_path, monkeypatch, primary_price, airport):
    from backend.alerts import _actual_airports, fare_view
    from backend.contracts import TaskSpec
    from v3_tests.test_city_validation import NOW as now, fetch, full_route

    row = fetch(tmp_path, monkeypatch, "BKK", full_route("BKK", "BKK", primary_price),
                full_route("BKK", "DMK", 100), direct_only=False)
    assert not row.get("catalog")
    path = tmp_path / "monitor.sqlite3"
    migrate(path)
    store = Store(path)
    spec = TaskSpec(name="test", origin="SPK", destination="BKK", sources=("Ct",),
                    start_date=now.date(), end_date=now.date(), direct_only=False, notify_first=True, target_price_minor=50000)
    key = store.create_task(spec, now)["id"]
    rid = store.enqueue(key, now)["id"]
    store.claim(now)
    store.record_price(rid, now.date(), "Ct", now, status=row["status"], complete=row["complete"],
                       price_minor=row["price_minor"], offers=row["offers"], flight=row["flight"])
    store.finish(rid, "succeeded", now, completed=1, requests=1)
    event, = evaluate_run(store, rid, now, ("telegram",))
    airports = _actual_airports(store, event, spec)
    assert airports == ("CTS", airport)
    view = fare_view(event["payload"], airports=airports)
    assert view.route_date.startswith(f"CTS → {airport}")
    assert "tickets-oneway-spk-bkk/" in view.url
