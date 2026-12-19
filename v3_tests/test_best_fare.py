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
    assert not run(2, 150, 300)
