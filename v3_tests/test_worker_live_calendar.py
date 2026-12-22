"""Worker integration with synthetic public calendars, no outbound requests."""

from datetime import UTC, date, datetime, timedelta

import pytest

from backend.calendar import Criteria, Export
from backend.contracts import TaskSpec
from backend.database import migrate
from backend.detail import StopQuery
from backend.worker import Worker

NOW = datetime(2027, 2, 25, tzinfo=UTC)
MARCH = date(2027, 3, 1)
DIRECT = Criteria(origin="SPK", destination="TPE", direct_only=True)


def setup_run(root, monkeypatch, *, live=True, length=31, start=MARCH, now=NOW):
    monkeypatch.setenv("EZTRAVEL_ALLOW_LIVE", "1" if live else "0")
    migrate(root / "monitor.sqlite3")
    worker = Worker(root, now=lambda: now)
    spec = TaskSpec(
        name="calendar", origin="SPK", destination="TPE", direct_only=True,
        mode="calendar", live_calendar=True, enabled=False,
        start_date=start, end_date=start + timedelta(days=length - 1),
    )
    task = worker.store.create_task(spec, now)
    worker.store.enqueue(task["id"], now)
    return worker, worker.store.claim(now)


def window(first=MARCH, *, length=31, price=570000, **changes):
    data = dict(
        criteria=DIRECT, first_month=first, currency="TWD", observed_at=NOW,
        verified=False, days=[
            dict(date=first + timedelta(days=i), status="price", price_minor=price + i)
            for i in range(length)
        ],
    )
    return Export.model_validate(data | changes)


def prices(worker, run):
    return worker.store.list_prices(run["task_id"], run_id=run["id"], limit=100)


def test_march_direct_calendar_uses_new_window_only(tmp_path, monkeypatch, capsys):
    worker, run = setup_run(tmp_path, monkeypatch)
    offline = tmp_path / "calendar"
    offline.mkdir(mode=0o700)
    saved = window(price=100).model_dump_json()
    (offline / "other.json").write_text(saved)
    calls = []

    def capture(root, criteria, month, *, checkpoint, on_attempt):
        calls.append((root, criteria, month))
        for number in range(3):
            checkpoint()
            on_attempt()
            assert worker.store.get_run(run["id"])["requests"] == number + 1
        return window(), 3

    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    result = worker.run_one(run)
    assert calls == [(tmp_path, DIRECT, MARCH)]
    assert result["status"] == "succeeded" and result["completed"] == 31
    assert result["requests"] == 3
    rows = prices(worker, run)
    assert sorted(row["price_minor"] for row in rows) == list(range(570000, 570031))
    assert all(
        row["scope"] == "direct" and row["mode"] == "calendar"
        and row["source"] == "EzTravel" and not row["verified"]
        for row in rows
    )
    assert (offline / "other.json").read_text() == saved
    assert list(offline.iterdir()) == [offline / "other.json"]
    logs = capsys.readouterr().err
    assert "calendar_live" in logs and "calendar_import" not in logs


def test_months_share_window_and_partial_survives_second_window_stop(tmp_path, monkeypatch):
    worker, run = setup_run(tmp_path, monkeypatch, length=62)
    calls = []

    def capture(root, criteria, month, *, checkpoint, on_attempt):
        calls.append(month)
        on_attempt()
        if month == MARCH:
            return window(length=61), 1
        on_attempt()
        raise StopQuery("rate_limited", 2, detail="http_403", origin="response", source="EzTravel")

    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    result = worker.run_one(run)
    assert calls == [MARCH, date(2027, 5, 1)]
    assert result["status"] == "partial" and result["completed"] == 61
    assert result["requests"] == 3 and len(prices(worker, run)) == 61
    assert result["error"] == "rate_limited" and result["stop_detail"] == "http_403"
    assert result["stop_origin"] == "response" and result["stop_source"] == "EzTravel"


