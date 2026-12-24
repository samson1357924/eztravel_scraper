"""Telegram reports owned by the single worker, independent of live collection."""

from contextlib import nullcontext
import fcntl
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import LargeBinary, select
from sqlalchemy.exc import OperationalError

from state_util import _open_regular_state_file, atomic_write_json, state_lock

from . import report_files
from .alerts import _money
from .best_fare import samples
from .channels import Channels, AlertExpired, ConfigUnavailable, RecipientChanged, recognized_revision
from .contracts import TaskSpec
from .history import RUN_SEQUENCE
from .observation_window import deadline
from .report_files import read as _report_state
from .schema import monitor_tasks, runs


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
        page = store.list_tasks(limit=100, offset=offset, include_report_scope=True)
        for task in page:
            spec = TaskSpec.model_validate(task["spec"])
            if spec.enabled and spec.best_fare:
                active[task["id"]] = (task, spec)
        if len(page) < 100:
            return active
        offset += len(page)


def _slot(state, key, task, spec):
    # Old slots (including retry reservations) belong to the original scope,
    # independent of whether the task now collects other fares as well.
    if key in state and task["raw_initial_scope"] in (None, spec.fare_scope.encode()):
        return key
    return f"{key}:{spec.fare_scope}"


def _end_slot(state, task, spec, end, changed_at):
    key = _slot(state, f"end:{task['id']}:{end.astimezone(UTC).isoformat()}", task, spec)
    # A late switch cannot start a report. Restoring the exact scope and
    # deadline can resume a suspended retry under its original delivery rules.
    if changed_at is not None and changed_at >= end and key not in state:
        return None
    return key


def _changed_at(task):
    initial, changed = task["raw_initial_scope"], task["raw_scope_changed_at"]
    if initial not in (None, b"direct", b"all", b"connecting") or (initial is None) != (changed is None):
        raise ValueError("invalid report scope")
    return datetime.fromisoformat(changed.decode()) if changed is not None else None


def _closed(path, key):
    # Read-only, nonblocking probe. Re-read after taking the lock because
    # the sender may already have replaced its reservation with a retry.
    try:
        stream = _open_regular_state_file(str(path) + ".lock")
    except FileNotFoundError:
        return True  # Legacy closed slot or restored backup.
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return _report_state(path)["slots"].get(key) == "closed"


def pending_end_report(store, conn, task_id, spec, now):
    """A disabled task or missing Telegram configuration defers a due report."""
    if not spec.observe:
        return False
    t = monitor_tasks.c
    task = conn.execute(select(
        t.id, t.created_at,
        t.initial_scope.cast(LargeBinary).label("raw_initial_scope"),
        t.scope_changed_at.cast(LargeBinary).label("raw_scope_changed_at"),
    ).where(t.id == task_id)).mappings().one()
    path = store.path.with_name("reports.json")
    try:
        changed = _changed_at(task)
        state = _report_state(path)["slots"]
        if spec.observe_until is None:
            key = state.get(_slot(state, f"auto:{task_id}", task, spec))
            if isinstance(key, str) and state.get(key) == "closed":
                return not _closed(path, key)
        end = deadline(task, spec, samples(store, task_id, spec, conn=conn))
        if not end or now < end:
            return False
        key = _end_slot(state, task, spec, end, changed)
        if key is None:
            return False
        slot = state.get(key)
        if slot == "closed":
            return not _closed(path, key)
        if isinstance(slot, dict) and recognized_revision(slot.get("revision")):
            # An explicitly revoked recipient cannot receive a bound retry.
            # Missing settings, however, may be restored.
            try:
                Channels(path.parent)._recipient("telegram", slot["revision"])
            except RecipientChanged:
                return False
            except ConfigUnavailable:
                pass
        return True
    except (OSError, ValueError, TypeError, LookupError, OverflowError, RecursionError):
        return True


def _attempt(state, key, now, revision):
    """Return the spent attempts, or None if this slot cannot be sent."""
    if key not in state:
        return 0
    slot = state[key]
    if slot == {"status": "unsent", "revision": revision}:
        return 0
    if not isinstance(slot, dict) or "status" in slot or revision != slot.get("revision"):
        return None
    attempt = slot.get("attempt")
    if type(attempt) is not int or attempt not in (1, 2):
        return None
    try:
        return attempt if now >= datetime.fromisoformat(slot.get("retry")) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _waiting(spec, now):
    return spec.observe and spec.observe_until is not None and now < spec.observe_until


