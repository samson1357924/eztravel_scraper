"""Telegram reports owned by the single worker, independent of live collection."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import LargeBinary, select
from sqlalchemy.exc import OperationalError

from state_util import _read_dict_strict, atomic_write_json

from .alerts import _money
from .best_fare import samples
from .channels import AlertExpired, ConfigUnavailable, RecipientChanged
from .contracts import TaskSpec
from .history import RUN_SEQUENCE
from .observation_window import deadline
from .schema import runs


def _route(spec):
    scope = {"all": "全部", "direct": "直飛", "connecting": "轉機"}[spec.fare_scope]
    return f"{spec.origin} → {spec.destination}　{spec.start_date}　{scope}"


def _summary(spec, rows, end):
    prices = sorted(
        row["price_minor"]
        for row in rows
        if datetime.fromisoformat(row["finished_at"]) < end
    )
    count = len(prices)
    lines = [
        "票價觀察期結束",
        _route(spec),
        f"截至 {end.astimezone(ZoneInfo(spec.timezone)).isoformat(timespec='minutes')}",
        f"有效樣本 {count} 筆",
    ]
    if count < 8:
        lines.append("樣本不足 8 筆，尚難判斷正常價位。")
    if prices:
        # Nearest-rank quartiles and an exact arithmetic median (including half cents).
        median_sum = prices[count // 2] + prices[(count - 1) // 2]
        median = _money(median_sum // 2) + ("5" if median_sum % 2 else "")
        lines.extend(
            [
                f"最低 {_money(prices[0])}",
                f"第 25 百分位 {_money(prices[(count - 1) // 4])}",
                f"中位數 {median}",
                f"第 75 百分位 {_money(prices[(3 * count - 1) // 4])}",
                f"最高 {_money(prices[-1])}",
            ]
        )
    else:
        lines.append("期間沒有完整有效票價。")
    return "\n".join(lines)


def _leg(store, task, spec, rows, now):
    label = _route(spec)
    with store.engine.connect() as conn:
        latest = conn.scalar(
            select(runs.c.id)
            .where(runs.c.task_id == task["id"], runs.c.finished_at.is_not(None))
            .order_by(RUN_SEQUENCE.desc())
            .limit(1)
        )
    if not rows or not rows[-1]["selected"] or rows[-1]["run_id"] != latest:
        return label + "　缺價（無完整有效報價）", None
    row = rows[-1]
    if (
        datetime.fromisoformat(row["finished_at"]) > now
        or not spec.alert_fresh(row, now)
        or not spec.alert_fresh(dict(row, observed_at=row["oldest_at"]), now)
    ):
        return label + "　缺價（已過期或時間異常）", None
    amount = row["price_minor"]
    stamp = datetime.fromisoformat(row["observed_at"]).astimezone(
        ZoneInfo(spec.timezone)
    )
    return (
        f"{label}　{_money(amount)} ({row['source']})\n觀測時間 {stamp.isoformat(timespec='minutes')}",
        amount,
    )


def _daily(store, outbound, inbound, now):
    lines = ["每日去回程票價摘要"]
    amounts = []
    for task, spec, rows in (outbound, inbound):
        line, amount = _leg(store, task, spec, rows, now)
        lines.append(line)
        if amount is not None:
            amounts.append(amount)
    lines.append(
        "兩張單程合計 " + _money(sum(amounts))
        if len(amounts) == 2
        else "缺價，無法合計。"
    )
    lines.append("分開查詢的單程票價，未保證可同時訂購，請以訂購頁為準。")
    return "\n".join(lines)


def _tasks(store):
    active = {}
    offset = 0
    while True:
        page = store.list_tasks(limit=100, offset=offset)
        for task in page:
            spec = TaskSpec.model_validate(task["spec"])
            if spec.enabled and spec.best_fare:
                active[task["id"]] = (task, spec)
        if len(page) < 100:
            return active
        offset += len(page)


def _slot(state, key, spec):
    # Preserve old reservations made before scopes existed. Pre-upgrade
    # tasks cannot change scopes once history exists.
    return key if key in state and not spec.retain_connecting else f"{key}:{spec.fare_scope}"


def _end_slot(state, task_id, spec, end):
    return _slot(state, f"end:{task_id}:{end.astimezone(UTC).isoformat()}", spec)


def _window_applies(store, key, spec, end):
    """Do not replay an expired window after switching to a different scope.

    Check even a failed or empty final run: it may have no comparable rows.
    With no runs at all, retain the existing no-data summary.
    """
    with store.engine.connect() as conn:
        snapshot = conn.scalar(
            select(runs.c.snapshot.cast(LargeBinary))
            .where(runs.c.task_id == key, runs.c.finished_at < end.astimezone(UTC).isoformat())
            .order_by(RUN_SEQUENCE.desc())
            .limit(1)
        )
    return snapshot is None or TaskSpec.model_validate_json(snapshot).fare_scope == spec.fare_scope


def _task_reports(store, active, key, now, state):
    task, spec = active[key]
    local = now.astimezone(ZoneInfo(spec.timezone))
    daily_key = _slot(state, f"daily:{key}:{local.date()}", spec)
    daily = (
        spec.pair_with in active
        and local.hour >= 20
        and not spec.expired(now)
        and state.get(daily_key) != "closed"
    )
    # An automatic period is anchored to an immutable series. Remember its
    # final slot so we need not scan all observations every minute forever.
    if not daily:
        if not spec.observe:
            return
        slot = (
            _end_slot(state, key, spec, spec.observe_until)
            if spec.observe_until is not None
            else state.get(_slot(state, f"auto:{key}", spec))
        )
        if isinstance(slot, str) and state.get(slot) == "closed":
            return

    rows = list(samples(store, key, spec))
    end = deadline(task, spec, rows)
    if end and now < end:
        return
    if end:
        summary_key = _end_slot(state, key, spec, end)
        if state.get(summary_key) != "closed" and _window_applies(store, key, spec, end):
            yield summary_key, _summary(spec, rows, end), [task]
    if not daily:
        return
    other, out = active[spec.pair_with]
    if (
        out.pair_with is not None
        or out.origin != spec.destination
        or out.destination != spec.origin
        or out.timezone != spec.timezone
        or out.fare_scope != spec.fare_scope
        or out.start_date > spec.start_date
        or out.expired(now)
    ):
        return
    prior = list(samples(store, other["id"], out))
    until = deadline(other, out, prior)
    if until and now < until:
        return
    text = _daily(store, (other, out, prior), (task, spec, rows), now)
    yield daily_key, text, [task, other]


def _due(store, active, now, state, on_invalid):
    for key in active:
        try:
            yield from _task_reports(store, active, key, now, state)
        except (ValueError, TypeError, LookupError, OverflowError, RecursionError, OperationalError):
            # Never generate partial statistics or report unknown history as
            # missing prices. The other tasks can still produce valid reports.
            if on_invalid:
                on_invalid(key)


def send_reports(store, channels, now, *, clock=None, heartbeat=None, on_invalid=None):
    """Reserve before sending. Ambiguous crash outcomes must not be replayed."""
    active = _tasks(store)
    if not any(spec.observe or spec.pair_with for _, spec in active.values()):
        return 0
    path = store.path.with_name("reports.json")
    try:
        saved = _read_dict_strict(path)
    except FileNotFoundError:
        saved = {"version": 1, "slots": {}}
    if saved.get("version") != 1 or not isinstance(saved.get("slots"), dict):
        raise ValueError("invalid report state")
    state = saved["slots"]
    sent = 0
    for key, text, tasks in _due(store, active, now, state, on_invalid):
        # Leave the tail unreserved for the next worker poll. A slow provider
        # must not consume retry attempts for reports it never received.
        if clock and not now <= clock() < now + timedelta(minutes=1):
            break
        revision = channels.enabled_revisions().get("telegram")
        if not revision:
            break
        attempt = 0
        if key in state:
            slot = state[key]
            if not isinstance(slot, dict) or revision != slot.get("revision"):
                continue
            attempt = slot.get("attempt")
            if type(attempt) is not int or attempt not in (1, 2):
                continue
            try:
                if now < datetime.fromisoformat(slot.get("retry")):
                    continue
            except (TypeError, ValueError, OverflowError):
                continue

        def fresh():
            current = clock() if clock else now
            if current < now:
                return False
            for task in tasks:
                live = store.get_task(task["id"])
                if live["deleted"] or live["version"] != task["version"]:
                    return False
            if key.startswith("daily:"):
                zone = ZoneInfo(tasks[0]["spec"]["timezone"])
                if current.astimezone(zone).date() != now.astimezone(zone).date():
                    return False
                legs = []
                for task in reversed(tasks):
                    spec = TaskSpec.model_validate(task["spec"])
                    legs.append((task, spec, list(samples(store, task["id"], spec))))
                if _daily(store, *legs, current) != text:
                    return False
            return True

        if heartbeat:
            heartbeat()
        if key.startswith("end:") and tasks[0]["spec"].get("observe_until") is None:
            task = tasks[0]
            state[_slot(state, f"auto:{task['id']}", TaskSpec.model_validate(task["spec"]))] = key
        state[key] = "closed"
        atomic_write_json(path, saved, require_dir_sync=True)
        try:
            ok = channels.send_bound("telegram", text, revision=revision, fresh=fresh)
        except RecipientChanged:
            continue
        except (AlertExpired, ConfigUnavailable):
            ok = False
        if ok is True:
            sent += 1
        elif attempt < 2:
            state[key] = {
                "revision": revision,
                "attempt": attempt + 1,
                "retry": (now + timedelta(minutes=(5, 30)[attempt])).isoformat(),
            }
            atomic_write_json(path, saved, require_dir_sync=True)
    return sent
