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