def _task_reports(store, active, key, now, state, revision):
    task, spec = active[key]
    changed_at = _changed_at(task)
    if _waiting(spec, now):
        return
    local = now.astimezone(ZoneInfo(spec.timezone))
    daily_key = _slot(state, f"daily:{key}:{local.date()}", task, spec)
    daily = (
        spec.pair_with in active
        and local.hour >= 20
        and not spec.expired(now)
        and _attempt(state, daily_key, now, revision) is not None
    )
    if daily:
        other, out = active[spec.pair_with]
        daily = (
            out.pair_with is None
            and out.origin == spec.destination
            and out.destination == spec.origin
            and out.timezone == spec.timezone
            and out.fare_scope == spec.fare_scope
            and out.start_date <= spec.start_date
            and not out.expired(now)
            and not _waiting(out, now)
        )

    # A blocked daily pair can still have an independent end report.
    if not daily:
        if not spec.observe:
            return
        if spec.observe_until is not None:
            slot = _end_slot(state, task, spec, spec.observe_until, changed_at)
            if slot is None:
                return
        else:
            # Automatic periods are anchored to an immutable series.
            slot = state.get(_slot(state, f"auto:{key}", task, spec))
        if isinstance(slot, str) and _attempt(state, slot, now, revision) is None:
            return

    rows = list(samples(store, key, spec))
    end = deadline(task, spec, rows)
    if end and now < end:
        return
    if end:
        summary_key = _end_slot(state, task, spec, end, changed_at)
        if summary_key is not None and _attempt(state, summary_key, now, revision) is not None:
            yield summary_key, _summary(spec, rows, end), [task]
    if not daily:
        return
    prior = list(samples(store, other["id"], out))
    until = deadline(other, out, prior)
    if until and now < until:
        return
    text = _daily(store, (other, out, prior), (task, spec, rows), now)
    yield daily_key, text, [task, other]


def _due(store, active, now, state, on_invalid, revision):
    for key in active:
        try:
            yield from _task_reports(store, active, key, now, state, revision)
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
    with report_files.sender_lock(path):
        return _send_locked(path, store, channels, active, now, clock, heartbeat, on_invalid)


def _send_locked(path, store, channels, active, now, clock, heartbeat, on_invalid):
    saved = _report_state(path)
    state = saved["slots"]
    revision = channels.enabled_revisions(only="telegram").get("telegram")
    if not revision:
        return 0
    sent = 0
    for key, text, tasks in _due(store, active, now, state, on_invalid, revision):
        # Leave the tail unreserved for the next worker poll. A slow provider
        # must not consume retry attempts for reports it never received.
        if clock and not now <= clock() < now + timedelta(minutes=1):
            break
        revision = channels.enabled_revisions().get("telegram")
        if not revision:
            break
        # A local abort before the first POST still binds this report to
        # its recipient. Only this exact marker permits an unspent first try.
        unsent = {"status": "unsent", "revision": revision}
        slot = state.get(key, unsent)
        attempt = _attempt(state, key, now, revision)
        if attempt is None:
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
        # "closed" precedes Telegram I/O for crash safety. Scope changes must
        # distinguish a live reservation from a terminal slot until any retry
        # is durable. Never hold a SQLite transaction over network I/O.
        with state_lock(path) if key.startswith("end:") else nullcontext():
            if key.startswith("end:") and tasks[0]["spec"].get("observe_until") is None:
                task = tasks[0]
                state[_slot(state, f"auto:{task['id']}", task, TaskSpec.model_validate(task["spec"]))] = key
            state[key] = "closed"
            report_files.publish(path, saved, writer=atomic_write_json)
            try:
                ok = channels.send_bound("telegram", text, revision=revision, fresh=fresh)
            except RecipientChanged:
                continue
            except (AlertExpired, ConfigUnavailable):
                # Both are local checks before the Telegram POST. Restore the
                # bound first send or retry without spending an attempt.
                state[key] = slot
                report_files.publish(path, saved, writer=atomic_write_json)
                continue
            if ok is True:
                sent += 1
            elif attempt < 2:
                state[key] = {
                    "revision": revision,
                    "attempt": attempt + 1,
                    "retry": (now + timedelta(minutes=(5, 30)[attempt])).isoformat(),
                }
                report_files.publish(path, saved, writer=atomic_write_json)
    return sent
