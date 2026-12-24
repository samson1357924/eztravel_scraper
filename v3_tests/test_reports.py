"""End of observation and daily reports with a local Telegram stand-in."""

from datetime import UTC, date, datetime, timedelta
import json

import pytest

from backend.alerts import deliver_due, evaluate_run
from backend.channels import AlertExpired, ConfigUnavailable, RecipientChanged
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

    def enabled_revisions(self, *, warnings=False, only=None):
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
    return run_id


def test_copy_starts_its_own_prices_progress_alerts_and_reports(store):
    out = create(store)
    back = create(store, out)
    record(store, out, NOW, 140010)
    run_id = record(store, back, NOW, 201099)
    (first,) = evaluate_run(store, run_id, NOW, ["telegram"])
    assert first["rule"] == "first"
    (delivery,) = deliver_due(store, NOW, lambda *args: True)
    assert delivery["status"] == "sent"
    channel = Telegram()
    assert send_reports(store, channel, NOW) == 1
    reports = store.path.with_name("reports.json")
    original_reports = reports.read_bytes()

    def source_state():
        return dict(
            task=store.get_task(back),
            runs=store.list_runs(back),
            prices=store.list_prices(back),
            events=store.list_events(back),
            deliveries=store.list_deliveries(first["id"]),
            progress=store.detail_cursor(back, 1),
        )

    before = source_state()
    assert before["progress"] == 1
    spec = TaskSpec.model_validate(before["task"]["spec"])
    draft = spec.model_copy(update={"enabled": False, "pair_with": None})
    copy = store.create_task(draft, NOW)
    key = copy["id"]
    assert key != back and copy["flight_filter_lock"] is None
    assert not store.list_runs(key) and not store.list_prices(key) and not store.list_events(key)
    assert store.detail_cursor(key, 1) == 0
    assert reports.read_bytes() == original_reports
    assert source_state() == before

    # Even the same quote and daily report date must qualify once for this ID.
    store.update_task(key, spec, 1, NOW)
    run_id = record(store, key, NOW, 201099)
    (event,) = evaluate_run(store, run_id, NOW, ["telegram"])
    assert event["rule"] == "first" and event["task_id"] == key
    (pending,) = store.list_deliveries(event["id"])
    assert pending["status"] == "pending"
    assert send_reports(store, channel, NOW) == 1
    assert not send_reports(store, channel, NOW)
    assert source_state() == before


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


@pytest.mark.parametrize("reason", [AlertExpired, ConfigUnavailable])
def test_daily_local_abort_preserves_all_three_attempts(store, reason):
    create(store, create(store))

    class Unavailable(Telegram):
        def send_bound(self, channel, message, *, revision, fresh):
            raise reason

    telegram = Telegram()
    telegram.success = False
    minute = timedelta(minutes=1)
    for offset in (0, 6, 37):
        due = NOW + offset * minute
        assert not send_reports(store, Unavailable(), due)
        assert not send_reports(Store(store.path), telegram, due + minute)
    assert len(telegram.messages) == 3
    assert not send_reports(Store(store.path), telegram, NOW + HOUR)
    assert len(telegram.messages) == 3


@pytest.mark.parametrize("reason", [RecipientChanged, RuntimeError])
def test_revoked_or_ambiguous_report_stays_closed(store, reason):
    create(store, observe=True, observe_until=NOW)

    class Interrupted(Telegram):
        def send_bound(self, channel, message, *, revision, fresh):
            raise reason

    if reason is RecipientChanged:
        assert not send_reports(store, Interrupted(), NOW)
    else:
        with pytest.raises(RuntimeError):
            send_reports(store, Interrupted(), NOW)
    assert not send_reports(Store(store.path), Telegram(), NOW + HOUR)
    slots = json.loads(store.path.with_name("reports.json").read_text())["slots"]
    assert list(slots.values()) == ["closed"]


def test_corrupt_state_stops_reports(store):
    create(store, observe=True, observe_until=NOW)
    store.path.with_name("reports.json").write_text("{}")
    channel = Telegram()
    with pytest.raises(ValueError):
        send_reports(store, channel, NOW)
    assert not channel.messages


def test_bad_retry_does_not_block_other_tasks(store):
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


def test_slow_batch_leaves_unattempted_reports_for_next_poll(store):
    current = NOW

    class SlowTelegram(Telegram):
        def send_bound(self, channel, message, *, revision, fresh):
            nonlocal current
            if not fresh():
                raise AlertExpired
            self.messages.append(message)
            current += timedelta(seconds=8)
            return True

    for i in range(26):
        create(store, observe=True, observe_until=NOW - timedelta(minutes=i))
    channel = SlowTelegram()
    for minute in (0, 5, 35, 75):
        current = NOW + timedelta(minutes=minute)
        send_reports(Store(store.path), channel, current, clock=lambda: current)
    assert len(channel.messages) == len(set(channel.messages)) == 26


@pytest.mark.parametrize("damage", ["'{}'", "CAST(x'FF' AS TEXT)"])
def test_bad_history_blocks_only_affected_summary_and_pair(store, damage):
    bad = create(store, observe=True, observe_until=NOW)
    create(store, bad)
    healthy = create(store, observe=True, observe_until=NOW)
    record(store, bad, NOW - HOUR, 400)
    record(store, healthy, NOW - HOUR, 500)
    with store.write() as conn:
        conn.exec_driver_sql(f"UPDATE runs SET snapshot={damage} WHERE task_id=?", (bad,))
    channel = Telegram()
    errors = []
    assert send_reports(store, channel, NOW, on_invalid=errors.append) == 1
    assert bad in errors
    assert not send_reports(Store(store.path), channel, NOW + HOUR, on_invalid=errors.append)
    (message,) = channel.messages
    assert "最低 TWD 5.00" in message


