import json
from datetime import date, datetime, timedelta, timezone
import pytest
from backend.calendar import Criteria, OfflineCalendar, plan


def test_offline_windows_and_cache(tmp_path):
    criteria = Criteria(origin="TPE", destination="NRT", cabin="Any")
    now = datetime(2025, 1, 1, tzinfo=timezone.utc)
    data = dict(
        criteria=criteria.model_dump(),
        first_month="2024-12-01",
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=[
            dict(date="2024-12-31", status="price", price_minor=120000),
            dict(date="2025-01-01", status="sold_out"),
        ],
    )
    (tmp_path / "export.json").write_text(json.dumps(data))
    provider = OfflineCalendar(tmp_path, timedelta(days=1))
    provider.import_file("export.json")
    result = provider.query(criteria, date(2024, 12, 31), date(2025, 1, 2), now)
    assert [(d.status, d.price_minor) for d in result] == [
        ("price", 120000),
        ("sold_out", None),
        ("missing", None),
    ]
    assert (
        provider.query(
            criteria, date(2024, 12, 31), date(2024, 12, 31), now + timedelta(days=2)
        )[0].status
        == "stale"
    )
    assert plan(date(2024, 12, 31), date(2025, 3, 1)) == [
        date(2024, 12, 1),
        date(2025, 2, 1),
    ]
    with pytest.raises(ValueError):
        provider.import_file("../export.json")


def test_full_leap_window_reuse_and_network_guard(tmp_path, monkeypatch):
    import socket

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected network request")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    now = datetime(2024, 3, 1, tzinfo=timezone.utc)
    criteria = Criteria(origin="TPE", destination="NRT")
    start = date(2024, 1, 1)
    days = [
        dict(
            date=(start + timedelta(days=i)).isoformat(),
            status="price",
            price_minor=10000 + i,
        )
        for i in range(60)
    ]
    payload = dict(
        criteria=criteria.model_dump(),
        first_month="2024-01-01",
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=days,
    )
    (tmp_path / "window.json").write_text(json.dumps(payload))
    provider = OfflineCalendar(tmp_path, timedelta(days=3))
    provider.import_file("window.json", now)
    # Removing the file demonstrates repeat queries are served by the imported cache.
    (tmp_path / "window.json").unlink()
    full = provider.query(criteria, start, date(2024, 2, 29), now)
    assert len(full) == 60 and full[-1].price_minor == 10059
    assert (
        provider.query(criteria, date(2024, 2, 15), date(2024, 2, 29), now) == full[45:]
    )
    assert (
        provider.query(Criteria(origin="TPE", destination="KIX"), start, start, now)[
            0
        ].status
        == "missing"
    )
    assert (
        provider.query(criteria, start, start, now + timedelta(days=4))[0].status
        == "stale"
    )
    assert plan(start, date(2024, 5, 1)) == [
        date(2024, 1, 1),
        date(2024, 3, 1),
        date(2024, 5, 1),
    ]


def test_multiple_windows_and_states(tmp_path):
    now = datetime(2024, 4, 1, tzinfo=timezone.utc)
    criteria = Criteria(origin="TPE", destination="NRT")
    provider = OfflineCalendar(tmp_path, timedelta(days=1))
    for month, days in [
        ("2024-01-01", [dict(date="2024-02-29", status="blank")]),
        (
            "2024-03-01",
            [
                dict(date="2024-03-01", status="not_loaded"),
                dict(date="2024-03-02", status="error"),
            ],
        ),
    ]:
        data = dict(
            criteria=criteria.model_dump(),
            first_month=month,
            observed_at=now.isoformat(),
            currency="TWD",
            verified=True,
            days=days,
        )
        (tmp_path / "window.json").write_text(json.dumps(data))
        provider.import_file("window.json", now)
    values = provider.query(criteria, date(2024, 2, 29), date(2024, 3, 3), now)
    assert [x.status for x in values] == ["blank", "not_loaded", "error", "missing"]
    assert all(x.price_minor is None for x in values)


