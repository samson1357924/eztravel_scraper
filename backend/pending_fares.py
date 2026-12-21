"""Single-worker, consume-once fare joins. No handles are written to disk."""

from collections import OrderedDict
from copy import deepcopy
from time import monotonic


class PendingFares:
    # Each entry retains at most two sources' three ranked offers, with
    # bounded handles and only the collision counters needed to check them.
    MAX_DAYS = 64
    MAX_AGE = 15 * 60

    def __init__(self):
        self._days = OrderedDict()

    def expire(self):
        now = monotonic()
        while self._days:
            key = next(iter(self._days))
            if 0 <= now - self._days[key][0] < self.MAX_AGE:
                break
            self._days.pop(key)[1].clear()

    def remember(self, run_id, day, matching, rows):
        self.expire()
        key = (run_id, day)
        previous = self._days.pop(key, None)
        if previous is not None:
            # Identical public projections may hide different upstream handles.
            previous[1].clear()
            matching.clear()
            return
        if matching.disabled or any(
            row.get("diagnostic", {}).get("cached") for row in rows.values()
        ):
            # A cached sibling lacks collision evidence for this search.
            matching.clear()
            return
        matching.compact(rows)
        if len(self._days) >= self.MAX_DAYS:
            self._days.popitem(last=False)[1][1].clear()
        # Compare against the persisted observation again at use time. A
        # changed amount, different route, missing sibling or reordered offer
        # must never acquire conditions intended for the original projection.
        self._days[key] = (monotonic(), matching, self._projection(rows))

    @staticmethod
    def _projection(rows):
        return {source: (row["status"], row["complete"], deepcopy(row.get("offers") or []))
                for source, row in rows.items()}

    def take(self, run_id, day, rows):
        self.expire()
        entry = self._days.pop((run_id, day), None)
        if entry is None:
            return None
        _, matching, snapshot = entry
        if snapshot != self._projection(rows):
            matching.clear()
            return None
        return matching
