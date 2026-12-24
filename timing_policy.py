"""Shared timing rules. Only nominal slots belong in durable storage."""
import random


def window_seconds(interval_minutes, ratio, cap):
    return min(interval_minutes * 60 * ratio, cap)


class SlotSampler:
    """Keep each active slot stable across polls within this process."""

    def __init__(self, draw=random.uniform):
        self._draw = draw
        self._offsets = {}

    def offset(self, key, width):
        old = self._offsets.get(key)
        if old is None or old[0] != width:
            self._offsets[key] = width, self._draw(-width, width) if width else 0.0
        return self._offsets[key][1]

    def discard(self, key):
        self._offsets.pop(key, None)


def request_delay(base, enabled, low, high, draw=random.uniform):
    if not enabled:
        return base
    return draw(max(base, low), max(base, high))