@pytest.mark.parametrize(
    "changes",
    [
        {"verified": "false"},
        {"first_month": "2024-1-01"},
        {"days": [{"date": "2024-01-1", "status": "price", "price_minor": 1}]},
        {"days": [{"date": "2024-01-01", "status": "price", "price_minor": "100"}]},
        {"days": [{"date": "2024-01-01", "status": "price", "price_minor": 0}]},
        {"days": [{"date": "2024-01-01", "status": "sold_out", "price_minor": 100}]},
        {"criteria": {"origin": "TPE", "destination": "NRT", "adults": True}},
    ],
)
def test_reject_bad_exports(tmp_path, changes):
    from pydantic import ValidationError

    now = datetime(2024, 1, 2, tzinfo=timezone.utc)
    payload = dict(
        criteria={"origin": "TPE", "destination": "NRT"},
        first_month="2024-01-01",
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=[],
    )
    payload.update(changes)
    (tmp_path / "bad.json").write_text(json.dumps(payload))
    with pytest.raises(ValidationError):
        OfflineCalendar(tmp_path, timedelta(days=1)).import_file("bad.json", now)


def test_private_directory_and_special_files(tmp_path):
    import os

    provider = OfflineCalendar(tmp_path, timedelta(days=1))
    (tmp_path / "large.json").write_bytes(b"x" * 2_000_001)
    with pytest.raises(ValueError):
        provider.import_file("large.json")
    os.mkfifo(tmp_path / "fifo.json")
    with pytest.raises(ValueError):
        provider.import_file("fifo.json")
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError):
        provider.import_file("large.json")
    tmp_path.chmod(0o700)


@pytest.mark.parametrize("change", ["clock", "public", "symlink", "eviction"])
def test_warm_export_cache(tmp_path, change):
    from backend.calendar import ExportCache

    directory = tmp_path / "calendar"
    directory.mkdir(mode=0o700)
    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    payload = json.dumps(
        dict(
            criteria={"origin": "TPE", "destination": "NRT"},
            first_month="2027-01-01",
            observed_at=now.isoformat(),
            currency="TWD",
            verified=True,
            days=[],
        )
    )
    (directory / "first.json").write_text(payload)
    cache = ExportCache()
    age = timedelta(days=1)
    first = OfflineCalendar(directory, age, exports=cache).import_file(
        "first.json", now
    )
    calendar = OfflineCalendar(directory, age, exports=cache)
    assert calendar.import_file("first.json", now) is first

    if change == "clock":
        with pytest.raises(ValueError, match="future"):
            calendar.import_file("first.json", now - timedelta(seconds=1))
    elif change == "public":
        directory.chmod(0o755)
        with pytest.raises(ValueError, match="private directory"):
            calendar.import_file("first.json", now)
    elif change == "symlink":
        target = directory.rename(tmp_path / "original")
        directory.symlink_to(target)
        with pytest.raises(ValueError):
            calendar.import_file("first.json", now)
    else:
        for i in range(128):
            path = directory / f"{i}.json"
            path.write_text(payload)
            calendar.import_file(path.name, now)
        assert calendar.import_file("first.json", now) is not first


def test_worker_scan_larger_than_cache(tmp_path, monkeypatch):
    from backend.calendar import Export
    from backend.contracts import TaskSpec
    from backend.store import migrate
    from backend.worker import Worker

    now = datetime(2027, 1, 1, tzinfo=timezone.utc)
    migrate(tmp_path / "monitor.sqlite3")
    directory = tmp_path / "calendar"
    directory.mkdir(mode=0o700)
    payload = json.dumps(
        dict(
            criteria={"origin": "TPE", "destination": "NRT"},
            first_month="2027-01-01",
            observed_at=now.isoformat(),
            currency="TWD",
            verified=True,
            days=[],
        )
    )
    for i in range(129):
        (directory / f"{i:03}.json").write_text(payload)

    validate = Export.from_bytes
    parses = 0

    def count(data):
        nonlocal parses
        parses += 1
        return validate(data)

    monkeypatch.setattr(Export, "from_bytes", count)
    worker = Worker(tmp_path, now=lambda: now, channels=object())
    for i, expected in enumerate((129, 130)):
        spec = TaskSpec(
            name=f"scan-{i}",
            origin="TPE",
            destination="NRT",
            mode="calendar",
            rolling_days=1,
        )
        task = worker.store.create_task(spec, now)
        worker.store.enqueue(task["id"], now)
        result = worker.run_one(worker.store.claim(now))
        assert result["completed"] == 1
        assert parses == expected
        assert len(worker._exports._entries) == 128


