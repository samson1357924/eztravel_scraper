"""爬蟲與排程器共用的查詢設定。回傳值附帶警告，僅爬蟲負責顯示。"""

import math
import os
import re


DEFAULT_RESOURCE_TYPES = ('Ct', 'EzTravel')


def normalize_resource_types(raw) -> tuple[list[str], str | None]:
    """只做格式清理及保序去重。爬蟲查詢前另檢查白名單，排程器則保守計數。"""
    if not isinstance(raw, (list, tuple)) or not raw:
        return list(DEFAULT_RESOURCE_TYPES), '必須是非空清單'
    cleaned = {}
    for item in raw:
        if not isinstance(item, str):
            continue
        try:
            name = item.strip()
        except Exception:
            continue
        if name and re.fullmatch(r'[A-Za-z]+', name):
            cleaned[name] = None
    if not cleaned:
        return list(DEFAULT_RESOURCE_TYPES), '沒有合法項目'
    return list(cleaned), None


def request_delay_seconds(config) -> tuple[float, str | None]:
    """屬性讀取與轉型失敗只影響延遲，不能讓整輪逾時估算失效。"""
    try:
        delay = float(getattr(config, 'REQUEST_DELAY_SECONDS', 0.7))
        if not math.isfinite(delay):
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        return 0.7, 'REQUEST_DELAY_SECONDS 必須是有限數字，改用預設 0.7 秒'
    if delay > 60:
        return 60.0, f'REQUEST_DELAY_SECONDS（{delay}）超過上限，已改用 60 秒'
    floor = 0.0 if os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY') == '1' else 0.3
    return max(floor, delay), None

LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS = 3600
RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS = 300
RATE_LIMIT_MAX_COOLDOWN_SECONDS = 365 * 86400


def _finite_epoch_number(value):
    """Reject booleans, non-finite epochs and overflowing integers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        _value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return _value if math.isfinite(_value) else None


def _active_cooldown_state_unverifiable(state, now):
    """Whether present cooldown fields could hide an active, longer-than-legacy cooldown.

    Expired finite deadlines are safe to self-heal. Active or time-unverifiable safety
    fields must form a consistent legacy deadline or an explicitly marked extended pair.
    """
    keys = ('rate_limit_until', 'rate_limit_issued_at', 'rate_limit_extended')
    if not any(key in state for key in keys):
        return False
    if 'rate_limit_until' not in state:
        return True

    until = _finite_epoch_number(state.get('rate_limit_until'))
    if until is None:
        return True

    marker_present = 'rate_limit_extended' in state
    extended = state.get('rate_limit_extended')
    # The V3 worker writes an explicit False on ordinary cooldown pairs.
    if marker_present and type(extended) is not bool:
        return True
    issued_present = 'rate_limit_issued_at' in state
    if issued_present:
        issued = _finite_epoch_number(state.get('rate_limit_issued_at'))
        if issued is None:
            return True
        duration = until - issued
        if duration < 0 or duration > RATE_LIMIT_MAX_COOLDOWN_SECONDS:
            return True
        if extended is True:
            if duration <= LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS:
                return True
        elif duration > LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS:
            return True
    elif marker_present:
        return True

    if now is None:
        return True
    if until <= now:
        return False
    if not issued_present:
        return until - now > LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS
    return False


def _bounded_setting(config, name, default, minimum, maximum):
    value = getattr(config, name, default)
    if type(value) not in (int, float) or not minimum <= value <= maximum:
        raise ValueError(f"{name} 必須介於 {minimum} 與 {maximum} 之間")
    return float(value)


def _switch(config, name):
    value = getattr(config, name, False)
    if type(value) is not bool:
        raise ValueError(f"{name} 必須是布林值")
    return value


def request_jitter(config):
    if not _switch(config, "REQUEST_JITTER_ENABLED"):
        return False, 0.7, 1.2
    low = _bounded_setting(config, "REQUEST_DELAY_MIN_SECONDS", 0.7, 0.3, 60)
    high = _bounded_setting(config, "REQUEST_DELAY_MAX_SECONDS", 1.2, low, 60)
    return True, low, high


def schedule_jitter(config):
    if not _switch(config, "SCHEDULE_JITTER_ENABLED"):
        return False, 0.025, 120
    ratio = _bounded_setting(config, "SCHEDULE_JITTER_RATIO", 0.025, 0, 0.25)
    cap = _bounded_setting(config, "SCHEDULE_JITTER_MAX_SECONDS", 120, 0, 3600)
    return True, ratio, cap
