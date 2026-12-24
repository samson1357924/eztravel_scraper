"""Process-local wake times. The task row always owns the unconsumed nominal slot."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from heapq import nsmallest

from timing_policy import SlotSampler, window_seconds


LOOKAHEAD = timedelta(seconds=3600)  # TaskSpec.schedule_jitter_max_seconds upper bound
DEFAULT_POLL_SECONDS = 5


def _width(spec, due):
    return timedelta(seconds=window_seconds(
        spec.effective_interval(due), spec.schedule_jitter_ratio, spec.schedule_jitter_max_seconds
    ))


def _skip_expired(spec, due, normal, now, observed, earliest, deferred):
    """Jump over missed slots arithmetically, including a promotion boundary."""
    window = spec.promotion
    if normal and (not window or not window.start_at <= due < window.end_at or normal <= due):
        raise ValueError("invalid promotion slot")
    while True:
        width = _width(spec, due)
        step = timedelta(minutes=spec.interval_minutes)
        elapsed = now - due
        # A live worker may spend an entire tick in another run. Keep its
        # current draw, but never replay missed rounds after the next slot.
        current = elapsed < timedelta(minutes=spec.effective_interval(due))
        # A known spacing wait survives a late wake, including when we
        # advance to the nominal containing the floor. It cannot revive
        # a later, independently expired slot or survive a cold restart.
        covered = earliest is not None and (
            due <= earliest or (deferred and due - earliest <= width)
        )
        waiting = covered and (deferred or now <= earliest)
        if elapsed <= width or (current and (not width or observed or waiting)):
            return due, normal, width, covered
        observed = False
        if normal:
            # An expired acceleration cannot consume its reserved normal slot.
            fast = timedelta(minutes=window.interval_minutes)
            candidate = due + max(1, elapsed // fast) * fast
            if candidate >= normal or candidate >= window.end_at:
                due, normal = normal, None
            else:
                due = candidate
        elif window and now < window.end_at:
            # Jump directly to the final regular anchor before the promotion.
            jump = (min(now, window.start_at) - due) // step
            if jump > 0:
                due += jump * step
                continue
            advance = max(window.start_at, due + timedelta(minutes=window.interval_minutes))
            if advance < min(window.end_at, due + step):
                normal, due = due + step, advance
            else:
                due += step
        else:
            # Try the most recent nominal slot, then the next if it also expired.
            due += max(1, elapsed // step) * step


@dataclass(frozen=True)
class _Slot:
    version: int
    due: datetime
    target: datetime
    normal: datetime | None = None
    schedule: tuple | None = None


class ScheduleJitter:
    def __init__(self):
        self.sampler = SlotSampler()
        self.slots = {}
        self.backlog = None
        self.last_scan = None

    def scanned(self, now, saturated):
        # Rows beyond either page can enter their window while a worker is
        # busy. Remember the span of this sweep only, never across restart.
        self.backlog = (self.backlog or now) if saturated else None
        self.last_scan = now

    def waiting(self, key, version, due, now):
        """Skip sleepers without hiding a concurrent schedule edit."""
        slot = self.slots.get(key)
        return bool(slot and slot.target > now and slot.version == version
                    and slot.due.isoformat().encode() == due)

    def ready_keys(self, now, limit):
        # A negative offset can mature ahead of the rotating future sweep.
        return [key for _, key in nsmallest(limit, (
            (slot.target, key) for key, slot in self.slots.items() if slot.target <= now
        ))]

    def defer(self, key, version, due, target):
        self.slots[key] = _Slot(version, due, target)

    def forget(self, key):
        old = self.slots.pop(key, None)
        if old is not None:
            self.sampler.discard((key, old.due))

    def evaluate(self, key, spec, due, normal, now, *, initial, version, earliest):
        now = now.astimezone(UTC)
        slot = self.slots.get(key)
        if initial == due and normal is None:
            # Creation and reactivation are immediate, even after a long tick.
            self.forget(key)
            target = max(due, earliest) if earliest else due
            self.defer(key, version, due, target)
            return due, normal, now >= target

        # An editor increments the version even for a rename. Recheck the
        # timing inputs after an edit before carrying a pending wake forward.
        schedule = (
            spec.mode, spec.interval_minutes, spec.promotion, spec.timezone,
            spec.start_date, spec.end_date, spec.rolling_days,
            spec.schedule_jitter_ratio, spec.schedule_jitter_max_seconds,
        )
        if slot and slot.version != version and slot.schedule != schedule:
            self.forget(key)
            slot = None

        # A promotion may have ended between polls. If its target reached
        # the reserved normal instant (or was deferred beyond it by spacing),
        # that normal check does not need another draw.
        coalesced = slot and slot.normal == due <= slot.target
        observed = coalesced or (slot and slot.due == due)
        if self.backlog and not observed:
            width = _width(spec, due)
            observed = self.backlog <= due + width and self.last_scan >= due - width
        before = due
        deferred = slot and slot.target == earliest and due in (slot.due, slot.normal)
        due, normal, width, covered = _skip_expired(spec, due, normal, now, observed, earliest, deferred)
        if slot and slot.due != due:
            self.forget(key)
        if spec.expired(due):
            return None, None, False
        if due > now + LOOKAHEAD:
            return due, normal, False
        # A safety delay can carry the previous round into the next
        # nominal. Consume both once, without a second random delay.
        if slot and slot.due == due:
            target = slot.target
        elif (coalesced and slot.normal == due) or (before < due and covered):
            target = due
        else:
            offset = self.sampler.offset((key, due), width.total_seconds())
            target = due + timedelta(seconds=offset)
        if normal:
            target = max(spec.promotion.start_at, min(
                target, spec.promotion.end_at - timedelta(microseconds=1), normal
            ))
        if earliest:
            target = max(target, earliest)
        self.slots[key] = _Slot(version, due, target, normal, schedule)
        return due, normal, now >= target

    def wait_seconds(self, now, poll):
        wake = min((slot.target for slot in self.slots.values()), default=None)
        if wake is None:
            return poll
        return max(0, min(poll, (wake - now).total_seconds()))
