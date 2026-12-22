"""One mocked list per source feeds independent projections, never extra attempts."""

from datetime import timedelta

import pytest

from backend.contracts import TaskSpec
from backend.history import calendar_rows
from backend.services import MonitorService
from backend.store import migrate
from backend.worker import Worker
from v3_tests import test_detail
from v3_tests.test_detail import NOW, DAY, response
from v3_tests.test_itinerary import nonstop, via
from v3_tests.test_worker_run import Channels

post = test_detail.post


def task_spec(**kwargs):
    return TaskSpec(name="sample", origin="BKI", destination="TPE",
                    start_date=DAY, end_date=DAY, **kwargs)


@pytest.mark.parametrize("options", [
    dict(connecting_only=True),
    dict(connecting_only=True, direct_only=True, retain_connecting=True),
    dict(retain_connecting=True, mode="calendar"),
    dict(retain_connecting=1),
])
def test_invalid_collection_settings(options):
    with pytest.raises(ValueError):
        task_spec(**options)


def listing(airfare=4082):
    return response([
        *(dict(sectors=via(), prices=[{"price": n}]) for n in range(3834, 3839)),
        dict(sectors=[nonstop()], prices=[{"price": airfare}]),
    ])


def test_one_round_three_histories_single_reliability_sample(tmp_path, monkeypatch, post):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    store = MonitorService(tmp_path)
    key = store.create_task(task_spec(retain_connecting=True, direct_only=True), NOW)["id"]
    post.side_effect = [listing(), listing(4200)]
    for requests in [2, 0]:
        store.enqueue(key, NOW)
        done = worker.run_one(store.claim(NOW))
        assert done["status"] == "succeeded"
        assert done["requests"] == requests
        assert done["completed"] == done["planned"] == 2
        assert post.call_count == 2
    for scope, expected in [(None, 408200), ("direct", 408200), ("all", 383400), ("connecting", 383400)]:
        ct, ez = calendar_rows(store, key, DAY, DAY, scope=scope)
        assert ct["price_minor"] == ct["low_minor"] == expected
        assert ez["low_minor"] == (420000 if expected == 408200 else expected)
        rows = store.list_prices(key, source="Ct", scope=scope, audit=True)
        assert len(rows) == 2
        assert sum(row["comparison_eligible"] for row in rows) == 1
        assert all(row["price_minor"] == expected for row in rows)
    report = store.reliability(key, NOW, NOW + timedelta(hours=1), None, None, None)
    for row in report.sources:
        assert row.observations == 2
        assert row.fresh == row.attempts == row.cached == 1


def test_last_page_cannot_seed_history_or_notify(tmp_path, monkeypatch, post):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setattr(Channels, "enabled", lambda self: ["telegram"])
    worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    store = worker.store
    key = store.create_task(task_spec(
        retain_connecting=True, connecting_only=True, sources=("Ct",),
        target_price_minor=400000, notify_first=True,
    ), NOW)["id"]
    post.return_value = listing()
    post.return_value.json.return_value["data"].update(
        currentPage=2, pageSize=20, offset=20, hasNextPage=False,
    )
    store.enqueue(key, NOW)
    done = worker.run_one(store.claim(NOW))
    assert done["requests"] == post.call_count == 1
    assert not store.list_events(key)
    for scope in ("all", "direct", "connecting"):
        row, = store.list_prices(key, scope=scope, audit=True)
        assert row["price_minor"] and not row["comparison_eligible"]
        day, = calendar_rows(store, key, DAY, DAY, scope=scope)
        assert day["low_minor"] is None


def test_missing_direct_does_not_erase_complete_connecting_history(tmp_path, monkeypatch, post):
    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    store = worker.store
    key = store.create_task(task_spec(retain_connecting=True, direct_only=True, sources=("Ct",)), NOW)["id"]
    post.return_value = response([dict(sectors=via(), prices=[{"price": 3500}])])
    store.enqueue(key, NOW)
    done = worker.run_one(store.claim(NOW))
    assert done["requests"] == 1
    direct, = calendar_rows(store, key, DAY, DAY)
    assert direct["status"] == "scope_gap" and not direct["complete"] and not direct["low_minor"]
    transfer, = calendar_rows(store, key, DAY, DAY, scope="connecting")
    assert transfer["complete"] and transfer["low_minor"] == 350000


def test_monthly_extrema_partition_by_scope(tmp_path):
    from backend.database import utc
    from backend.schema import price_observations, runs

    migrate(tmp_path / "monitor.sqlite3")
    store = MonitorService(tmp_path)
    spec = task_spec(retain_connecting=True, sources=("Ct",))
    key = store.create_task(spec, NOW)["id"]
    with store.write() as conn:
        for i, (scope, amount) in enumerate([("all", 100), ("direct", 200), ("all", 300)]):
            stamp = utc(NOW + timedelta(minutes=i))
            conn.execute(runs.insert().values(
                id=str(i), task_id=key, task_version=i + 1, status="succeeded", trigger="manual",
                snapshot=spec.model_copy(update={"direct_only": scope == "direct"}).model_dump(mode="json"),
                created_at=stamp, started_at=stamp, finished_at=stamp,
            ))
            conn.execute(price_observations.insert().values(
                id=str(i), run_id=str(i), task_id=key, source="Ct", scope=scope,
                observed_at=stamp, departure_date=DAY.isoformat(), mode="detail",
                origin=spec.origin, destination=spec.destination, status="price",
                price_minor=amount, complete=True, verified=False, currency="TWD",
            ))
    rows = store.list_prices(key, DAY, DAY, trend=True, origin=spec.origin,
                             destination=spec.destination, mode="detail")
    assert sorted(row["price_minor"] for row in rows) == [100, 200, 300]


