"""End of observation and daily reports with a local Telegram stand-in."""

from datetime import UTC, date, datetime, timedelta

import pytest

from backend.contracts import TaskSpec
from backend.reports import send_reports
from backend.store import Store, migrate

NOW = datetime(2027, 1, 1, 12, tzinfo=UTC)  # 20:00 in Taipei
DAY = date(2027, 2, 1)
HOUR = timedelta(hours=1)


class Telegram:
    revision = "binding"
    success = True

    def __init__(self):
        self.messages = []

    def enabled_revisions(self):
        return {"telegram": self.revision}

    def send_bound(self, channel, message, *, revision, fresh):
        assert channel == "telegram" and revision == self.revision
        assert fresh()
        self.messages.append(message)
        return self.success


@pytest.fixture
def store(tmp_path):
    db = tmp_path / "monitor.sqlite3"
    migrate(db)
    return Store(db)


def create(store, outbound=None, **extra):
    day = DAY + timedelta(days=5 if outbound else 0)
    spec = TaskSpec(
        name="trip",
        origin="TPE" if outbound else "KIX",
        destination="KIX" if outbound else "TPE",
        start_date=day,
        end_date=day,
        sources=("EzTravel",),
        notify_first=True,
        history_low=True,
        best_fare=True,
        direct_only=True,
        pair_with=outbound,
        **extra,
    )
    return store.create_task(spec, NOW - 8 * HOUR)["id"]


def record(store, task_id, when, amount, status="succeeded"):
    run_id = store.enqueue(task_id, when)["id"]
    assert store.claim(when)["id"] == run_id
    spec = TaskSpec.model_validate(store.get_task(task_id)["spec"])
    store.record_price(
        run_id,
        spec.start_date,
        "EzTravel",
        when,
        "price",
        amount,
        complete=status != "partial",
    )
    store.finish(run_id, status, when, completed=1)
    store.evaluation_complete(run_id)


def test_daily_after_local_hour_once_across_restart(store):
    out = create(store)
    back = create(store, out)
    record(store, out, NOW - HOUR, 140010)
    record(store, back, NOW - HOUR, 201099)
    channel = Telegram()
    assert not send_reports(store, channel, NOW - HOUR)
    assert send_reports(store, channel, NOW) == 1
    assert not send_reports(Store(store.path), channel, NOW + HOUR)
    (text,) = channel.messages
    assert "TWD 3,411.09" in text and "2027-02-06" in text
    assert text.count("2027-01-01T19:00+08:00") == 2
    assert send_reports(store, channel, NOW + 24 * HOUR) == 1
    assert "已過期" in channel.messages[-1] and "TWD" not in channel.messages[-1]


def test_latest_partial_does_not_fall_back(store):
    out = create(store)
    back = create(store, out)
    record(store, out, NOW - HOUR, 140010)
    record(store, back, NOW - HOUR, 201099)
    record(store, back, NOW, 201070, "partial")
    channel = Telegram()
    assert send_reports(store, channel, NOW) == 1
    assert "無法合計" in channel.messages[0]
    assert "2,010.99" not in channel.messages[0]


def test_window_blocks_daily_and_ends_with_distribution(store):
    out = create(store, observe=True, observe_until=NOW + HOUR)
    create(store, out)
    for offset, price in enumerate((100, 400, 200, 300)):
        record(store, out, NOW - (4 - offset) * HOUR, price)
    channel = Telegram()
    assert not send_reports(store, channel, NOW)
    record(store, out, NOW + HOUR, 900)
    assert send_reports(store, channel, NOW + HOUR) == 2
    summary = next(text for text in channel.messages if "觀察期" in text)
    assert "4 筆" in summary and "中位數 TWD 2.50" in summary
    assert "第 75 百分位 TWD 3.00" in summary and "9.00" not in summary
    assert not send_reports(Store(store.path), channel, NOW + 2 * HOUR)


@pytest.mark.parametrize("rotate", [False, True])
def test_bound_retry_and_empty_end_report(store, rotate):
    create(store, observe=True, observe_until=NOW)
    channel = Telegram()
    channel.success = False
    assert not send_reports(store, channel, NOW)
    assert "0 筆" in channel.messages[0]
    assert not send_reports(Store(store.path), channel, NOW + timedelta(minutes=3))
    if rotate:
        channel.revision = "other"
    for hour in range(1, 5):
        assert not send_reports(Store(store.path), channel, NOW + hour * HOUR)
    assert len(channel.messages) == (1 if rotate else 3)


def test_corrupt_state_stops_reports(store):
    create(store, observe=True, observe_until=NOW)
    store.path.with_name("reports.json").write_text("{}")
    channel = Telegram()
    with pytest.raises(ValueError):
        send_reports(store, channel, NOW)
    assert not channel.messages


def test_bad_retry_does_not_block_other_tasks(store):
    import json

    bad = create(store, observe=True, observe_until=NOW)
    create(store, observe=True, observe_until=NOW)
    slots = {
        f"end:{bad}:{NOW.isoformat()}": {
            "revision": "binding",
            "attempt": 1,
            "retry": [],
        }
    }
    store.path.with_name("reports.json").write_text(
        json.dumps({"version": 1, "slots": slots})
    )
    channel = Telegram()
    assert send_reports(store, channel, NOW) == 1
    assert len(channel.messages) == 1 and "樣本不足" in channel.messages[0]


def test_manual_extension_gets_distinct_report_but_timezone_change_does_not(store):
    from zoneinfo import ZoneInfo

    key = create(store, observe=True, observe_until=NOW)
    channel = Telegram()
    assert send_reports(store, channel, NOW) == 1
    for end in (NOW.astimezone(ZoneInfo("Asia/Taipei")), NOW + HOUR):
        task = store.get_task(key)
        updated = TaskSpec.model_validate(dict(task["spec"], observe_until=end))
        store.update_task(key, updated, task["version"], NOW)
        assert not send_reports(store, channel, NOW)
    assert send_reports(Store(store.path), channel, NOW + HOUR) == 1
    assert not send_reports(store, channel, NOW + 2 * HOUR)
    assert len(channel.messages) == 2