@pytest.mark.parametrize("case", ["stale", "future", "scope", "verified", "month", "browser", "incomplete"])
def test_worker_fails_closed_without_fallback(tmp_path, monkeypatch, case, capsys):
    worker, run = setup_run(tmp_path, monkeypatch)
    offline = tmp_path / "calendar"
    offline.mkdir(mode=0o700)
    (offline / "fallback.json").write_text(window().model_dump_json())

    def capture(root, criteria, month, *, checkpoint, on_attempt):
        on_attempt()
        if case == "browser":
            raise RuntimeError("private browser URL")
        bad = {
            "stale": window(observed_at=NOW - timedelta(seconds=1)),
            "future": window(observed_at=NOW + timedelta(seconds=1)),
            "scope": window(criteria=Criteria(origin="SPK", destination="TPE")),
            "verified": window(verified=True),
            "month": window(first=date(2027, 5, 1)),
            "incomplete": window(days=[]),
        }
        return bad[case], 1

    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    result = worker.run_one(run)
    assert result["status"] == "failed" and result["error"] == "provider"
    assert result["requests"] == 1 and not prices(worker, run)
    assert "private browser" not in capsys.readouterr().err


@pytest.mark.parametrize("cause,expected", [
    ("cancel", "cancelled"), ("timeout", "failed"), ("budget", "failed"), ("disabled", "config_error"),
])
def test_worker_respects_guard_boundaries(tmp_path, monkeypatch, cause, expected):
    worker, run = setup_run(tmp_path, monkeypatch, live=cause != "disabled")

    def capture(root, criteria, month, *, checkpoint, on_attempt):
        if cause == "disabled":
            pytest.fail("network disabled")
        on_attempt()
        if cause == "budget":
            raise StopQuery("budget")
        if cause == "timeout":
            raise TimeoutError()
        worker.store.cancel(run["id"], NOW)
        checkpoint()
        pytest.fail("must stop before next request")

    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    result = worker.run_one(run)
    assert result["status"] == expected and not prices(worker, run)
    assert result["requests"] == (0 if cause == "disabled" else 1)
    if cause in ("timeout", "budget"):
        assert result["error"] == cause


def test_partial_display_prices_do_not_fabricate_exact_quotes(tmp_path, monkeypatch):
    worker, run = setup_run(tmp_path, monkeypatch, length=5)

    def capture(root, criteria, month, *, checkpoint, on_attempt):
        on_attempt()
        return window(days=[
            {"date": MARCH + timedelta(days=i), "display_twd": value}
            for i, value in enumerate(["5,888", "1.23萬", "查價", ""])
        ]), 1

    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    result = worker.run_one(run)
    assert result["status"] == "partial" and result["completed"] == 5 and result["requests"] == 1
    rows = sorted(prices(worker, run), key=lambda row: row["departure_date"])
    assert [(r["status"], r["price_minor"]) for r in rows] == [
        ("price", 588800), ("not_loaded", None), ("not_loaded", None),
        ("blank", None), ("missing", None),
    ]


def test_checkpoint_after_slow_capture_prevents_recording(tmp_path, monkeypatch):
    worker, run = setup_run(tmp_path, monkeypatch)
    elapsed = [0.0]
    monkeypatch.setattr("backend.worker.time.monotonic", lambda: elapsed[0])

    def capture(root, criteria, month, *, checkpoint, on_attempt):
        on_attempt()
        elapsed[0] += worker.timeout
        return window(), 1

    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    result = worker.run_one(run)
    assert result["status"] == "failed" and result["error"] == "timeout"
    assert result["requests"] == 1 and not prices(worker, run)