def test_calendar_range_limits_and_year_9999():
    from backend.calendar import advance_month

    assert plan(date(9999, 1, 1), date(9999, 10, 31)) == [
        date(9999, 1, 1),
        date(9999, 3, 1),
        date(9999, 5, 1),
        date(9999, 7, 1),
        date(9999, 9, 1),
    ]
    with pytest.raises(ValueError, match="supported dates"):
        plan(date(9999, 11, 1), date(9999, 12, 31))
    with pytest.raises(ValueError, match="supported dates"):
        advance_month(date(9999, 12, 1), 2)
    with pytest.raises(ValueError, match="366 days"):
        plan(date(2024, 1, 1), date(2025, 1, 1))


def test_query_rejects_year_overflow_and_oversized_range(tmp_path):
    criteria = Criteria(origin="TPE", destination="NRT")
    calendar = OfflineCalendar(tmp_path, timedelta(days=1))
    now = datetime(9999, 12, 31, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="366 days"):
        calendar.query(criteria, date(9998, 12, 30), date(9999, 12, 31), now)
    assert [
        x.date
        for x in calendar.query(criteria, date(9999, 12, 30), date(9999, 12, 31), now)
    ] == [date(9999, 12, 30), date(9999, 12, 31)]


def test_same_time_conflicting_export_rejected(tmp_path):
    criteria = Criteria(origin="TPE", destination="NRT")
    now = datetime(2024, 1, 2, tzinfo=timezone.utc)
    payload = dict(
        criteria=criteria.model_dump(),
        first_month="2024-01-01",
        observed_at=now.isoformat(),
        currency="TWD",
        verified=False,
        days=[],
    )
    (tmp_path / "first.json").write_text(json.dumps(payload))
    provider = OfflineCalendar(tmp_path, timedelta(days=1))
    provider.import_file("first.json", now)
    payload["verified"] = True
    (tmp_path / "second.json").write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="conflicting"):
        provider.import_file("second.json", now)


def test_overlapping_equal_time_windows_choose_later_month_in_any_import_order(
    tmp_path,
):
    now = datetime(2024, 3, 1, tzinfo=timezone.utc)
    criteria = Criteria(origin="TPE", destination="NRT")
    exports = [
        ("jan.json", "2024-01-01", 111),
        ("feb.json", "2024-02-01", 222),
    ]
    for name, month, price in exports:
        (tmp_path / name).write_text(
            json.dumps(
                dict(
                    criteria=criteria.model_dump(),
                    first_month=month,
                    observed_at=now.isoformat(),
                    currency="TWD",
                    verified=False,
                    days=[dict(date="2024-02-15", status="price", price_minor=price)],
                )
            )
        )
    for order in (("jan.json", "feb.json"), ("feb.json", "jan.json")):
        calendar = OfflineCalendar(tmp_path, timedelta(days=1))
        for filename in order:
            calendar.import_file(filename, now)
        assert (
            calendar.query(criteria, date(2024, 2, 15), date(2024, 2, 15), now)[
                0
            ].price_minor
            == 222
        )


def test_older_same_month_export_does_not_replace_newer(tmp_path):
    criteria = Criteria(origin="TPE", destination="NRT")
    newer = datetime(2024, 3, 2, tzinfo=timezone.utc)
    older = newer - timedelta(days=1)
    for filename, observed, price in (
        ("new.json", newer, 222),
        ("old.json", older, 111),
    ):
        (tmp_path / filename).write_text(
            json.dumps(
                dict(
                    criteria=criteria.model_dump(),
                    first_month="2024-02-01",
                    observed_at=observed.isoformat(),
                    currency="TWD",
                    verified=False,
                    days=[dict(date="2024-02-15", status="price", price_minor=price)],
                )
            )
        )
    calendar = OfflineCalendar(tmp_path, timedelta(days=3))
    active = calendar.import_file("new.json", newer)
    assert calendar.import_file("old.json", newer) is active
    assert (
        calendar.query(criteria, date(2024, 2, 15), date(2024, 2, 15), newer)[
            0
        ].price_minor
        == 222
    )


