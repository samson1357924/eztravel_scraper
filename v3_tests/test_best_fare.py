"""Single-day cross-source minimum and notification replay."""

from datetime import UTC, date, datetime, timedelta

import pytest

from backend.alerts import deliver_due, evaluate_run
from backend.best_fare import samples
from backend.contracts import TaskSpec
from backend.store import Store, migrate

NOW = datetime(2020, 1, 1, tzinfo=UTC)
DAY = date(2020, 2, 1)
SPEC = TaskSpec(
    name="direct",
    origin="SPK",
    destination="TPE",
    direct_only=True,
    start_date=DAY,
    end_date=DAY,
    best_fare=True,
    history_low=True,
    notify_first=True,
    alert_ttl_minutes=30,
)


@pytest.fixture
def series(tmp_path):
    db = tmp_path / "monitor.sqlite3"
    migrate(db)
    store = Store(db)
    key = store.create_task(SPEC, NOW)["id"]

    def run(
        hour,
        *prices,
        status="succeeded",
        offset=0,
        delay=0,
        complete=True,
        channels=("telegram",),
    ):
        now = NOW + timedelta(hours=hour)
        rid = store.enqueue(key, now)["id"]
        assert store.claim(now)["id"] == rid
        for i, price in enumerate(prices):
            store.record_price(
                rid,
                DAY,
                SPEC.sources[i],
                now - timedelta(minutes=offset if not i else 0),
                "price" if price else "sold_out",
                price,
                complete=complete,
            )
        store.finish(rid, status, now, completed=len(prices))
        events = evaluate_run(store, rid, now + timedelta(minutes=delay), channels)
        store.evaluation_complete(rid)
        return events

    return store, key, run


def test_first_and_strict_low_across_sources(series):
    store, key, run = series
    (first,) = run(0, 450000, 420000)
    assert first["rule"] == "first"
    assert first["payload"]["source"] == "EzTravel"
    assert not evaluate_run(Store(store.path), first["run_id"], NOW, ["telegram"])
    assert not run(1, 430000, 430000)
    assert not run(2, 420000, None)
    (low,) = run(3, 410000, 410000)
    assert low["rule"] == "history_low"
    assert low["payload"]["source"] == "Ct"
    assert low["payload"]["baseline_minor"] == 420000
    assert len(store.list_events(key)) == 2
    assert len(list(samples(store, key, SPEC))) == 4
    sent = []
    deliver_due(
        store, NOW + timedelta(hours=3), lambda ch, msg: sent.append((ch, msg)) is None
    )
    ((channel, text),) = sent
    assert channel == "telegram"
    assert "歷史新低" in text and "direct=true" in text


def test_excludes_incomplete_stale_cached_and_partial(series):
    store, key, run = series
    assert not run(0, None, None, status="empty")
    assert not run(1, 100, status="partial")
    assert not run(2, 100, 200, complete=False, status="partial")
    assert not run(4, 200, 100, offset=30)
    (event,) = run(5, None, 500)
    assert event["rule"] == "first"
    assert not run(5, 100, 200)
    assert not run(6, 200, 100, delay=20, offset=10)
    assert [r["price_minor"] for r in samples(store, key, SPEC)] == [500, 100]


def test_delivery_expires_with_oldest_quote(series):
    store, _, run = series
    assert run(0, 400, 300, offset=20)
    sent = []
    (result,) = deliver_due(
        store, NOW + timedelta(minutes=10), lambda *args: sent.append(args)
    )
    assert not sent
    assert result["status"] == "failed"


def test_retention_keeps_companion_quotes_without_alerts(series):
    from backend.maintenance import retain_observations

    store, key, run = series
    assert not run(0, 100, 500, channels=())
    assert not run(1, 300, 200, channels=())
    assert retain_observations(store, NOW + timedelta(days=1)) == 0
    assert [row["price_minor"] for row in samples(store, key, SPEC)] == [100, 200]
    (event,) = run(2, 150, 300)
    assert event["rule"] == "first"


def test_delayed_evaluation_sends_latest_first_once(series):
    store, key, run = series
    assert not run(0, 450000, 470000, channels=())
    (event,) = run(1, 450000, 470000)
    assert event["rule"] == "first"
    assert not run(2, 450000, 470000)
    (event,) = run(3, 440000, 470000)
    assert event["rule"] == "history_low"
    assert event["payload"]["baseline_minor"] == 450000