def test_closed_observation_skips_history_scan(store, monkeypatch):
    create(store, observe=True)
    create(store, observe=True, observe_until=NOW)
    channel = Telegram()
    when = NOW + 4 * 24 * HOUR
    assert send_reports(store, channel, when) == 2
    monkeypatch.setattr("backend.reports.samples", lambda *_: pytest.fail("rescanned"))
    assert not send_reports(Store(store.path), channel, when + HOUR)


def test_daily_slots_survive_restore_to_new_directory(store, tmp_path):
    from shutil import copyfile
    from backend.maintenance import backup_database, restore_database

    create(store, create(store))
    channel = Telegram()
    assert send_reports(store, channel, NOW) == 1
    store.engine.dispose()
    backup = tmp_path / "before.sqlite"
    backup_database(store.path, backup)
    target = tmp_path / "trial"
    target.mkdir(mode=0o700)
    db = target / store.path.name
    restore_database(backup, db)
    copyfile(tmp_path / "reports.json", target / "reports.json")
    restored = Store(db)
    assert not send_reports(restored, channel, NOW + HOUR)
    assert send_reports(restored, channel, NOW + 24 * HOUR) == 1
    assert len(channel.messages) == 2


@pytest.mark.parametrize("timeout", [False, True], ids=["rejected", "response-lost"])
def test_telegram_report_retry_after_provider_failure(store, monkeypatch, timeout):
    from types import SimpleNamespace

    from backend.channels import Channels

    create(store, observe=True, observe_until=NOW)
    channels = Channels(store.path.parent)
    channels.update(
        "telegram",
        True,
        {"TELEGRAM_BOT_TOKEN": "123456:fixture_token", "TELEGRAM_CHAT_ID": "1234"},
    )
    attempts = []

    def post(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1 and timeout:
            raise TimeoutError("response lost")
        return SimpleNamespace(status_code=200, json=lambda: {"ok": len(attempts) > 1})

    monkeypatch.setattr("notification_util._http_post", post)
    assert send_reports(store, channels, NOW) == 0
    assert send_reports(store, channels, NOW + timedelta(minutes=4)) == 0
    assert len(attempts) == 1
    # A timeout may mean the first delivery succeeded despite the lost reply.
    assert send_reports(store, channels, NOW + timedelta(minutes=5)) == 1
    assert send_reports(store, channels, NOW + HOUR) == 0
    assert len(attempts) == 2


def _edit(store, key, when, **settings):
    task = store.get_task(key)
    spec = TaskSpec.model_validate(task["spec"] | settings)
    return store.update_task(key, spec, task["version"], when)


@pytest.mark.parametrize("automatic", [False, True])
def test_retention_keeps_closed_legacy_window_without_runs(store, automatic, monkeypatch):
    key = create(store, observe=True, observe_until=None if automatic else NOW)
    task = store.get_task(key)
    end = datetime.fromisoformat(task["created_at"]) + timedelta(days=3) if automatic else NOW
    slot = f"end:{key}:{end.isoformat()}"
    slots = {slot: "closed"}
    if automatic:
        slots[f"auto:{key}"] = slot
    path = store.path.with_name("reports.json")
    path.write_text(json.dumps({"version": 1, "slots": slots}))
    _edit(store, key, end + HOUR, retain_connecting=True)
    telegram = Telegram()
    monkeypatch.setattr("backend.reports.samples", lambda *_: pytest.fail("rescanned closed window"))
    assert not send_reports(Store(store.path), telegram, end + HOUR)
    assert json.loads(path.read_text())["slots"] == slots
    assert not telegram.messages


def test_retention_keeps_legacy_retry_deadline_and_recipient(store):
    key = create(store, observe=True, observe_until=NOW)
    slot = f"end:{key}:{NOW.isoformat()}"
    telegram = Telegram()
    slots = {slot: {"revision": telegram.revision, "attempt": 1, "retry": (NOW + HOUR).isoformat()}}
    path = store.path.with_name("reports.json")
    path.write_text(json.dumps({"version": 1, "slots": slots}))
    _edit(store, key, NOW, retain_connecting=True)
    assert not send_reports(Store(store.path), telegram, NOW)
    telegram.revision = "rotated"
    assert not send_reports(Store(store.path), telegram, NOW + HOUR)
    telegram.revision = "binding"
    assert send_reports(Store(store.path), telegram, NOW + HOUR) == 1
    assert json.loads(path.read_text())["slots"] == {slot: "closed"}


def test_legacy_daily_slot_only_reserves_original_scope(store):
    direct = create(store)
    key = create(store, direct)
    slot = f"daily:{key}:{NOW.date()}"
    path = store.path.with_name("reports.json")
    path.write_text(json.dumps({"version": 1, "slots": {slot: "closed"}}))
    telegram = Telegram()
    _edit(store, key, NOW, retain_connecting=True)
    assert not send_reports(Store(store.path), telegram, NOW)
    other = create(store)
    _edit(store, other, NOW, direct_only=False)
    _edit(store, key, NOW, direct_only=False, pair_with=other)
    assert send_reports(Store(store.path), telegram, NOW) == 1
    assert "全部" in telegram.messages[0]
    _edit(store, key, NOW, direct_only=True, pair_with=direct)
    assert not send_reports(Store(store.path), telegram, NOW + HOUR)
    assert json.loads(path.read_text())["slots"] == {slot: "closed", slot + ":all": "closed"}