def test_scan_bounds_and_filters_windows(tmp_path, monkeypatch):
    now = datetime(2028, 1, 1, tzinfo=timezone.utc)
    calendar = OfflineCalendar(tmp_path, timedelta(days=1))
    criteria = Criteria(origin="TPE", destination="NRT")
    for name, destination, month in [
        ("first", "NRT", "2027-12-01"),
        ("other", "KIX", "2028-01-01"),
        ("later", "NRT", "2028-02-01"),
    ]:
        (tmp_path / f"{name}.json").write_text(
            json.dumps(
                dict(
                    criteria=dict(origin="TPE", destination=destination),
                    first_month=month,
                    observed_at=now.isoformat(),
                    currency="TWD",
                    verified=True,
                    days=[],
                )
            )
        )
    checks = []
    args = criteria, now.date(), now.date(), now, checks.append
    assert calendar.scan(*args) == 0
    assert list(calendar._cache) == [(criteria, date(2027, 12, 1))]
    monkeypatch.setattr(calendar, "scan_limit", 3)
    (tmp_path / "temporary").touch()
    checks.clear()
    with pytest.raises(ValueError, match="scan limit"):
        calendar.scan(*args)
    assert checks == [0, 1, 2, 3, 4]
    assert not calendar.has_windows


@pytest.mark.parametrize("newest_first", [True, False])
@pytest.mark.parametrize("latest_conflict", [True, False])
def test_scan_conflicts_only_at_latest_observation(
    tmp_path, newest_first, latest_conflict
):
    now = datetime(2028, 1, 1, tzinfo=timezone.utc)
    calendar = OfflineCalendar(tmp_path, timedelta(days=1))
    criteria = Criteria(origin="TPE", destination="NRT")
    older = now - timedelta(hours=1)
    versions = [(older, 100), (older, 200), (now, 300)]
    if latest_conflict:
        versions.extend([(now, 400), (now, 300)])
    if newest_first:
        versions.reverse()
    for index, (observed, price) in enumerate(versions):
        (tmp_path / f"{index}.json").write_text(
            json.dumps(
                dict(
                    criteria=criteria.model_dump(),
                    first_month="2028-01-01",
                    observed_at=observed.isoformat(),
                    currency="TWD",
                    verified=True,
                    days=[dict(date="2028-01-01", status="price", price_minor=price)],
                )
            )
        )
    args = criteria, now.date(), now.date(), now
    if latest_conflict:
        with pytest.raises(ValueError, match="conflicting"):
            calendar.scan(*args, lambda _: None)
        assert not calendar.has_windows
    else:
        assert calendar.scan(*args, lambda _: None) == 0
        assert calendar.query(*args)[0].price_minor == 300


def test_interrupted_scan_never_exposes_a_partial_window(tmp_path):
    now = datetime(2028, 1, 1, tzinfo=timezone.utc)
    criteria = Criteria(origin="TPE", destination="NRT")
    calendar = OfflineCalendar(tmp_path, timedelta(days=1))
    for name in ("a.json", "b.json"):
        (tmp_path / name).write_text(
            json.dumps(
                dict(
                    criteria=criteria.model_dump(),
                    first_month="2028-01-01",
                    observed_at=now.isoformat(),
                    currency="TWD",
                    verified=True,
                    days=[],
                )
            )
        )

    def interrupt(index):
        if calendar._exports._entries:
            raise InterruptedError()

    with pytest.raises(InterruptedError):
        calendar.scan(criteria, now.date(), now.date(), now, interrupt)
    assert not calendar.has_windows


@pytest.mark.parametrize("content", [
    '{"criteria":{"origin":"TPE","origin":"KIX","destination":"NRT"}}',
    '{"days":[{"price_minor":1,"price_minor":2}]}',
])
def test_export_rejects_duplicate_json_keys(content):
    from backend.calendar import Export

    with pytest.raises(ValueError):
        Export.from_bytes(content.encode())


@pytest.mark.parametrize("timestamp", [1704067200, "1704067200", "2024-01-01T00:00:00", "0001-01-01T00:00:00+14:00"])
def test_export_rejects_invalid_observation_timestamps(timestamp):
    from backend.calendar import Export

    with pytest.raises(ValueError):
        Export.model_validate(dict(criteria=dict(origin="TPE", destination="NRT"),
            first_month="2024-01-01", observed_at=timestamp, currency="TWD", verified=False, days=[]))


def test_calendar_provider_rejects_other_task_or_source(tmp_path):
    from backend.contracts import TaskSpec
    from backend.providers import CalendarProvider

    now = datetime(2024, 1, 1, tzinfo=timezone.utc)
    spec = TaskSpec(name="one", mode="calendar", origin="TPE", destination="NRT", rolling_days=1)
    other = spec.model_copy(update={"destination": "KIX"})
    provider = CalendarProvider(OfflineCalendar(tmp_path, timedelta(days=1)), spec,
                                now.date(), now.date(), now, lambda _: None)
    with pytest.raises(ValueError, match="outside calendar task"):
        provider.fetch(other, now.date(), "EzTravel", now)
    with pytest.raises(ValueError, match="outside calendar task"):
        provider.fetch(spec, now.date(), "Ct", now)