def test_direct_only_conditions_do_not_expand_cheaper_connections(tmp_path, monkeypatch, post):
    from v3_tests.test_fare_matching import expanded, offer
    from v3_tests.test_worker_conditions import result

    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    key = worker.store.create_task(task_spec(
        retain_connecting=True, direct_only=True, enrich_conditions=True, sources=("Ct",)
    ), NOW)["id"]
    direct = offer(4082)
    transfer = offer(3800)
    post.side_effect = [
        response([dict(sectors=via(), prices=[transfer]), dict(sectors=[nonstop()], prices=[direct])]),
        result([expanded(direct, "成人20KG")]), result(None),
    ]
    worker.store.enqueue(key, NOW)
    done = worker.run_one(worker.store.claim(NOW))
    assert done["requests"] == 3
    assert [call.args[0].split("/")[-1] for call in post.call_args_list] == ["list", "prices", "penalties"]
    assert transfer["routeSearchToken"] not in str(post.call_args_list)
    assert post.call_args_list[-1].kwargs["json"]["data"]["remarkid"] == direct["remarkId"]
    row, = worker.store.list_prices(key)
    assert row["offers"][0]["baggage_kg"] == 20
    for scope in ("all", "connecting"):
        row, = worker.store.list_prices(key, scope=scope)
        assert "baggage_kg" not in row["offers"][0]


def test_cannot_seed_retained_series_with_unscoped_legacy_price(tmp_path):
    from backend.maintenance import import_legacy

    migrate(tmp_path / "monitor.sqlite3")
    store = MonitorService(tmp_path)
    key = store.create_task(task_spec(retain_connecting=True), NOW)["id"]
    old = tmp_path / "historical.json"
    old.write_text('{"notified":{"BKI->TPE|2030-01-01":3000}}')
    with pytest.raises(ValueError, match="legacy mapping"):
        import_legacy(store, old, task_id=key, origin="BKI", destination="TPE",
                      source="Ct", now=NOW, confirm_single_source=True)


def test_enrich_only_selected_complete_connection(tmp_path, monkeypatch, post):
    from v3_tests.test_fare_matching import expanded, offer
    from v3_tests.test_worker_conditions import result

    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    key = worker.store.create_task(task_spec(
        retain_connecting=True, connecting_only=True, enrich_conditions=True, sources=("Ct",)
    ), NOW)["id"]
    direct, transfer, unidentified = offer(2000), offer(3800), offer(3900)
    missing_number = via()
    missing_number[1].pop("flightNo")
    post.side_effect = [
        response([dict(sectors=[nonstop()], prices=[direct]), dict(sectors=via(), prices=[transfer]),
                  dict(sectors=missing_number, prices=[unidentified])]),
        result([expanded(transfer, "成人20KG")]), result(None),
    ]
    worker.store.enqueue(key, NOW)
    done = worker.run_one(worker.store.claim(NOW))
    assert done["requests"] == post.call_count == 3
    assert post.call_args_list[1].kwargs["json"]["data"]["ctripToken"] == transfer["routeSearchToken"]
    assert post.call_args_list[2].kwargs["json"]["data"]["remarkid"] == transfer["remarkId"]
    row, = worker.store.list_prices(key)
    assert row["offers"][0]["baggage_kg"] == 20
    assert "baggage_kg" not in row["offers"][1]


@pytest.mark.parametrize("collect", ["0", "1"])
def test_catalog_limit_cannot_displace_selected_notification(tmp_path, monkeypatch, post, collect):
    """The direct winner can be absent from a capped cross-scope catalog."""
    from v3_tests.test_catalog_store import stored

    migrate(tmp_path / "monitor.sqlite3")
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1")
    monkeypatch.setenv("EZTRAVEL_FARE_CATALOG", collect)
    monkeypatch.setattr(Channels, "enabled", lambda self: ["telegram"])
    worker = Worker(tmp_path, channels=Channels(), now=lambda: NOW)
    store = worker.store
    key = store.create_task(task_spec(
        retain_connecting=True, direct_only=True, sources=("Ct",),
        target_price_minor=500000, notify_first=True,
    ), NOW)["id"]
    post.return_value = response([
        dict(sectors=via(), prices=[{"price": price} for price in range(3000, 3500)]),
        dict(sectors=[nonstop()], prices=[{"price": 4082}]),
    ])
    store.enqueue(key, NOW)
    done = worker.run_one(store.claim(NOW))
    assert done["status"] == "succeeded"
    assert done["requests"] == post.call_count == 1
    for scope, expected in [("all", 300000), ("connecting", 300000), ("direct", 408200)]:
        row, = store.list_prices(key, scope=scope, audit=True)
        assert row["comparison_eligible"] and row["price_minor"] == expected
    assert len(store.list_events(key)) == 1
    headers, entries = stored(store)
    if collect == "1":
        assert len(headers) == 1 and headers[0]["truncated"]
        assert len(entries) == 500 and entries[-1]["price_minor"] == 349900
    else:
        assert not headers and not entries