@pytest.mark.parametrize('second', [450000, 460000, 440000])
def test_pending_runs_emit_current_first(series, second):
    store, key, _ = series
    ids = []
    for hour, price in enumerate((450000, second)):
        now = NOW + timedelta(hours=hour)
        rid = store.enqueue(key, now)['id']
        store.claim(now)
        for source in SPEC.sources:
            store.record_price(rid, DAY, source, now, 'price', price, complete=True)
        store.finish(rid, 'succeeded', now, completed=2)
        ids.append(rid)
    now = NOW + timedelta(hours=1)
    assert not evaluate_run(store, ids[0], now, ['telegram'])
    (event,) = evaluate_run(store, ids[1], now, ['telegram'])
    assert event['rule'] == 'first'
    assert event['payload']['price_minor'] == second
    assert not evaluate_run(Store(store.path), ids[1], now, ['telegram'])


def test_recovery_rejects_expired_companion_without_consuming_retry(series):
    from backend.database import Conflict

    store, _, run = series
    revisions = {'telegram': 'v1:' + 'a' * 64}
    (event,) = run(0, 400, 300, offset=20, channels=revisions)
    for minute in (0, 1, 6):
        (delivery,) = deliver_due(store, NOW + timedelta(minutes=minute), lambda *a: False)
    with pytest.raises(Conflict):
        store.recover_delivery(delivery['id'], NOW + timedelta(minutes=10), revisions)
    (delivery,) = store.list_deliveries(event['id'])
    assert delivery['recovered_at'] is None
    assert delivery['status'] == 'failed'


@pytest.mark.parametrize("damaged", ["{}", "{", bytes([255])])
def test_damaged_history_blocks_alert_until_repaired(series, caplog, damaged):
    store, key, run = series
    (first,) = run(0, 400, 500)
    with store.write() as conn:
        original = conn.exec_driver_sql('SELECT snapshot FROM runs WHERE id = ?', (first['run_id'],)).scalar()
        conn.exec_driver_sql("UPDATE runs SET snapshot = CAST(? AS TEXT) WHERE id = ?", (damaged, first['run_id']))
    with pytest.raises(ValueError):
        run(1, 300, 500)
    assert first['run_id'] in caplog.text
    with store.write() as conn:
        conn.exec_driver_sql('UPDATE runs SET snapshot = ? WHERE id = ?', (original, first['run_id']))
    assert [row['price_minor'] for row in samples(store, key, SPEC)] == [400, 300]


def test_recovery_rechecks_current_observation_window(series):
    from backend.database import Conflict

    store, key, run = series
    revisions = {"telegram": "v1:" + "a" * 64}
    (event,) = run(0, 400, 300, channels=revisions)
    for minute in (0, 1, 6):
        (delivery,) = deliver_due(store, NOW + timedelta(minutes=minute), lambda *a: False)
    now = NOW + timedelta(minutes=7)
    quiet = SPEC.model_copy(update={"observe": True, "observe_until": NOW + timedelta(hours=1)})
    store.update_task(key, quiet, 1, now)
    with pytest.raises(Conflict):
        store.recover_delivery(delivery["id"], now, revisions)
    (failed,) = store.list_deliveries(event["id"])
    assert failed["recovered_at"] is None
    assert failed["failure_reason"] == "exhausted"


def test_damaged_prior_snapshot_defers_delivery_without_charging_attempts(series):
    store, _, run = series
    assert not run(0, 500, 600, channels=())
    (event,) = run(1, 400, 500)
    with store.write() as conn:
        conn.exec_driver_sql("UPDATE runs SET snapshot='{' WHERE id != ?", (event["run_id"],))
    assert not deliver_due(store, NOW + timedelta(hours=1), lambda *_: pytest.fail("sent"))
    (pending,) = store.list_deliveries(event["id"])
    assert pending["attempts"] == 0 and pending["status"] == "pending"


def test_first_event_belongs_to_run_despite_damaged_task_key(series):
    store, _, run = series
    (first,) = run(0, 400, 500)
    other = store.create_task(SPEC.model_copy(update={"name": "other"}), NOW)["id"]
    with store.engine.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE notification_events SET task_id=? WHERE id=?", (other, first["id"])
        )
    assert not run(1, 400, 500)
    (low,) = run(2, 300, 500)
    assert low["rule"] == "history_low"


def test_ranked_offers_stay_out_of_report_samples_and_alert_baselines(series):
    store, key, _ = series
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    for source, price in (("Ct", 500), ("EzTravel", 400)):
        offers = [dict(source=source, price_minor=price + i) for i in range(3)]
        store.record_price(
            rid, DAY, source, NOW, "price", price, offers=offers,
            diagnostic={"cached": False, "http_status": 200},
        )
    store.finish(rid, "succeeded", NOW, completed=2)
    (winner,) = samples(store, key, SPEC)
    assert winner["price_minor"] == 400 and "offers" not in winner and "diagnostic" not in winner
    (event,) = evaluate_run(store, rid, NOW, ["telegram"])
    assert event["payload"]["price_minor"] == 400
    assert all(len(row["offers"]) == 3 for row in store.list_prices(key))