def test_worker_with_offline_chromium_and_actual_guard(tmp_path, monkeypatch):
    """Exercise the March picker, guard, worker and SQLite using fake responses only."""
    pytest.importorskip("playwright.sync_api")
    from unittest.mock import MagicMock
    import request_ledger
    from v3_tests.test_calendar_picker import later_window
    from v3_tests.test_live_calendar import response

    worker, run = setup_run(tmp_path, monkeypatch)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    monkeypatch.setattr("scripts.calendar_picker.datetime", Clock)
    cells = "".join(
        f'<div role="gridcell" aria-label="{label}">{text} 7,200</div>'
        for label, text in later_window(MARCH)
    )
    html = """
    <main>
      <label><input type="radio">單程</label>
      <label>出發地<input value="SPK 札幌"></label>
      <label>目的地<input id="dest"></label>
      <ul><li onclick="document.querySelector('#dest').value='TPE 台北(任何)'">台北(任何)</li></ul>
      <label>日期<input onclick="document.querySelector('dialog').showModal();
        setTimeout(()=>document.querySelectorAll('[role=gridcell]').forEach(cell=>{
          cell.innerText=cell.innerText.replace('7,200','6,314')
        }),1100)"></label>
      <p>人數 1 成人・0 孩童・0 嬰兒</p>
      <button>航空公司偏好</button><button>艙等</button>
      <label><input type="checkbox">直飛</label>
      <dialog aria-label="Choose Date"><span>幣別：TWD，每位成人票價</span>
    """ + cells + "</dialog></main>"
    relay = MagicMock(return_value=response(200, html))
    monkeypatch.setattr("requests.Session.request", relay)
    result = worker.run_one(run)
    assert result["status"] == "succeeded" and result["completed"] == 31
    assert result["requests"] == relay.call_count == 1
    assert request_ledger.read_used(tmp_path / request_ledger.LEDGER_FILENAME) == 1
    rows = prices(worker, run)
    assert len(rows) == 31
    assert all(r["price_minor"] == 631400 and r["scope"] == "direct" and not r["verified"] for r in rows)


def test_live_worker_obeys_existing_detail_stop_before_browser(tmp_path, monkeypatch):
    worker, run = setup_run(tmp_path, monkeypatch)
    (tmp_path / ".scraper_state.json").write_text('{"request_blocked":"http_403"}')

    def forbidden(*args, **kwargs):
        pytest.fail("existing block must prevent live requests")

    monkeypatch.setattr("requests.Session.request", forbidden)
    result = worker.run_one(run)
    assert result["error"] == "rate_limited" and result["stop_detail"] == "http_403"
    assert result["stop_origin"] == "local_guard" and result["requests"] == 0
    assert not prices(worker, run)


def test_progress_failure_preserves_attempt_count(tmp_path, monkeypatch):
    worker, run = setup_run(tmp_path, monkeypatch)

    def capture(root, criteria, month, *, checkpoint, on_attempt):
        on_attempt()
        pytest.fail("must not continue after progress failure")

    def fail(*args, **kwargs):
        raise OSError("progress unavailable")

    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    monkeypatch.setattr(worker.store, "progress", fail)
    result = worker.run_one(run)
    assert result["status"] == "failed" and result["requests"] == 1
    assert not prices(worker, run)


@pytest.mark.parametrize("start,end", [
    (date(2099, 1, 1), date(2099, 1, 31)),
    (date(2028, 3, 31), date(2028, 4, 1)),
])
def test_unreachable_range_fails_before_opening_first_window(tmp_path, monkeypatch, start, end):
    def forbidden(*args, **kwargs):
        pytest.fail("unreachable live calendar must not open the browser")

    monkeypatch.setattr("scripts.live_calendar.capture", forbidden)
    worker, run = setup_run(tmp_path, monkeypatch, start=start, length=(end - start).days + 1)
    result = worker.run_one(run)
    assert result["status"] == "config_error" and result["error"] == "config"
    assert result["requests"] == result["completed"] == 0
    assert not prices(worker, run)


def test_second_month_after_last_click_is_reachable_in_taipei(tmp_path, monkeypatch):
    # Still February in UTC, already March in Taipei. The final window is March/April 2028.
    now = datetime(2027, 2, 28, 16, tzinfo=UTC)
    target = date(2028, 4, 1)
    worker, run = setup_run(tmp_path, monkeypatch, start=target, now=now, length=1)

    def capture(root, criteria, month, *, checkpoint, on_attempt):
        assert month == target
        on_attempt()
        return window(first=date(2028, 3, 1), length=32, observed_at=now), 1

    monkeypatch.setattr("scripts.live_calendar.capture", capture)
    result = worker.run_one(run)
    assert result["status"] == "succeeded" and result["requests"] == 1
