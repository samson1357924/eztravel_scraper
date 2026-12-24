"""Lossless, lock-independent transformations of report delivery evidence."""

import re
from bisect import bisect_right
from datetime import date, datetime
from operator import itemgetter

_TASK = r"[0-9a-f]{32}"
_SCOPE = r"all|direct|connecting"
_GROUP = re.compile(rf"{_TASK}:(?:{_SCOPE})")
_DAILY = re.compile(rf"daily:({_TASK}):([^:]+)(?::({_SCOPE}))?")
_END = re.compile(rf"end:({_TASK}):(.+?)(?::({_SCOPE}))?")
_AUTO = re.compile(rf"auto:({_TASK})(?::({_SCOPE}))?")


def _ordinal(value):
    if isinstance(value, str):
        try:
            day = date.fromisoformat(value)
            if day.isoformat() == value:
                return day.toordinal()
        except ValueError:
            pass
    return None


def _daily(key):
    match = _DAILY.fullmatch(key) if isinstance(key, str) else None
    if match and match[3] and _ordinal(match[2]):
        return f"{match[1]}:{match[3]}", match[2]
    return None


class _Slots(dict):
    """Iterate and serialize physical slots only. Resolve archived days lazily."""

    def __init__(self, physical, archive):
        super().__init__(physical)
        self.archive = archive

    def archived(self, key):
        daily = self.archive and _daily(key)
        if not daily:
            return False
        group, day = daily
        spans = self.archive.get(group, ())
        index = bisect_right(spans, day, key=itemgetter(0)) - 1
        return index >= 0 and day <= spans[index][1]

    def __missing__(self, key):
        if self.archived(key):
            return "closed"
        raise KeyError(key)

    def get(self, key, default=None):
        try:
            return self[key]
        except KeyError:
            return default

    def __contains__(self, key):
        return super().__contains__(key) or self.archived(key)


def _reject_unknown_numbers(value):
    stack = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            for key, item in current.items():
                if not isinstance(key, str):
                    raise ValueError("invalid report state")
                stack.append(item)
        elif isinstance(current, list):
            stack.extend(current)
        elif isinstance(current, bool) or current is None or isinstance(current, str):
            continue
        elif isinstance(current, int):
            continue
        elif isinstance(current, float):
            raise ValueError("report state contains non-integer number")
        else:
            raise ValueError("invalid report state")


def prepare(saved):
    """Validate the envelope and archive. Preserve opaque physical evidence."""
    if not isinstance(saved, dict) or not isinstance(saved.get("slots"), dict):
        raise ValueError("invalid report state")
    version = saved.get("version")
    if type(version) is not int or version not in (1, 2):
        raise ValueError("invalid report state")
    archive = saved.get("daily_ranges", {})
    if ("daily_ranges" in saved) != (version == 2) or not isinstance(archive, dict):
        raise ValueError("invalid report archive")
    for group, spans in archive.items():
        if not isinstance(group, str) or not _GROUP.fullmatch(group):
            raise ValueError("invalid report group")
        if not isinstance(spans, list) or not spans:
            raise ValueError("invalid report ranges")
        previous = 0
        for pair in spans:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("invalid report range")
            start, end = map(_ordinal, pair)
            if not start or not end or not previous < start <= end:
                raise ValueError("invalid report dates")
            previous = end
    slots = _Slots(saved["slots"], archive)
    for key in slots:
        if not isinstance(key, str) or slots.archived(key):
            raise ValueError("invalid or conflicting report slot")
    _reject_unknown_numbers(saved)
    return {**saved, "slots": slots}


def compact(saved):
    """Combine only identical scoped daily closures, regardless of task age."""
    state = prepare(saved)
    physical = {}
    groups = {key: list(spans) for key, spans in state.get("daily_ranges", {}).items()}
    for key, value in state["slots"].items():
        daily = _daily(key) if value == "closed" else None
        if daily:
            group, day = daily
            groups.setdefault(group, []).append([day, day])
        else:
            physical[key] = value

    archive = {}
    for group, spans in groups.items():
        merged = archive[group] = []
        for start, end in sorted(spans):
            if merged and _ordinal(start) == _ordinal(merged[-1][1]) + 1:
                merged[-1][1] = end
            else:
                merged.append([start, end])
    return prepare({**state, "version": 2, "slots": physical, "daily_ranges": archive})


def _aware(value):
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except (TypeError, ValueError, OverflowError):
        return False


def _valid_delivery(value):
    if not isinstance(value, dict):
        return value == "closed"
    from .channels import recognized_revision

    if not recognized_revision(value.get("revision")):
        return False
    if "status" in value:
        return set(value) == {"status", "revision"} and value["status"] == "unsent"
    return (
        set(value) == {"revision", "attempt", "retry"}
        and type(value["attempt"]) is int
        and value["attempt"] in (1, 2)
        and _aware(value["retry"])
    )


def stats(saved):
    """Physical key and value counts can overlap, e.g. a legacy retry."""
    state = prepare(saved)
    slots = state["slots"]
    counts = dict(
        slots=len(slots),
        archived_days=0,
        ranges=0,
        retry=0,
        unsent=0,
        legacy=0,
        unrecognized=0,
    )
    for spans in state.get("daily_ranges", {}).values():
        counts["ranges"] += len(spans)
        for start, end in spans:
            counts["archived_days"] += _ordinal(end) - _ordinal(start) + 1
    for key, value in slots.items():
        daily = _DAILY.fullmatch(key)
        auto = _AUTO.fullmatch(key)
        end = _END.fullmatch(key)
        match = daily or auto or end
        known = bool(auto or (daily and _ordinal(daily[2])) or (end and _aware(end[2])))
        if known and not match.groups()[-1]:
            counts["legacy"] += 1
        if isinstance(value, dict):
            counts["unsent"] += value.get("status") == "unsent"
            counts["retry"] += "retry" in value
        if auto:
            target = isinstance(value, str) and _END.fullmatch(value)
            known = (
                target
                and target[1] == auto[1]
                and (not auto[2] or not target[3] or auto[2] == target[3])
                and _aware(target[2])
                and value in slots
            )
        elif not _valid_delivery(value):
            known = False
        if not known:
            counts["unrecognized"] += 1
    return counts
