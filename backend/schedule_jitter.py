"""Process-local wake times. The task row always owns the unconsumed nominal slot."""

from datetime import UTC, timedelta

from timing_policy import SlotSampler, window_seconds


LOOKAHEAD = timedelta(seconds=3600)  # TaskSpec.schedule_jitter_max_seconds upper bound
DEFAULT_POLL_SECONDS = 5


def _width(spec, due):
    return timedelta(seconds=window_seconds(
        spec.effective_interval(due), spec.schedule_jitter_ratio, spec.schedule_jitter_max_seconds
    ))


def _skip_expired(spec, due, normal, now, grace):
    """Jump over missed slots arithmetically, including a promotion boundary."""
    window = spec.promotion
    if normal and (not window or not window.start_at <= due < window.end_at or normal <= due):
        raise ValueError("invalid promotion slot")
    while True:
        width = _width(spec, due)
        step = timedelta(minutes=spec.interval_minutes)
        elapsed = now - due
        if elapsed <= width + grace or (not width and elapsed < timedelta(minutes=spec.effective_interval(due))):
            return due, normal, width
        grace = timedelta()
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


class ScheduleJitter:
    def __init__(self):
        self.sampler = SlotSampler()
        self.slots = {}
        self.wake = None

    def forget(self, key):
        old = self.slots.pop(key, None)
        if old is not None:
            self.sampler.discard((key, old))

    def evaluate(self, key, spec, due, normal, now, *, initial):
        now = now.astimezone(UTC)
        grace = timedelta(seconds=DEFAULT_POLL_SECONDS) if self.slots.get(key) == due else timedelta()
        due, normal, width = _skip_expired(spec, due, normal, now, grace)
        if self.slots.get(key) != due:
            self.forget(key)
        if spec.expired(due):
            return None, None, False
        if initial == due or due > now + LOOKAHEAD:
            return due, normal, now >= due
        self.slots[key] = due
        offset = self.sampler.offset((key, due), width.total_seconds())
        target = due + timedelta(seconds=offset)
        if normal:
            target = max(spec.promotion.start_at, min(
                target, spec.promotion.end_at - timedelta(microseconds=1), normal
            ))
        if target > now:
            self.wake = min(self.wake or target, target)
        return due, normal, now >= target

    def wait_seconds(self, now, poll):
        if self.wake is None:
            return poll
        return max(0, min(poll, (self.wake - now).total_seconds()))