@pytest.mark.parametrize("count", [128, 129, 200])
@pytest.mark.parametrize("insert", ["000-first.json", "064-middle.json"])
def test_scan_prefix_changes_keep_hits(tmp_path, count, insert):
    now = datetime(2028, 1, 1, tzinfo=timezone.utc)
    criteria = Criteria(origin="TPE", destination="NRT")
    args = criteria, now.date(), now.date(), now
    calendar = OfflineCalendar(tmp_path, timedelta(days=1))
    payload = json.dumps(dict(criteria=criteria.model_dump(), first_month="2028-01-01",
                              observed_at=now.isoformat(), currency="TWD", verified=False, days=[]))
    for index in range(count):
        (tmp_path / f"{index:03}.json").write_text(payload)

    def check(reads, hits):
        calendar.scan(*args, lambda _: None)
        assert (calendar.counts.files_read, calendar.counts.cache_hits) == (reads, hits)
        assert len(calendar._exports._entries) == 128

    check(count, 0)
    check(count - 128, 128)
    extra = tmp_path / insert
    extra.write_text(payload)
    check(count - 126, 127)
    extra.unlink()
    check(count - 127, 127)
    tmp = tmp_path / "replacement"
    tmp.write_text(payload)
    tmp.replace(tmp_path / "001.json")
    check(count - 127, 127)

    def interrupt(index):
        if calendar.counts.cache_hits > 5:
            raise TimeoutError()

    with pytest.raises(TimeoutError):
        calendar.scan(*args, interrupt)
    assert not calendar.has_windows
    check(count - 128, 128)


def test_scan_ignores_reordered_days_and_conflicts_outside_selection(tmp_path):
    now = datetime(2028, 1, 1, tzinfo=timezone.utc)
    criteria = Criteria(origin="TPE", destination="NRT")
    args = criteria, now.date(), now.date(), now
    calendar = OfflineCalendar(tmp_path, timedelta(days=1))
    days = [dict(date="2028-01-01", status="price", price_minor=123),
            dict(date="2028-01-02", status="blank")]
    payload = dict(criteria=criteria.model_dump(), first_month="2028-01-01",
                   observed_at=now.isoformat(), currency="TWD", verified=False, days=days)
    (tmp_path / "good.json").write_text(json.dumps(payload))
    (tmp_path / "reordered.json").write_text(json.dumps(dict(payload, days=days[::-1])))
    for i in (0, 1):
        other = dict(payload, criteria=dict(origin="TPE", destination="KIX"), verified=bool(i))
        (tmp_path / f"other{i}.json").write_text(json.dumps(other))
        old = dict(payload, first_month="2027-12-01", verified=bool(i),
                   observed_at=(now - timedelta(hours=1)).isoformat())
        (tmp_path / f"old{i}.json").write_text(json.dumps(old))
    assert calendar.scan(*args, lambda _: None) == 0
    assert calendar.query(*args)[0].price_minor == 123
    (tmp_path / "good.json").unlink()
    (tmp_path / "reordered.json").unlink()
    with pytest.raises(ValueError, match="conflicting"):
        calendar.scan(*args, lambda _: None)
    later = criteria, now.date(), now.date(), now + timedelta(days=2)
    assert calendar.scan(*later, lambda _: None) == 0
    assert calendar.query(*later)[0].status == "stale"
    assert calendar.query(*args)[0].price_minor is None


@pytest.mark.parametrize("month", ["9999-11-01", "9999-12-01"])
def test_invalid_window_rejected_at_import(tmp_path, month):
    with pytest.raises(ValueError, match="must differ"):
        Criteria(origin="TPE", destination="TPE")
    now = datetime(2028, 1, 1, tzinfo=timezone.utc)
    payload = dict(criteria=dict(origin="TPE", destination="NRT"), first_month=month,
                   observed_at=now.isoformat(), currency="TWD", verified=False, days=[])
    (tmp_path / "bad.json").write_text(json.dumps(payload))
    calendar = OfflineCalendar(tmp_path, timedelta(days=1))
    with pytest.raises(ValueError, match="supported dates"):
        calendar.import_file("bad.json", now)
    assert not calendar.has_windows
