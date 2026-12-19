# -*- coding: utf-8 -*-
"""run_schedule.py 的離線單元測試（不打網路、不寫入 repo 根目錄；不需真實 config.py）。

用法：
    python3 tests/test_run_schedule.py     # 直接執行（僅需 requirements.txt 內套件（requests／schedule），離線執行）
"""
import sys
import os
import json
import re
import stat
import tempfile
import subprocess
from datetime import datetime, timedelta

# Repository root
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 在 import run_schedule 之前：建立暫存目錄並注入 log／state 路徑，避免寫入 repo 根目錄
_TMPDIR = tempfile.mkdtemp()
os.environ['SCHEDULER_LOG_PATH'] = os.path.join(_TMPDIR, 'schedule_log.log')
os.environ['SCHEDULER_STATE_PATH'] = os.path.join(_TMPDIR, '.scheduler_state.json')

FUTURE = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')

# 共用假 config 由 tests/conftest.py 在 import run_schedule 之前安裝（pytest 會先載入
# conftest；缺少 SCHEDULE_INTERVAL_MINUTES → 60 預設路徑），讓 run_schedule 與 scraper
# 共用同一個 config 物件。直接執行本檔時 pytest 不會載入 conftest，故僅在尚未安裝時補載。
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
if 'config' not in sys.modules:
    import conftest  # noqa: F401,E402
from cli_fixture import child_root  # noqa: E402

fake_config = sys.modules['config']

import run_schedule  # noqa: E402
import requests  # noqa: E402

assert run_schedule.initialize_cli() == 0

try:
    import pytest
except Exception:  # 直接執行本檔（run_all）且未裝 pytest 時：parametrize 退為記錄案例的 identity 裝飾器，run_all 據 _direct_cases 展開呼叫
    class _ParametrizeStub:
        def parametrize(self, _argname, cases):
            def deco(fn):
                fn._direct_cases = [tuple(c) if isinstance(c, tuple) else (c,) for c in cases]
                return fn

            return deco

    class _PytestStub:
        mark = _ParametrizeStub()

        @staticmethod
        def param(*values, **_k):
            return values

    pytest = _PytestStub()  # type: ignore[assignment]

_SENTINEL = object()


def _save_attrs(module, keys):
    return {k: getattr(module, k, _SENTINEL) for k in keys}


def _restore_attrs(module, saved):
    for k, v in saved.items():
        if v is _SENTINEL:
            try:
                delattr(module, k)
            except AttributeError:
                pass
        else:
            setattr(module, k, v)


def _reset_state():
    """刪除 state 檔，讓各測試互不影響冷卻狀態。"""
    try:
        os.remove(run_schedule.STATE_PATH)
    except OSError:
        pass


class _Resp:
    """假的 requests 回應：含 status_code／json()／text。"""

    def __init__(self, status_code=200, body=None, text=''):
        self.status_code = status_code
        self._body = {'ok': True} if body is None else body
        self.text = text or json.dumps(self._body, ensure_ascii=False)

    def json(self):
        return self._body


def test_notify_failure_refuses_when_config_broken():
    # config 無法 import（以 sys.modules['config'] = None 模擬）→ 絕不嘗試發送，只記 log
    _reset_state()
    _absent = object()
    saved_config_module = sys.modules.get('config', _absent)
    real_post = requests.post
    bomb_called = []

    def bomb(*a, **k):
        bomb_called.append(True)
        raise AssertionError('requests.post 不應被呼叫')

    sys.modules['config'] = None
    requests.post = bomb
    try:
        result = run_schedule.notify_failure('機票爬蟲任務', 'GMAIL_PASSWORD=' + 'x' * 40)
        assert result is None
        assert not bomb_called
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        requests.post = real_post
        if saved_config_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_config_module
        _reset_state()


def test_notify_failure_config_provider_class_name_not_persisted():
    # A dynamically named provider exception must not reach the persistent scheduler log.
    import sanitize_util
    from unittest.mock import patch

    _reset_state()
    canary = 'DynamicConfigClassCanary_7f34d1'
    ProviderError = type(canary, (RuntimeError,), {})
    records, handler, saved_level = _start_log_capture()
    try:
        with patch.object(run_schedule, 'sanitize_truncated', side_effect=lambda value, limit: value), \
                patch.object(sanitize_util, 'get_config', side_effect=ProviderError('provider detail')):
            run_schedule.notify_failure('機票爬蟲任務', 'detail-provider-canary')

        assert any('channel=config' in record for record in records), records
        assert not any(canary in record for record in records), records
        assert run_schedule.load_alert_ts() == 0.0
        for log_handler in run_schedule.logger.handlers:
            flush = getattr(log_handler, 'flush', None)
            if callable(flush):
                flush()
        with open(run_schedule.LOG_PATH, 'r', encoding='utf-8', errors='replace') as stream:
            assert canary not in stream.read()
    finally:
        _stop_log_capture(handler, saved_level)
        _reset_state()


def test_notify_failure_stopped_early_class_name_not_persisted():
    # A dynamically named provider exception between channels must not reach the sink/log.
    import sanitize_util
    from unittest.mock import patch

    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    post_calls = []
    canary = 'DynamicMidChannelClassCanary_92ac61'
    ProviderError = type(canary, (RuntimeError,), {})

    def successful_post(*args, **kwargs):
        post_calls.append((args, kwargs))
        return _Resp(200, {'ok': True})

    records, handler, saved_level = _start_log_capture()
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = successful_post
        with patch.object(run_schedule, 'sanitize_truncated', side_effect=lambda value, limit: value), \
                patch.object(
                    sanitize_util, 'get_config',
                    side_effect=[fake_config, ProviderError('provider detail')],
                ) as get_config:
            run_schedule.notify_failure('機票爬蟲任務', 'detail-mid-channel-canary')

        assert get_config.call_count == 2
        assert len(post_calls) == 1, post_calls
        assert run_schedule.load_alert_ts() > 0
        assert any('channel=config outcome=stopped level=warning' in record for record in records), records
        assert not any(canary in record for record in records), records
        for log_handler in run_schedule.logger.handlers:
            flush = getattr(log_handler, 'flush', None)
            if callable(flush):
                flush()
        with open(run_schedule.LOG_PATH, 'r', encoding='utf-8', errors='replace') as stream:
            assert canary not in stream.read()
    finally:
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_blocked_when_config_permission_0644():
    # B4 fail-closed：真實暫存 config 檔 chmod 0644 → notify_failure 阻斷發送（LINE/Telegram 零呼叫、
    # 不寫冷卻、只記一筆阻斷警告）；既有 fake config 測試（無檔案路徑）不受影響、照常放行送出
    import logging
    import shutil
    import types
    from unittest.mock import patch
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []
    widen_path = {}  # 中途變寬模擬：{'path': path} 時 LINE 送出期間 chmod 0644

    def counting_post(*a, **k):
        calls.append((a, k))
        if widen_path.get('path') and a and 'api.line.me' in a[0]:
            os.chmod(widen_path['path'], 0o644)
        return _Resp(200, {'ok': True})

    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'config.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('X = 1\n')
    os.chmod(path, 0o644)
    fake_spec = types.SimpleNamespace(origin=path)
    import sanitize_util
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _Capture()
    run_schedule.logger.addHandler(handler)
    try:
        # 新契約：find_spec fallback 僅在無 in-memory 模組或已記錄真實來源模組時使用
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = sys.modules.get('config')
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            result = run_schedule.notify_failure('機票爬蟲任務', 'detail-perm-blocked')
        assert result is None
        assert calls == []
        assert run_schedule.load_alert_ts() == 0.0
        assert sum('chmod 600' in r for r in records) == 1, records
        assert any('阻斷' in r and '查詢照常' in r for r in records), records
        # 權限閘門已警告時，不得再印出誤導性的通用「通知設定已失效」訊息
        assert not any('通知設定已失效' in r for r in records), records
        # 首查阻斷時也不得印出誤導性的「通知設定無法使用」首查通用訊息
        assert not any('通知設定無法使用' in r for r in records), records
        # 中途變寬：0600 入口放行 LINE、送出期間 chmod 0644 → Email 前再查阻斷（僅 LINE 一筆、
        # 警告只記一次）；LINE 已送達 → 冷卻照常落盤（與 config 中途失效語意一致）
        os.chmod(path, 0o600)
        calls.clear()
        records.clear()
        widen_path['path'] = path
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            run_schedule.notify_failure('機票爬蟲任務', 'detail-perm-mid-send-widened')
        widen_path.clear()
        assert len(calls) == 1 and 'api.line.me' in calls[0][0][0], calls
        assert run_schedule.load_alert_ts() > 0
        assert sum('chmod 600' in r for r in records) == 1, records
        assert any('阻斷' in r for r in records), records
        assert not any('通知設定已失效' in r for r in records), records
    finally:
        run_schedule.logger.removeHandler(handler)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        _reset_state()
        shutil.rmtree(tmp, ignore_errors=True)


def test_notify_failure_line_success_persists_cooldown():
    # LINE 送達 → 寫入冷卻狀態；冷卻期內第二次呼叫不再發送
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-line-success')
        assert run_schedule.load_alert_ts() > 0
        run_schedule.notify_failure('機票爬蟲任務', 'detail-line-success-again')
        assert len(calls) == 1
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_line_payload_capture():
    # N1：排程器 LINE 推送請求擷取：URL、Authorization 標頭、payload 'to' 與內文標記
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    captured = []
    token = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
    user_id = 'U' + '0' * 32

    def recording_post(url, *a, **k):
        captured.append((url, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = token
        fake_config.LINE_USER_ID = user_id
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        requests.post = recording_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-line-payload-marker')
        assert len(captured) == 1
        url, kwargs = captured[0]
        assert url == 'https://api.line.me/v2/bot/message/push'
        assert kwargs['headers']['Authorization'] == f'Bearer {token}'
        assert kwargs['json']['to'] == user_id
        assert 'detail-line-payload-marker' in kwargs['json']['messages'][0]['text']
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_delivery_failure_not_persisted():
    # LINE 回 500 → 不寫入冷卻狀態；下次呼叫仍會重試（post 總共被呼叫兩次）
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(500, {'ok': False}, 'server error')

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-delivery-failure')
        assert run_schedule.load_alert_ts() == 0.0
        run_schedule.notify_failure('機票爬蟲任務', 'detail-delivery-failure-again')
        assert len(calls) == 2
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_http_error_bodies_not_persisted_to_log():
    # P2：排程器 notify_failure 明確使用 status 模式——LINE 500／Telegram 400
    # 的未知回應原文（canary）不得出現在 log records、stderr 或 LOG_PATH 檔內容；
    # 只保留 HTTP 狀態碼；失敗不寫冷卻、第二次仍重試，翻成 200 ok 後寫冷卻。
    import contextlib
    import io
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    real_post = requests.post
    real_send = run_schedule.notification_util.send_notification
    calls = []
    seen_detail = []
    state = {'ok': False}
    line_canary = 'UNKNOWN_SCHED_LINE_FRAGMENT_8e21'
    tg_canary = 'UNKNOWN_SCHED_TG_FRAGMENT_4f90'

    def fake_post(url, *a, **k):
        calls.append(url)
        if state['ok']:
            return _Resp(200, {'ok': True})
        if 'api.line.me' in url:
            return _Resp(500, {'ok': False}, f'server rejected {line_canary} end')
        return _Resp(
            400,
            {'ok': False, 'description': f'bad request {tg_canary} end'},
            text=f'raw gateway text {tg_canary} end',
        )

    def capturing_send(*a, **k):
        seen_detail.append(k.get('http_error_detail'))
        return real_send(*a, **k)

    records, handler, saved_level = _start_log_capture()
    err_buf = io.StringIO()
    try:
        _set_both_notify_channels()
        fake_config.GMAIL_USER = ''
        fake_config.GMAIL_PASSWORD = ''
        fake_config.TO_EMAIL = ''
        requests.post = fake_post
        run_schedule.notification_util.send_notification = capturing_send
        with contextlib.redirect_stderr(err_buf):
            run_schedule.notify_failure('機票爬蟲任務', 'detail-http-bodies-not-persisted')
        assert run_schedule.load_alert_ts() == 0.0
        assert len(calls) == 2
        assert seen_detail == ['status']
        joined_records = '\n'.join(records)
        assert '通知 adapter event: channel=line outcome=failed level=error reason=http_error HTTP 500' in records
        assert '通知 adapter event: channel=telegram outcome=failed level=error reason=http_error HTTP 400' in records
        assert line_canary not in joined_records
        assert tg_canary not in joined_records
        assert line_canary not in err_buf.getvalue()
        assert tg_canary not in err_buf.getvalue()
        # flush 後直接讀 LOG_PATH 檔內容：canary 不得落盤（舊 masked 路徑會寫入）
        for _handler in list(run_schedule.logger.handlers):
            _flush = getattr(_handler, 'flush', None)
            if callable(_flush):
                _flush()
        with open(run_schedule.LOG_PATH, 'r', encoding='utf-8', errors='replace') as f:
            log_contents = f.read()
        assert line_canary not in log_contents
        assert tg_canary not in log_contents
        # 第二次呼叫仍重試（共 4 筆 POST）且不寫冷卻
        with contextlib.redirect_stderr(err_buf):
            run_schedule.notify_failure('機票爬蟲任務', 'detail-http-bodies-not-persisted-again')
        assert len(calls) == 4
        assert run_schedule.load_alert_ts() == 0.0
        assert seen_detail == ['status', 'status']
        # 翻成 200 ok → 至少一個管道送達 → 冷卻落盤
        state['ok'] = True
        with contextlib.redirect_stderr(err_buf):
            run_schedule.notify_failure('機票爬蟲任務', 'detail-http-bodies-flipped-ok')
        assert run_schedule.load_alert_ts() > 0
        assert len(calls) == 6
        assert all(detail == 'status' for detail in seen_detail)
        assert line_canary not in err_buf.getvalue()
        assert tg_canary not in err_buf.getvalue()
    finally:
        run_schedule.notification_util.send_notification = real_send
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _stop_log_capture(handler, saved_level)
        _reset_state()


def test_notify_failure_placeholder_channel_skipped():
    # 佔位符 token／user（YOUR_ 開頭）→ 略過且不打網路；TELEGRAM_* 清空
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    bomb_called = []

    def bomb(*a, **k):
        bomb_called.append(True)
        raise AssertionError('requests.post 不應被呼叫')

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'YOUR_LINE_TOKEN'
        fake_config.LINE_USER_ID = 'YOUR_LINE_USER_ID'
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        requests.post = bomb
        run_schedule.notify_failure('機票爬蟲任務', 'detail-placeholder')
        assert not bomb_called
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_config_unavailable_does_not_log_provider_error_class():
    # config 不可用時保留診斷事件，但不記 provider 例外類別名。
    _reset_state()
    real_send = run_schedule.notification_util.send_notification
    records, handler, saved_level = _start_log_capture()
    seen_detail = []
    try:
        def fake_send(provider, text, subject=None, message_sink=None, send_gate=None,
                      http_error_detail=None, event_sink=None):
            seen_detail.append(http_error_detail)
            result = run_schedule.notification_util.NotificationResult()
            result.config_unavailable = True
            result.provider_error_types = ['SystemExit']
            return result

        run_schedule.notification_util.send_notification = fake_send
        run_schedule.notify_failure('機票爬蟲任務', 'detail-provider-system-exit')
    finally:
        run_schedule.notification_util.send_notification = real_send
        _stop_log_capture(handler, saved_level)
        _reset_state()
    assert seen_detail == ['status'], seen_detail
    assert len(records) == 1, records
    assert '無法讀取 config.py' in records[0]
    assert 'SystemExit' not in records[0]


def test_notify_failure_provider_detail_class_name_newline_flattened():
    # provider 類別名含換行也不會進入 scheduler log。
    _reset_state()
    real_send = run_schedule.notification_util.send_notification
    records, handler, saved_level = _start_log_capture()
    seen_detail = []
    try:
        def fake_send(provider, text, subject=None, message_sink=None, send_gate=None,
                      http_error_detail=None, event_sink=None):
            seen_detail.append(http_error_detail)
            result = run_schedule.notification_util.NotificationResult()
            result.config_unavailable = True
            result.provider_error_types = ['Evil\nInjected']
            return result

        run_schedule.notification_util.send_notification = fake_send
        run_schedule.notify_failure('機票爬蟲任務', 'detail-provider-evil-class')
    finally:
        run_schedule.notification_util.send_notification = real_send
        _stop_log_capture(handler, saved_level)
        _reset_state()
    assert seen_detail == ['status'], seen_detail
    assert len(records) == 1, records
    assert '無法讀取 config.py' in records[0]
    assert 'Evil' not in records[0] and 'Injected' not in records[0]


def test_notify_failure_provider_system_exit_logs_fixed_event_once():
    # 真實 provider 中途 SystemExit：排程器只記一筆固定 config event，不重播 adapter text。
    _reset_state()
    real_send = run_schedule.notification_util.send_notification
    real_post = requests.post
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    cfg = fake_config
    seq = [cfg]
    records, handler, saved_level = _start_log_capture()

    def provider():
        if seq:
            return seq.pop(0)
        raise SystemExit('boom must not leak')

    seen_detail = []

    def send_with_provider(cfg_provider, text, subject=None, message_sink=None, send_gate=None,
                           http_error_detail=None, event_sink=None):
        seen_detail.append(http_error_detail)
        return real_send(provider, text, subject, message_sink=message_sink, send_gate=send_gate,
                         http_error_detail=http_error_detail, event_sink=event_sink)

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = lambda *a, **k: _Resp(200, {'ok': True})
        run_schedule.notification_util.send_notification = send_with_provider
        run_schedule.notify_failure('機票爬蟲任務', 'detail-provider-system-exit')
    finally:
        run_schedule.notification_util.send_notification = real_send
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _stop_log_capture(handler, saved_level)
        _reset_state()
    assert seen_detail == ['status'], seen_detail
    config_events = [r for r in records if 'channel=config' in r]
    assert len(config_events) == 1, records
    assert 'SystemExit' not in '\n'.join(records)
    assert 'boom must not leak' not in '\n'.join(records)


def test_notify_failure_sanitizes_and_truncates_detail():
    # 通知內容不得含 config 密碼原值；長度 ≤ 1500
    _reset_state()
    gmail_value = 'FAKE_GMAIL_PASSWORD_VALUE_FOR_TESTS_12345678901234567890'
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_PASSWORD'))
    real_post = requests.post
    recorded = []

    def recording_post(*a, **k):
        recorded.append(k.get('json'))
        return _Resp(200, {'ok': True})

    detail = "Traceback...\nGMAIL_PASSWORD = 'FAKE_GMAIL_PASSWORD_VALUE_FOR_TESTS_12345678901234567890'\n" + 'y' * 5000
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.GMAIL_PASSWORD = gmail_value
        requests.post = recording_post
        run_schedule.notify_failure('機票爬蟲任務', detail)
        assert len(recorded) == 1
        payload = recorded[0]
        text = payload['messages'][0]['text']
        assert 'FAKE_GMAIL_PASSWORD_VALUE_FOR_TESTS_12345678901234567890' not in text
        assert '***' in text
        assert len(text) <= 1500
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_run_script_success_and_failure():
    import logging
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    calls = []
    run_calls = []
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture(level=logging.INFO)
    logger = run_schedule.logger
    saved_level = logger.level

    def recorder(*a, **k):
        calls.append(a)

    try:
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        run_schedule.notify_failure = recorder

        class StubOk:
            returncode = 0
            stdout = 'line1\nline2'
            stderr = ''

        def ok_stub(*a, **k):
            run_calls.append((a, k))
            return StubOk()

        run_schedule.subprocess.run = ok_stub
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert calls == []
        # subprocess.run 實際 kwargs：timeout 須為本輪經 _resolve_job_timeout_seconds 以快照逐輪重算的值
        # （本測假 config 下重算值與啟動常數 JOB_TIMEOUT_SECONDS 同為 600），路徑須為絕對 scraper 路徑
        assert run_calls[-1][1].get('timeout') == run_schedule.JOB_TIMEOUT_SECONDS
        script_arg = run_calls[-1][0][0][1]
        assert script_arg == run_schedule.SCRAPER_PATH
        assert os.path.isabs(script_arg) and script_arg.endswith('scraper.py')

        records.clear()

        class StubFail:
            returncode = 1
            stdout = '\n'.join(f'line{i:02d}' for i in range(1, 26))  # line01..line25
            stderr = 'err1\nerr2\nGMAIL_PASSWORD=FAKE_SECRET_SHOULD_BE_MASKED_123456'

        def fail_stub(*a, **k):
            run_calls.append((a, k))
            return StubFail()

        run_schedule.subprocess.run = fail_stub
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert len(calls) == 1
        assert 'exit code=1' in calls[0][1]
        # timeout 同樣逐輪重算（見上；本測假 config 下與啟動常數同為 600）
        assert run_calls[-1][1].get('timeout') == run_schedule.JOB_TIMEOUT_SECONDS
        assert run_calls[-1][0][0][1] == run_schedule.SCRAPER_PATH
        # 失敗路徑逐行記錄（L1）：表頭各成一筆、每行各成一筆，不得有單筆內嵌換行
        # 失敗 stdout 僅記最後 20 行：邊界行 line06 在尾段內、line05（倒數第 21 行）須被截掉
        assert '標準輸出（最後 20 行）:' in records
        assert '錯誤訊息（最後 20 行）:' in records
        assert any('line25' in r for r in records)
        assert any('line06' in r for r in records)
        assert all('line05' not in r for r in records)
        assert any('err1' in r for r in records)
        assert any('err2' in r for r in records)
        assert all('\n' not in r for r in records)
        # stderr 內的機密逐行脫敏後不得殘留原值
        assert all('FAKE_SECRET_SHOULD_BE_MASKED_123456' not in r for r in records)
        assert any('***' in r for r in records)
        # 通知 detail 同樣只含尾段 20 行（stub recorder 收到的原始 detail）
        detail = calls[0][1]
        assert 'line06' in detail and 'line25' in detail
        assert 'line05' not in detail

        def timeout_stub(*a, **k):
            run_calls.append((a, k))
            raise subprocess.TimeoutExpired(cmd='x', timeout=600)

        run_schedule.subprocess.run = timeout_stub
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert len(calls) == 2
        assert '執行逾時' in calls[1][1]
        # timeout 同樣逐輪重算（見上；本測假 config 下與啟動常數同為 600）
        assert run_calls[-1][1].get('timeout') == run_schedule.JOB_TIMEOUT_SECONDS
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify


def test_run_script_recognizes_persistence_signal_independent_of_exit_code():
    import logging
    from unittest.mock import patch

    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    prior_safety_stop = getattr(run_schedule, '_SAFETY_STOPPED', False)
    records = []
    notifications = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture(level=logging.INFO)
    logger = run_schedule.logger
    saved_level = logger.level
    try:
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        run_schedule.notify_failure = lambda *a, **k: notifications.append((a, k))
        for returncode in (2, 3, 4, 7, 8):
            records.clear()
            notifications.clear()
            run_schedule._SAFETY_STOPPED = False
            stderr = run_schedule.STOP_REASON_PREFIX + 'cooldown_state_persist_failed'
            if returncode == 7:
                # Existing stop markers may be emitted later; they must not hide the safety signal.
                stderr += '\n' + run_schedule.STOP_REASON_PREFIX + run_schedule.STOP_REASON_RATE_LIMITED_STOP
            with patch.object(run_schedule.subprocess, 'run', return_value=type('Result', (), {
                    'returncode': returncode,
                    'stdout': '',
                    'stderr': stderr,
            })()):
                run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')

            assert run_schedule._SAFETY_STOPPED is True, returncode
            assert sum('須人工介入' in record for record in records) == 1, returncode
            expected_notifications = 0 if returncode == run_schedule.EXIT_TOTAL_FAILURE_ALERTED else 1
            assert len(notifications) == expected_notifications, returncode
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify
        run_schedule._SAFETY_STOPPED = prior_safety_stop


def test_run_script_timeout_persistence_signal_handles_bytes_and_text_without_logging_stderr():
    import logging
    from unittest.mock import patch

    real_notify = run_schedule.notify_failure
    prior_safety_stop = getattr(run_schedule, '_SAFETY_STOPPED', False)
    records = []
    notifications = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture(level=logging.INFO)
    logger = run_schedule.logger
    saved_level = logger.level
    raw_output = 'secret child output'
    signal = run_schedule.STOP_REASON_PREFIX + run_schedule.STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED
    try:
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        run_schedule.notify_failure = lambda *a, **k: notifications.append((a, k))
        for stderr in (f'{raw_output}\n{signal}', f'{raw_output}\n{signal}'.encode('utf-8')):
            records.clear()
            notifications.clear()
            run_schedule._SAFETY_STOPPED = False
            timeout = subprocess.TimeoutExpired(cmd='scraper', timeout=10, stderr=stderr)
            with patch.object(run_schedule.subprocess, 'run', side_effect=timeout):
                run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務', timeout_seconds=10)

            assert run_schedule._SAFETY_STOPPED is True
            assert sum('須人工介入' in record for record in records) == 1
            assert any('執行逾時' in record for record in records)
            assert raw_output not in '\n'.join(records)
            assert notifications == [(('任務', '執行逾時（超過 10 秒）已強制終止'), {})]
    finally:
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        run_schedule.notify_failure = real_notify
        run_schedule._SAFETY_STOPPED = prior_safety_stop


def test_main_skips_scheduled_registration_when_startup_sets_safety_stop():
    from unittest.mock import patch

    prior_safety_stop = getattr(run_schedule, '_SAFETY_STOPPED', False)
    prior_state_path = run_schedule.STATE_PATH
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_jobs = list(run_schedule.schedule.jobs)
    state_path = os.path.join(_TMPDIR, 'cooldown-safety-startup.json')
    result = type('Result', (), {
        'returncode': 3,
        'stdout': '',
        'stderr': run_schedule.STOP_REASON_PREFIX + 'cooldown_state_persist_failed',
    })()
    try:
        run_schedule._SAFETY_STOPPED = False
        run_schedule._RUN_LOCK_FD = None
        run_schedule.STATE_PATH = state_path
        run_schedule.schedule.jobs[:] = []
        with patch.object(run_schedule.subprocess, 'run', return_value=result), \
                patch.object(run_schedule.schedule, 'every', side_effect=AssertionError('must not register')) as every:
            code = run_schedule.main()

        assert code == 0
        every.assert_not_called()
        assert run_schedule._SAFETY_STOPPED is True
    finally:
        run_schedule.schedule.jobs[:] = real_jobs
        run_schedule.STATE_PATH = prior_state_path
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._SAFETY_STOPPED = prior_safety_stop


def test_main_skips_scheduled_registration_after_startup_timeout_signal():
    from unittest.mock import patch

    prior_safety_stop = getattr(run_schedule, '_SAFETY_STOPPED', False)
    prior_state_path = run_schedule.STATE_PATH
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_jobs = list(run_schedule.schedule.jobs)
    real_notify = run_schedule.notify_failure
    state_path = os.path.join(_TMPDIR, 'cooldown-safety-startup-timeout.json')
    child_calls = []
    signal = run_schedule.STOP_REASON_PREFIX + run_schedule.STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED

    def timeout_child(*_a, **_k):
        child_calls.append(True)
        raise subprocess.TimeoutExpired(cmd='scraper', timeout=10, stderr=signal.encode('utf-8'))

    try:
        run_schedule._SAFETY_STOPPED = False
        run_schedule._RUN_LOCK_FD = None
        run_schedule.STATE_PATH = state_path
        run_schedule.schedule.jobs[:] = []
        run_schedule.notify_failure = lambda *_a, **_k: None
        with patch.object(run_schedule.subprocess, 'run', side_effect=timeout_child), \
                patch.object(run_schedule.schedule, 'every', side_effect=AssertionError('must not register')) as every:
            code = run_schedule.main()

        assert code == 0
        every.assert_not_called()
        assert child_calls == [True]
        assert run_schedule._SAFETY_STOPPED is True
    finally:
        run_schedule.schedule.jobs[:] = real_jobs
        run_schedule.STATE_PATH = prior_state_path
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule.notify_failure = real_notify
        run_schedule._SAFETY_STOPPED = prior_safety_stop


def test_main_stops_loop_after_later_scheduled_persistence_signal():
    from unittest.mock import patch

    prior_safety_stop = getattr(run_schedule, '_SAFETY_STOPPED', False)
    prior_state_path = run_schedule.STATE_PATH
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_jobs = list(run_schedule.schedule.jobs)
    real_sleep = run_schedule.time.sleep
    real_run_pending = run_schedule.schedule.run_pending
    state_path = os.path.join(_TMPDIR, 'cooldown-safety-later.json')
    pending_calls = []
    child_calls = []
    child_results = [
        type('StartupResult', (), {'returncode': 0, 'stdout': '', 'stderr': ''})(),
        type('SafetyResult', (), {
            'returncode': 8,
            'stdout': '',
            'stderr': run_schedule.STOP_REASON_PREFIX + 'cooldown_state_persist_failed',
        })(),
    ]

    def run_child(*_a, **_k):
        child_calls.append(True)
        return child_results.pop(0)

    def run_pending_once_then_interrupt():
        pending_calls.append(True)
        if len(pending_calls) == 1:
            run_schedule.schedule.jobs[0].job_func()
            return
        raise KeyboardInterrupt

    try:
        run_schedule._SAFETY_STOPPED = False
        run_schedule._RUN_LOCK_FD = None
        run_schedule.STATE_PATH = state_path
        run_schedule.schedule.jobs[:] = []
        run_schedule.time.sleep = lambda _seconds: None
        run_schedule.schedule.run_pending = run_pending_once_then_interrupt
        with patch.object(run_schedule.subprocess, 'run', side_effect=run_child):
            try:
                code = run_schedule.main()
            except SystemExit as exc:
                code = exc.code

        assert code == 0
        assert len(pending_calls) == 1
        assert len(child_calls) == 2  # startup + the one scheduled run; no later scraper subprocess
    finally:
        run_schedule.schedule.jobs[:] = real_jobs
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.STATE_PATH = prior_state_path
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._SAFETY_STOPPED = prior_safety_stop


def test_main_stops_after_later_scheduled_timeout_signal_without_another_scraper_run():
    from unittest.mock import patch

    prior_safety_stop = getattr(run_schedule, '_SAFETY_STOPPED', False)
    prior_state_path = run_schedule.STATE_PATH
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_jobs = list(run_schedule.schedule.jobs)
    real_sleep = run_schedule.time.sleep
    real_run_pending = run_schedule.schedule.run_pending
    real_notify = run_schedule.notify_failure
    state_path = os.path.join(_TMPDIR, 'cooldown-safety-later-timeout.json')
    pending_calls = []
    child_calls = []
    signal = run_schedule.STOP_REASON_PREFIX + run_schedule.STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED

    def run_child(*_a, **_k):
        child_calls.append(True)
        if len(child_calls) == 1:
            return type('StartupResult', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()
        if len(child_calls) == 2:
            raise subprocess.TimeoutExpired(cmd='scraper', timeout=10, stderr=f'{signal}\n'.encode('utf-8'))
        return type('UnexpectedResult', (), {'returncode': 0, 'stdout': '', 'stderr': ''})()

    def run_pending_twice_if_not_stopped():
        pending_calls.append(True)
        run_schedule.schedule.jobs[0].job_func()
        if len(pending_calls) == 2:
            raise KeyboardInterrupt

    try:
        run_schedule._SAFETY_STOPPED = False
        run_schedule._RUN_LOCK_FD = None
        run_schedule.STATE_PATH = state_path
        run_schedule.schedule.jobs[:] = []
        run_schedule.time.sleep = lambda _seconds: None
        run_schedule.schedule.run_pending = run_pending_twice_if_not_stopped
        run_schedule.notify_failure = lambda *_a, **_k: None
        with patch.object(run_schedule.subprocess, 'run', side_effect=run_child):
            try:
                code = run_schedule.main()
            except SystemExit as exc:
                code = exc.code

        assert code == 0
        assert len(pending_calls) == 1
        assert len(child_calls) == 2
        assert run_schedule._SAFETY_STOPPED is True
    finally:
        run_schedule.schedule.jobs[:] = real_jobs
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.STATE_PATH = prior_state_path
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule.notify_failure = real_notify
        run_schedule._SAFETY_STOPPED = prior_safety_stop


def test_stable_legacy_permissions_allow_query_log_but_block_notification():
    from pathlib import Path
    import sanitize_util
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, 'config.py')
        path.write_text('TARGET_PRICE = 4000')
        path.chmod(0o644)
        key = sanitize_util._stat_key(str(path))
        result = subprocess.CompletedProcess([], 0, 'fare 3999', 'permission warning')
        with patch.object(sanitize_util, '_config_ok_key', key), \
                patch.object(sanitize_util, '_config_file_key', return_value=key), \
                patch.object(sanitize_util, '_module_origin', return_value=str(path)), \
                patch.object(subprocess, 'run', return_value=result), \
                patch.object(run_schedule, 'logger') as log:
            assert sanitize_util.config_permission_blocked(key)[0]
            run_schedule.run_script('script', 'test', 600, expected_version=key)
            log.info.assert_any_call('  fare 3999')
            log.warning.assert_any_call('  permission warning')


def test_job_does_not_forward_failure_to_replaced_config():
    import sanitize_util
    from pathlib import Path
    from unittest.mock import patch

    for failure in ('exit', 'timeout', 'system', 'wrapper'):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'config.json')

            def replace_config(recipient):
                new = path.with_suffix('.new')
                new.write_text(json.dumps(dict(
                    FROM_CITY='TPE', TO_CITY='NRT', START_DATE=FUTURE, END_DATE=FUTURE,
                    TARGET_PRICE=4000, LINE_CHANNEL_ACCESS_TOKEN='offline',
                    LINE_USER_ID='U' + recipient * 32)))
                new.chmod(0o600)
                new.replace(path)

            def changed(*args, **kwargs):
                replace_config('2')
                if failure == 'exit':
                    return subprocess.CompletedProcess([], 4, 'previous itinerary', '')
                if failure == 'timeout':
                    raise subprocess.TimeoutExpired('scraper', 600)
                raise OSError()

            replace_config('1')
            target = run_schedule if failure == 'wrapper' else subprocess
            with patch.object(sanitize_util, '_json_path', str(path)), \
                    patch.object(sanitize_util, '_json_snapshot', (None, None)), \
                    patch.object(sanitize_util, '_last_good_config_module', None), \
                    patch.object(run_schedule, 'STATE_PATH', str(Path(tmp, 'state.json'))), \
                    patch.object(run_schedule, '_LAST_GOOD_JOB_TIMEOUT_SECONDS', 600), \
                    patch.object(target, 'run_script' if failure == 'wrapper' else 'run',
                                 side_effect=changed) as child, \
                    patch.object(run_schedule.notification_util, '_http_post', return_value=_Resp()) as post:
                run_schedule.job()
                child.assert_called_once()
                post.assert_not_called()
                assert run_schedule.load_alert_ts() == 0


def test_child_rejects_config_changed_before_scraper_startup():
    import sanitize_util
    import scraper
    from pathlib import Path
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp, 'config.json')
        settings = dict(FROM_CITY='TPE', TO_CITY='NRT', START_DATE=FUTURE, END_DATE=FUTURE,
                        TARGET_PRICE=4000)
        path.write_text(json.dumps(settings))
        path.chmod(0o600)
        with patch.object(sanitize_util, '_json_path', str(path)), \
                patch.object(sanitize_util, '_json_snapshot', (None, None)), \
                patch.object(sanitize_util, '_last_good_config_module', None), \
                patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, '', '')) as run:
            run_schedule.run_script(run_schedule.SCRAPER_PATH, 'test', timeout_seconds=600)
            path.write_text(json.dumps(settings | dict(TO_CITY='LAX')))
            with patch.dict(os.environ, run.call_args.kwargs['env']), \
                    patch.object(scraper, '_acquire_run_lock', return_value=(None, 6)) as lock:
                assert scraper.main() == scraper.EXIT_CONFIG_ERROR
                lock.assert_not_called()


def test_explicit_expected_version_still_resolves_default_timeout():
    from unittest.mock import patch

    result = subprocess.CompletedProcess([], 0, '', '')
    with patch.object(run_schedule.sanitize_util, 'config_source_changed', return_value=False), \
            patch.object(run_schedule.sanitize_util, 'config_version_blocked', return_value=(False, None)), \
            patch.object(run_schedule, '_resolve_job_timeout_seconds', return_value=731) as resolve, \
            patch.object(subprocess, 'run', return_value=result) as child:
        run_schedule.run_script(run_schedule.SCRAPER_PATH, 'test', expected_version=(1,))
        resolve.assert_called_once_with()
        assert child.call_args.kwargs['timeout'] == 731


def test_real_child_timeout_uses_explicit_timeout_before_default():
    from pathlib import Path
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as tmp:
        child_script = Path(tmp, 'slow_child.py')
        child_script.write_text('import time\ntime.sleep(30)\n', encoding='utf-8')
        real_run = subprocess.run
        passed_timeouts = []
        expired_count = 0

        def run_and_record_timeout(*args, **kwargs):
            nonlocal expired_count
            passed_timeouts.append(kwargs['timeout'])
            try:
                return real_run(*args, **kwargs)
            except subprocess.TimeoutExpired:
                expired_count += 1
                raise

        with patch.object(run_schedule.sanitize_util, 'config_source_changed', return_value=False), \
                patch.object(run_schedule, '_resolve_job_timeout_seconds', return_value=1.5) as resolve, \
                patch.object(run_schedule, '_notify_job_failure'), \
                patch.object(subprocess, 'run', side_effect=run_and_record_timeout):
            run_schedule.run_script(str(child_script), 'explicit timeout', timeout_seconds=0.75,
                                    expected_version=(1,))
            run_schedule.run_script(str(child_script), 'default timeout', expected_version=(1,))

        assert passed_timeouts == [0.75, 1.5], passed_timeouts
        assert expired_count == 2, expired_count
        resolve.assert_called_once_with()


def test_run_script_sets_notify_detail_downgrade_env():
    # FIX3：run_script 啟動 scraper 子程序時環境須含通知降級變數='status'
    # （子程序 stdout 會經脫敏寫入 schedule_log.log），且父行程既有環境變數
    # 須併入傳遞、不得整包取代。沿用 test_run_script_success_and_failure 的
    # fake subprocess.run 模式擷取 kwargs。
    real_run = run_schedule.subprocess.run
    run_calls = []
    preserve_key = 'EZTRAVEL_TEST_PRESERVE_SENTINEL_7c3e'
    prev_preserve = os.environ.get(preserve_key)
    _env_missing = object()
    prev_detail = os.environ.get(run_schedule.NOTIFY_HTTP_DETAIL_ENV_VAR, _env_missing)

    class StubOk:
        returncode = 0
        stdout = 'ok-line'
        stderr = ''

    def ok_stub(*a, **k):
        run_calls.append((a, k))
        return StubOk()

    try:
        os.environ[preserve_key] = 'keep-me'
        # 父行程若已有同名變數為其他值，子程序仍須被覆寫為 'status'
        os.environ[run_schedule.NOTIFY_HTTP_DETAIL_ENV_VAR] = 'masked_body'
        run_schedule.subprocess.run = ok_stub
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert len(run_calls) == 1
        child_env = run_calls[-1][1].get('env')
        assert isinstance(child_env, dict), run_calls[-1][1]
        assert child_env.get(run_schedule.NOTIFY_HTTP_DETAIL_ENV_VAR) == 'status'
        assert child_env.get('PYTHONIOENCODING') == 'utf-8'
        assert child_env.get(preserve_key) == 'keep-me'
        assert run_calls[-1][0][0][1] == run_schedule.SCRAPER_PATH
    finally:
        run_schedule.subprocess.run = real_run
        if prev_preserve is None:
            os.environ.pop(preserve_key, None)
        else:
            os.environ[preserve_key] = prev_preserve
        if prev_detail is _env_missing:
            os.environ.pop(run_schedule.NOTIFY_HTTP_DETAIL_ENV_VAR, None)
        else:
            os.environ[run_schedule.NOTIFY_HTTP_DETAIL_ENV_VAR] = prev_detail


def test_alert_ts_roundtrip_and_merge():
    real_state_path = run_schedule.STATE_PATH
    tmp_state = os.path.join(_TMPDIR, 'roundtrip_state.json')
    try:
        run_schedule.STATE_PATH = tmp_state
        # 非 dict 內容 → load_alert_ts() 回 0.0
        with open(tmp_state, 'w', encoding='utf-8') as f:
            f.write('"x"')
        assert run_schedule.load_alert_ts() == 0.0
        # save → load 往返
        run_schedule.save_alert_ts(111.0)
        assert abs(run_schedule.load_alert_ts() - 111.0) < 1e-6
        # 既有欄位需保留，僅更新 scheduler_last_failure_alert
        with open(tmp_state, 'w', encoding='utf-8') as f:
            json.dump({'other': 42, 'scheduler_last_failure_alert': 111.0}, f)
        run_schedule.save_alert_ts(222.0)
        with open(tmp_state, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['other'] == 42
        assert merged['scheduler_last_failure_alert'] == 222.0
    finally:
        run_schedule.STATE_PATH = real_state_path
        try:
            os.remove(tmp_state)
        except OSError:
            pass


def test_log_file_created_0600():
    # 模組 import 時即建立 log 並 chmod 0600
    log_path = os.environ.get('SCHEDULER_LOG_PATH')
    assert log_path and os.path.exists(log_path)
    assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600


def test_job_timeout_derived_from_config():
    # JOB_TIMEOUT_SECONDS 由 config 的日期範圍推導：天數 × 有效來源數 ×（60 + 有效 delay）+ 300 + ceil(天數/20)×per_batch + per_batch，下限 600（60=2×API_TIMEOUT；本測未啟用管道 per_batch=0）
    # N3：raw delay 0.0 未設 override 時有效值夾至地板 0.3（鏡像 scraper）
    saved = _save_attrs(fake_config, ('START_DATE', 'END_DATE', 'REQUEST_DELAY_SECONDS', 'RESOURCE_TYPES'))
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
        # 以單一 now 快照推導兩端日期與期望值，避免跨午夜時 import 期 FUTURE 與即時 now 落在不同日期
        now = datetime.now()
        start_date = now + timedelta(days=30)
        end_date = now + timedelta(days=30 + 61)
        fake_config.REQUEST_DELAY_SECONDS = 0.0
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.START_DATE = start_date.strftime('%Y-%m-%d')
        fake_config.END_DATE = end_date.strftime('%Y-%m-%d')
        expected_days = (end_date.date() - start_date.date()).days + 1
        expected = max(600, int(expected_days * 2 * (60 + 0.3)) + 300)
        assert run_schedule._compute_job_timeout_seconds() > 600
        assert run_schedule._compute_job_timeout_seconds() == expected
        # 1 天範圍 → 下限 600
        fake_config.END_DATE = start_date.strftime('%Y-%m-%d')
        assert run_schedule._compute_job_timeout_seconds() == 600
        # 日期無法解析 → 退回 600
        fake_config.START_DATE = 'notadate'
        assert run_schedule._compute_job_timeout_seconds() == 600
    finally:
        _restore_attrs(fake_config, saved)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_load_alert_ts_non_finite_returns_zero():
    """R2 回歸：state 檔含 Infinity 時冷卻值回退 0.0，不會永久鎖死失敗告警。"""
    try:
        os.remove(run_schedule.STATE_PATH)
    except OSError:
        pass
    with open(run_schedule.STATE_PATH, 'w', encoding='utf-8') as f:
        f.write('{"scheduler_last_failure_alert": Infinity}')
    assert run_schedule.load_alert_ts() == 0.0
    try:
        os.remove(run_schedule.STATE_PATH)
    except OSError:
        pass


def test_save_alert_ts_0600():
    run_schedule.save_alert_ts(1234567890)
    assert stat.S_IMODE(os.stat(run_schedule.STATE_PATH).st_mode) == 0o600
    try:
        os.remove(run_schedule.STATE_PATH)
    except OSError:
        pass


def _expected_timeout(days, n_rt, delay, per_batch_budget=0):
    # 期望值由 scraper.API_TIMEOUT 推導：每請求預算 2*API_TIMEOUT（connect/read 分別計時）；
    # 新公式另含 ceil(days/20) 批 notify budget + 一次健康告警 per_batch_budget（無啟用管道時為 0）
    import scraper
    return max(600, int(days * n_rt * (2 * scraper.API_TIMEOUT + delay)) + 300
               + ((days + 19) // 20) * per_batch_budget + per_batch_budget)


def test_compute_timeout_clamped_to_62_days():
    saved = _save_attrs(sys.modules['config'], ['START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS'])
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        sys.modules['config'].START_DATE = '2020-01-01'
        sys.modules['config'].END_DATE = '2027-12-31'
        sys.modules['config'].RESOURCE_TYPES = ['Ct', 'EzTravel']
        sys.modules['config'].REQUEST_DELAY_SECONDS = 0.7
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        # 62 天夾限精確值：int(62 * 2 * (60 + 0.7)) + 300 = int(7526.8) + 300 = 7826
        assert run_schedule._compute_job_timeout_seconds() == _expected_timeout(62, 2, 0.7) == 7826
    finally:
        _restore_attrs(sys.modules['config'], saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_compute_timeout_override_clamped_to_400_days():
    saved = _save_attrs(sys.modules['config'], ['START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS'])
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        sys.modules['config'].START_DATE = '2020-01-01'
        sys.modules['config'].END_DATE = '2027-12-31'
        sys.modules['config'].RESOURCE_TYPES = ['Ct', 'EzTravel']
        sys.modules['config'].REQUEST_DELAY_SECONDS = 0.7
        os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = '1'
        # 400 天夾限精確值：int(400 * 2 * (60 + 0.7)) + 300 = 48560 + 300 = 48860
        assert run_schedule._compute_job_timeout_seconds() == _expected_timeout(400, 2, 0.7) == 48860
    finally:
        _restore_attrs(sys.modules['config'], saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_compute_timeout_effective_delay_mirroring():
    # 鏡像 scraper 有效 delay：9999→60、'abc'/inf/nan/超大整數→0.7、負值→0.3 地板（未設 override）；10 天 × 2 來源
    saved = _save_attrs(sys.modules['config'], ['START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS'])
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
        sys.modules['config'].START_DATE = '2027-01-01'
        sys.modules['config'].END_DATE = '2027-01-10'  # 含首尾共 10 天
        sys.modules['config'].RESOURCE_TYPES = ['Ct', 'EzTravel']
        cases = [
            (9999, 60.0, 2700),          # int(10*2*(60+60))+300
            ('abc', 0.7, 1514),          # int(10*2*(60+0.7))+300 = int(1214.0)+300
            (float('inf'), 0.7, 1514),
            (float('nan'), 0.7, 1514),
            (10**400, 0.7, 1514),        # float() OverflowError → 0.7（與 scraper 一致）
            (-5, 0.3, 1506),             # N3 地板：int(10*2*(60+0.3))+300 = int(1206.0)+300
            (0, 0.3, 1506),
            (0.1, 0.3, 1506),
        ]
        for raw_delay, effective_delay, exact in cases:
            sys.modules['config'].REQUEST_DELAY_SECONDS = raw_delay
            assert run_schedule._compute_job_timeout_seconds() == _expected_timeout(10, 2, effective_delay) == exact, repr(raw_delay)
    finally:
        _restore_attrs(sys.modules['config'], saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_compute_timeout_delay_floor_03_and_override():
    # N3 鏡像：逾時推導讀 REQUEST_DELAY_SECONDS 時套同一 0.3 地板；
    # EZTRAVEL_ALLOW_SHORT_DELAY 精確 '1' 時維持原 0 下限，非 '1' 不啟用
    saved = _save_attrs(sys.modules['config'], ['START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS'])
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        cfg = sys.modules['config']
        cfg.START_DATE = '2027-01-01'
        cfg.END_DATE = '2027-01-10'  # 10 天
        cfg.RESOURCE_TYPES = ['Ct', 'EzTravel']
        cfg.REQUEST_DELAY_SECONDS = 0
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
        assert run_schedule._compute_job_timeout_seconds() == _expected_timeout(10, 2, 0.3) == 1506
        os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = 'true'
        assert run_schedule._compute_job_timeout_seconds() == 1506
        os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = '1'
        assert run_schedule._compute_job_timeout_seconds() == _expected_timeout(10, 2, 0.0) == 1500
        cfg.REQUEST_DELAY_SECONDS = -5
        assert run_schedule._compute_job_timeout_seconds() == 1500
        cfg.REQUEST_DELAY_SECONDS = 0.1
        assert run_schedule._compute_job_timeout_seconds() == _expected_timeout(10, 2, 0.1) == 1502
    finally:
        _restore_attrs(sys.modules['config'], saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_compute_timeout_delay_attr_access_error_falls_back_to_field_default():
    # P3 回歸：REQUEST_DELAY_SECONDS 屬性讀取本身拋 TypeError/ValueError/OverflowError 時，
    # 只能讓 delay 回退 0.7（欄位級），不得使整個 timeout 推導退回 600（與 base/scraper 一致）。
    # 62 天、2 來源、預設 delay 0.7、無通知管道 → 7826。
    class _BadDelayConfigBase:
        START_DATE = '2020-01-01'
        END_DATE = '2027-12-31'  # 夾限 62 天
        RESOURCE_TYPES = ['Ct', 'EzTravel']

    class _BadDelayTypeError(_BadDelayConfigBase):
        def __getattr__(self, name):
            if name == 'REQUEST_DELAY_SECONDS':
                raise TypeError('boom-delay-attr')
            raise AttributeError(name)

    class _BadDelayValueError(_BadDelayConfigBase):
        def __getattr__(self, name):
            if name == 'REQUEST_DELAY_SECONDS':
                raise ValueError('boom-delay-attr')
            raise AttributeError(name)

    class _BadDelayOverflowError(_BadDelayConfigBase):
        def __getattr__(self, name):
            if name == 'REQUEST_DELAY_SECONDS':
                raise OverflowError('boom-delay-attr')
            raise AttributeError(name)

    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    old_config = sys.modules.get('config')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
        for cfg in (_BadDelayTypeError(), _BadDelayValueError(), _BadDelayOverflowError()):
            sys.modules['config'] = cfg
            assert run_schedule._compute_job_timeout_seconds() == 7826, type(cfg).__name__
    finally:
        if old_config is not None:
            sys.modules['config'] = old_config
        else:
            sys.modules.pop('config', None)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_compute_timeout_resource_types_effective_count():
    # 鏡像 scraper 有效來源數：非清單／無合法項目 → 2；合法項目 strip＋^[A-Za-z]+$＋保序去重
    # N3：raw delay 0.0 未設 override 時有效 delay 為地板 0.3（故基線由 60 改 60.3 計算）
    saved = _save_attrs(sys.modules['config'], ['START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS'])
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
        cfg = sys.modules['config']
        cfg.REQUEST_DELAY_SECONDS = 0.0
        cfg.START_DATE = '2027-01-01'
        cases = [
            ('notalist', 2, 10, 1506),       # 非 list/tuple → 預設 2：int(10*2*60.3)+300
            ([123, None], 2, 10, 1506),      # 無合法字串項目 → 預設 2
            ([], 2, 10, 1506),               # 空清單 → 預設 2
            (['Ct', 'EzTravel', 'Ct', 'Bad1', 123, None, ' Extra ', 'Extra', ''], 3, 10, 2109),  # 去重後 Ct/EzTravel/Extra：int(10*3*60.3)+300
            ([' Ct ', 'Ct'], 1, 20, 1506),   # 只剩 Ct 一種：int(20*1*60.3)+300（若誤算 2 種應為 2712）
        ]
        for resource_types, n_rt, days, exact in cases:
            cfg.RESOURCE_TYPES = resource_types
            cfg.END_DATE = (datetime(2027, 1, 1) + timedelta(days=days - 1)).strftime('%Y-%m-%d')
            assert run_schedule._compute_job_timeout_seconds() == _expected_timeout(days, n_rt, 0.3) == exact, repr(resource_types)
    finally:
        _restore_attrs(sys.modules['config'], saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_compute_timeout_placeholder_channels_disabled():
    # Notify budget：佔位符（YOUR_/RECEIVER_）管道一律停用 → 同基線 62 天值 7826
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2020-01-01'
        fake_config.END_DATE = '2027-12-31'  # 夾限 62 天
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.REQUEST_DELAY_SECONDS = 0.7
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'YOUR_LINE_CHANNEL_ACCESS_TOKEN'
        fake_config.LINE_USER_ID = 'YOUR_LINE_USER_ID'
        fake_config.TELEGRAM_BOT_TOKEN = 'YOUR_TELEGRAM_BOT_TOKEN'
        fake_config.TELEGRAM_CHAT_ID = 'YOUR_TELEGRAM_CHAT_ID'
        fake_config.GMAIL_USER = 'YOUR_GMAIL_USER'
        fake_config.GMAIL_PASSWORD = 'YOUR_GMAIL_PASSWORD'
        fake_config.TO_EMAIL = 'RECEIVER_EMAIL'
        # int(62*2*60.7) + 300 + ceil(62/20)*0 + 0（per_batch=0）= 7526 + 300 = 7826
        assert run_schedule._compute_job_timeout_seconds() == 7826
    finally:
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_compute_timeout_line_only_notify_budget():
    # Notify budget：僅 LINE 啟用（per-batch 20）→ 62 天 = 7526 + 300 + 4*20 + 20（一次健康告警）= 7926
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2020-01-01'
        fake_config.END_DATE = '2027-12-31'  # 夾限 62 天
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.REQUEST_DELAY_SECONDS = 0.7
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        fake_config.GMAIL_USER = ''
        fake_config.GMAIL_PASSWORD = ''
        fake_config.TO_EMAIL = ''
        assert run_schedule._compute_job_timeout_seconds() == 7926
    finally:
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_compute_timeout_telegram_only_notify_budget_21d():
    # Notify budget：僅 Telegram 啟用（per-batch 20）→ 21 天 = int(21*2*60.7) + 300 + 2*20 + 20（一次健康告警）= 2549 + 300 + 40 + 20 = 2909
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2027-01-01'
        fake_config.END_DATE = '2027-01-21'  # 含首尾共 21 天
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.REQUEST_DELAY_SECONDS = 0.7
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        fake_config.GMAIL_USER = ''
        fake_config.GMAIL_PASSWORD = ''
        fake_config.TO_EMAIL = ''
        assert run_schedule._compute_job_timeout_seconds() == 2909
    finally:
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_compute_timeout_email_only_notify_budget_21d():
    # Notify budget：僅 Email 啟用（per-batch 120）→ 21 天 = 2549 + 300 + 2*120 + 120（一次健康告警）= 3209
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2027-01-01'
        fake_config.END_DATE = '2027-01-21'  # 含首尾共 21 天
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.REQUEST_DELAY_SECONDS = 0.7
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        fake_config.GMAIL_USER = 'fake-user@example.com'
        fake_config.GMAIL_PASSWORD = 'FAKE_GMAIL_PASSWORD_FOR_TESTS_1234567890'
        fake_config.TO_EMAIL = 'target-recipient@example.com'
        assert run_schedule._compute_job_timeout_seconds() == 3209
    finally:
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_compute_timeout_all_channels_notify_budget():
    # Notify budget：三管道全啟用（per-batch 20+20+120=160）
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        fake_config.GMAIL_USER = 'fake-user@example.com'
        fake_config.GMAIL_PASSWORD = 'FAKE_GMAIL_PASSWORD_FOR_TESTS_1234567890'
        fake_config.TO_EMAIL = 'target-recipient@example.com'
        # 62 天（無 override）：7526 + 300 + 4*160 + 160（一次健康告警）= 8626
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2020-01-01'
        fake_config.END_DATE = '2027-12-31'
        fake_config.REQUEST_DELAY_SECONDS = 0.7
        assert run_schedule._compute_job_timeout_seconds() == 8626
        # 400 天（override 開）：48560 + 300 + 20*160 + 160 = 52220
        os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = '1'
        assert run_schedule._compute_job_timeout_seconds() == 52220
        # 1 天 delay 0（N3 地板：未設 override 時有效延遲夾至 0.3）：int(1*2*60.3) + 300 + 1*160 + 160（一次健康告警）= 740（int 截斷後同值，超過下限 600）
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2027-01-01'
        fake_config.END_DATE = '2027-01-01'
        fake_config.REQUEST_DELAY_SECONDS = 0
        assert run_schedule._compute_job_timeout_seconds() == 740
    finally:
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_compute_timeout_partial_line_credentials_disabled():
    # Notify budget：LINE 只設定 token、未設定 user → LINE 停用（21 天基線 = 2549 + 300 + 2*0 + 0 = 2849）
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2027-01-01'
        fake_config.END_DATE = '2027-01-21'  # 含首尾共 21 天
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.REQUEST_DELAY_SECONDS = 0.7
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        fake_config.GMAIL_USER = ''
        fake_config.GMAIL_PASSWORD = ''
        fake_config.TO_EMAIL = ''
        assert run_schedule._compute_job_timeout_seconds() == 2849
    finally:
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_compute_timeout_badstr_line_token_telegram_still_counted():
    # Notify budget：LINE token 的 __str__ 拋例外 → 僅停用 LINE、不得讓整個推導退回 600；Telegram 仍計入
    # 21 天 = int(21*2*60.7) + 300 + 2*20 + 20（僅 Telegram，加一次健康告警）= 2549 + 300 + 40 + 20 = 2909
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')

    class _BadStrToken:
        def __str__(self):
            raise RuntimeError('line token str boom')

    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2027-01-01'
        fake_config.END_DATE = '2027-01-21'  # 含首尾共 21 天
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.REQUEST_DELAY_SECONDS = 0.7
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = _BadStrToken()
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        fake_config.GMAIL_USER = ''
        fake_config.GMAIL_PASSWORD = ''
        fake_config.TO_EMAIL = ''
        assert run_schedule._compute_job_timeout_seconds() == 2909
    finally:
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_load_alert_ts_future_finite_returns_zero():
    try:
        os.remove(run_schedule.STATE_PATH)
    except OSError:
        pass
    with open(run_schedule.STATE_PATH, 'w', encoding='utf-8') as f:
        f.write('{"scheduler_last_failure_alert": 4102444800}')  # 2100-01-01
    assert run_schedule.load_alert_ts() == 0.0
    try:
        os.remove(run_schedule.STATE_PATH)
    except OSError:
        pass




def test_notify_failure_raising_str_detail_does_not_throw():
    # R2: detail whose __str__ raises must not throw (never-throw contract)
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    recorded = []

    class BadStrDetail:
        def __str__(self):
            raise RuntimeError('detail str boom')

    def recording_post(*a, **k):
        recorded.append(k.get('json'))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = recording_post
        result = run_schedule.notify_failure('機票爬蟲任務', BadStrDetail())
        assert result is None
        assert len(recorded) == 1
        text = recorded[0]['messages'][0]['text']
        assert '脫敏失敗' in text
        assert len(text) <= 1500
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_main_missing_state_dir_returns_without_job():
    # state 目錄不存在時 try_acquire_lock 拋 OSError：main() 應記 log 後退出，
    # 不得拋出 traceback、不呼叫 job，且 _RUN_LOCK_FD 維持 None（賦值未完成）
    real_state_path = run_schedule.STATE_PATH
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_job = run_schedule.job
    calls = []

    def recording_job(*a, **k):
        calls.append(True)
        raise AssertionError('job 不應被呼叫')

    try:
        run_schedule._RUN_LOCK_FD = None
        missing_state = os.path.join(_TMPDIR, 'no_such_dir_for_lock_test', '.scheduler_state.json')
        assert not os.path.exists(os.path.dirname(missing_state))
        run_schedule.STATE_PATH = missing_state
        run_schedule.job = recording_job
        result = run_schedule.main()
        assert result == 1
        assert not calls
        assert run_schedule._RUN_LOCK_FD is None
    finally:
        run_schedule.job = real_job
        run_schedule.STATE_PATH = real_state_path
        run_schedule._RUN_LOCK_FD = prior_lock_fd


def test_main_reentry_guard():
    # _RUN_LOCK_FD 已持有 fd 時重入 main()：應直接退出、不呼叫 job，
    # 且不得覆寫/關閉既有的鎖 fd
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_job = run_schedule.job
    calls = []

    def recording_job(*a, **k):
        calls.append(True)
        raise AssertionError('job 不應被呼叫')

    dummy_fd = os.open(os.devnull, os.O_RDONLY)
    try:
        run_schedule._RUN_LOCK_FD = dummy_fd
        run_schedule.job = recording_job
        result = run_schedule.main()
        assert result == 1
        assert not calls
        assert run_schedule._RUN_LOCK_FD == dummy_fd
        os.fstat(dummy_fd)  # 重入出口不得誤關既有鎖 fd：dummy 仍可 fstat
    finally:
        run_schedule.job = real_job
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        os.close(dummy_fd)


def test_release_run_lock_idempotent_and_foreign_safe():
    # Stage2 A + Round2 P2-1/P2-2：_release_run_lock owner-only（fd 數值相等＋owner
    # token identity 雙防線）——foreign fd 不得改全域或關任何 fd；owner 釋放後全域
    # (fd 與 token) None 且 fd 已關；同舊值重呼 no-op 不拋；號碼可能重用的新 fd 也不得
    # 被失效舊 token 誤關。代次子案為權威：全域指向新 fd＋新 token 時，舊 token 呼叫
    # 必須 no-op（fd 仍可 fstat、全域不變），新 token 呼叫才關閉。
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    dummy_fd = os.open(os.devnull, os.O_RDONLY)
    owner_token = object()
    foreign_fd = None
    reopened_fd = None
    gen_fd = None
    try:
        run_schedule._RUN_LOCK_FD = dummy_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = owner_token
        foreign_fd = os.open(os.devnull, os.O_RDONLY)
        run_schedule._release_run_lock(foreign_fd, owner_token)
        assert run_schedule._RUN_LOCK_FD == dummy_fd
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is owner_token
        os.fstat(dummy_fd)  # dummy 未被誤關
        os.fstat(foreign_fd)  # foreign fd 本身亦未被無條件 close
        run_schedule._release_run_lock(dummy_fd, owner_token)
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        try:
            os.fstat(dummy_fd)
        except OSError:
            pass
        else:
            raise AssertionError('owner 釋放後 dummy fd 應已關閉、fstat 應拋 OSError')
        run_schedule._release_run_lock(dummy_fd, owner_token)  # 舊值重呼：no-op 不拋
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        reopened_fd = os.open(os.devnull, os.O_RDONLY)  # 號碼可能重用為 dummy_fd（不強制斷言相等）
        run_schedule._release_run_lock(dummy_fd, owner_token)  # 失效 token：不得誤關新 fd
        os.fstat(reopened_fd)
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        # 代次子案（權威）：同號碼新 owner 因 token 不同，舊 token 不得誤關
        gen_fd = os.open(os.devnull, os.O_RDONLY)
        new_token = object()
        run_schedule._RUN_LOCK_FD = gen_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = new_token
        run_schedule._release_run_lock(gen_fd, owner_token)  # 舊 token：no-op
        assert run_schedule._RUN_LOCK_FD == gen_fd
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is new_token
        os.fstat(gen_fd)  # 新 owner fd 未被舊 token 誤關
        run_schedule._release_run_lock(gen_fd, new_token)  # 新 token：正常釋放並關閉
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        try:
            os.fstat(gen_fd)
        except OSError:
            pass
        else:
            raise AssertionError('新 token 釋放後 gen fd 應已關閉、fstat 應拋 OSError')
    finally:
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_token
        for _fd in (reopened_fd, foreign_fd, dummy_fd, gen_fd):
            if _fd is not None:
                try:
                    os.close(_fd)
                except OSError:
                    pass  # dummy／gen 已由 _release_run_lock 關閉時吞掉


def test_notify_failure_telegram_invalid_token_skipped():
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = 'abc'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-tg-invalid')
        assert calls == []
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_line_token_with_space_skipped():
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE LINE TOKEN WITH SPACE'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-line-space')
        assert calls == []
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_posts_disable_redirects():
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    captured = []

    def recording_post(url, *a, **k):
        captured.append((url, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = recording_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-redirects')
        assert len(captured) == 2
        assert all(k.get('allow_redirects') is False for _, k in captured)
        assert run_schedule.load_alert_ts() > 0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_line_token_non_ascii_skipped():
    # L2：LINE token 含零寬字元（U+200B）→ 略過，不得嘗試 post（與 scraper.py 對稱）
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE\u200bTOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-line-non-ascii')
        assert calls == []
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_job_generic_subprocess_exception_notifies_failure():
    # subprocess.run 拋出非 TimeoutExpired 例外：job() 不得拋出，且走失敗通知路徑（僅類別名，無原始訊息）
    _reset_state()
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    real_run = run_schedule.subprocess.run
    real_post = requests.post
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    payloads = []
    post_status = [500]

    def boom(*a, **k):
        raise RuntimeError('FAKE_SECRET_SHOULD_NOT_LEAK')

    def fake_post(*a, **k):
        payloads.append(k.get('json'))
        return _Resp(post_status[0], {'ok': post_status[0] == 200})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        run_schedule.subprocess.run = boom
        requests.post = fake_post
        # 通知送達失敗（HTTP 500）→ 不得持久化冷卻
        run_schedule.job()
        assert len(payloads) == 1
        text = payloads[0]['messages'][0]['text']
        assert 'RuntimeError' in text
        assert 'FAKE_SECRET_SHOULD_NOT_LEAK' not in text
        assert run_schedule.load_alert_ts() == 0.0
        # 通知送達成功 → 持久化冷卻
        _reset_state()
        post_status[0] = 200
        payloads.clear()
        run_schedule.job()
        assert len(payloads) == 1
        assert run_schedule.load_alert_ts() > 0
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        run_schedule.subprocess.run = real_run
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_job_success_stderr_tail_logged():
    # 子程序成功（rc=0）但 stderr 非空：stderr 尾行須逐行以 logger 寫入（成功路徑不得靜默丟棄）；
    # 逐行記錄讓每行尾行各自帶 logger 時間戳，子程序的換行無法偽造另一行 log 紀錄
    import logging
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    calls = []
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture(level=logging.INFO)
    logger = run_schedule.logger
    saved_level = logger.level

    class StubOk:
        returncode = 0
        stdout = 'ok line'
        stderr = (
            'warn line\n'
            'GMAIL_PASSWORD=FAKE_SECRET_SHOULD_BE_MASKED_123456\n'
            '2025-01-01 12:00:00 INFO forged-second-line\n'
            'second warn'
        )

    try:
        run_schedule.subprocess.run = lambda *a, **k: StubOk()
        run_schedule.notify_failure = lambda *a, **k: calls.append((a, k))
        logger.setLevel(logging.INFO)
        logger.addHandler(handler)
        run_schedule.job()
        text = '\n'.join(records)
        assert 'ok line' in text
        # 每一尾行各有一筆獨立 record（含偽造時間戳行本身，僅作為該筆內容的一部分）
        assert any('warn line' in r for r in records)
        assert any('second warn' in r for r in records)
        assert any('forged-second-line' in r for r in records)
        assert 'stderr' in text
        # 機密須遮蔽（逐行脫敏後不得殘留原值）
        assert 'FAKE_SECRET_SHOULD_BE_MASKED_123456' not in text
        assert '***' in text
        # 任何單一 record 都不得內嵌換行：嵌入的偽造行無法借本行時間戳冒充另一筆紀錄
        assert all('\n' not in r for r in records)
        assert calls == []
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        logger.removeHandler(handler)
        logger.setLevel(saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify


def test_main_initial_job_failure_survives_to_loop():
    # 啟動時 job() 拋例外：main 只記 log 並繼續進入迴圈；迴圈中 KeyboardInterrupt → 優雅退出（SystemExit 0）
    saved_reschedule_state = _save_reschedule_state()  # 保存警告抑制／pending 初值，finally 精確還原
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_job = run_schedule.job
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    job_calls = []
    pending_calls = []
    sleeps = []

    def raising_job(*a, **k):
        job_calls.append(True)
        raise RuntimeError('initial job boom')

    def ki_pending(*a, **k):
        pending_calls.append(True)
        raise KeyboardInterrupt

    try:
        run_schedule._RUN_LOCK_FD = None
        run_schedule.job = raising_job
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = lambda s: sleeps.append(s)
        try:
            run_schedule.main()
            raise AssertionError('main should have exited via KeyboardInterrupt path')
        except SystemExit as e:
            assert e.code == 0
        assert job_calls == [True]
        assert pending_calls == [True]
    finally:
        _restore_reschedule_state(saved_reschedule_state)  # 還原保存的警告抑制／pending 初值，避免跨測污染
        run_schedule.job = real_job
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_loop_runtime_error_then_keyboardinterrupt():
    # 迴圈內 run_pending 拋 RuntimeError 一次：main 存活、sleep(5) 後繼續；第二次 KeyboardInterrupt → 退出
    saved_reschedule_state = _save_reschedule_state()  # 保存警告抑制／pending 初值，finally 精確還原
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_job = run_schedule.job
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    job_calls = []
    pending_calls = []
    sleeps = []

    def ok_job(*a, **k):
        job_calls.append(True)

    def flaky_pending(*a, **k):
        pending_calls.append(True)
        if len(pending_calls) == 1:
            raise RuntimeError('loop boom')
        raise KeyboardInterrupt

    try:
        run_schedule._RUN_LOCK_FD = None
        run_schedule.job = ok_job
        run_schedule.schedule.run_pending = flaky_pending
        run_schedule.time.sleep = lambda s: sleeps.append(s)
        try:
            run_schedule.main()
            raise AssertionError('main should have exited via KeyboardInterrupt path')
        except SystemExit as e:
            assert e.code == 0
        assert job_calls == [True]
        assert len(pending_calls) == 2
        assert sleeps == [5]
    finally:
        _restore_reschedule_state(saved_reschedule_state)  # 還原保存的警告抑制／pending 初值，避免跨測污染
        run_schedule.job = real_job
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_job_run_script_raise_notifies_once():
    # run_script 本身拋例外逸出至 job()：job() 不得拋出，且失敗通知恰嘗試一次、內容僅例外類別名
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    real_run_script = run_schedule.run_script
    real_notify = run_schedule.notify_failure
    calls = []

    def raising_run_script(*a, **k):
        raise RuntimeError('TOKEN_SECRET_SHOULD_NOT_LEAK_123456')

    def recorder(*a, **k):
        calls.append((a, k))

    try:
        run_schedule.run_script = raising_run_script
        run_schedule.notify_failure = recorder
        result = run_schedule.job()
        assert result is None
        assert len(calls) == 1
        detail = calls[0][0][1]
        assert 'RuntimeError' in detail
        assert '系統錯誤' in detail
        assert 'TOKEN_SECRET_SHOULD_NOT_LEAK_123456' not in detail
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        run_schedule.run_script = real_run_script
        run_schedule.notify_failure = real_notify


def test_job_notify_failure_raising_is_swallowed():
    # notify_failure 若（異常地）拋例外：_log_and_notify_system_error 須吞下，只記類別名，
    # job() 不得因而拋出，也不得重複嘗試第二次通知
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    real_run_script = run_schedule.run_script
    real_notify = run_schedule.notify_failure
    calls = []

    def raising_run_script(*a, **k):
        raise RuntimeError('run_script boom')

    def raising_notify(*a, **k):
        calls.append((a, k))
        raise RuntimeError('notify boom')

    try:
        run_schedule.run_script = raising_run_script
        run_schedule.notify_failure = raising_notify
        result = run_schedule.job()
        assert result is None
        assert len(calls) == 1
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        run_schedule.run_script = real_run_script
        run_schedule.notify_failure = real_notify


def test_secure_rotating_handler_rollover_mode_0600():
    # 以暫存路徑新建 handler（不觸碰正式 log）：建立當下即 0600，輪替後的新檔與備份檔亦為 0600
    log_path = os.path.join(_TMPDIR, 'secure_rollover.log')
    for suffix in ('', '.1', '.2'):
        try:
            os.remove(log_path + suffix)
        except OSError:
            pass
    handler = run_schedule.SecureRotatingFileHandler(log_path, maxBytes=1000, backupCount=2, encoding='utf-8')
    try:
        assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600
        handler.doRollover()
        assert stat.S_IMODE(os.stat(log_path).st_mode) == 0o600
        assert stat.S_IMODE(os.stat(log_path + '.1').st_mode) == 0o600
    finally:
        handler.close()
        for suffix in ('', '.1', '.2'):
            try:
                os.remove(log_path + suffix)
            except OSError:
                pass


def test_secure_rotating_handler_open_bad_encoding_raises_lookup_error():
    # 真實壞 encoding（不 mock fdopen）：CPython 的 io.open/os.fdopen 包裝失敗時已關閉 fd，
    # 裸 os.close(fd) 會拋 EBADF OSError 遮蔽真正的 LookupError（須如 stdlib FileHandler 直接拋 LookupError）
    log_path = os.path.join(_TMPDIR, 'secure_bad_encoding.log')
    for suffix in ('', '.1', '.2'):
        try:
            os.remove(log_path + suffix)
        except OSError:
            pass
    handler = None
    try:
        handler = run_schedule.SecureRotatingFileHandler(log_path, maxBytes=1000, backupCount=2, encoding='utf-8')
        handler.encoding = 'no-such-codec-xyz'
        opened = None
        try:
            opened = handler._open()
        except LookupError:
            pass
        except OSError as e:
            raise AssertionError(f'expected LookupError, got OSError: {e}')
        else:
            if opened is not None:
                opened.close()
            raise AssertionError('expected LookupError, but _open() succeeded')
    finally:
        if handler is not None:
            try:
                handler.close()
            except Exception:
                pass
        for suffix in ('', '.1', '.2'):
            try:
                os.remove(log_path + suffix)
            except OSError:
                pass


def test_main_initial_job_keyboard_interrupt_exits_gracefully():
    # 啟動時 job() 拋 KeyboardInterrupt：main 應比照迴圈行為優雅退出（SystemExit 0），
    # 且不得進入排程迴圈（run_pending 不得被呼叫）
    # 未做 save/restore：job 為 stub 且 KeyboardInterrupt 於註冊前退出，不寫入排程狀態
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_job = run_schedule.job
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    job_calls = []
    pending_calls = []
    sleeps = []

    def ki_job(*a, **k):
        job_calls.append(True)
        raise KeyboardInterrupt

    def recording_pending(*a, **k):
        # 僅作為防掛保險：正常路徑下不應到達（assert pending_calls 為空）；若到達則以 KI 退出避免測試迴圈掛住
        pending_calls.append(True)
        raise KeyboardInterrupt

    try:
        run_schedule._RUN_LOCK_FD = None
        run_schedule.job = ki_job
        run_schedule.schedule.run_pending = recording_pending
        run_schedule.time.sleep = lambda s: sleeps.append(s)
        try:
            run_schedule.main()
            raise AssertionError('main should have exited gracefully on initial KeyboardInterrupt')
        except SystemExit as e:
            assert e.code == 0
        assert job_calls == [True]
        assert pending_calls == []
    finally:
        run_schedule.job = real_job
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_sleep_keyboard_interrupt_exits():
    # 迴圈內 run_pending 拋 RuntimeError 後的 time.sleep(5) 等待期間被中斷：應優雅退出（SystemExit 0）
    saved_reschedule_state = _save_reschedule_state()  # 保存警告抑制／pending 初值，finally 精確還原
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_job = run_schedule.job
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    job_calls = []
    pending_calls = []
    sleeps = []

    def ok_job(*a, **k):
        job_calls.append(True)

    def flaky_pending(*a, **k):
        pending_calls.append(True)
        if len(pending_calls) == 1:
            raise RuntimeError('loop boom')
        raise KeyboardInterrupt  # 防掛保險：正常路徑下 sleep 中斷先退出，不應到達第二次

    def ki_sleep(s):
        sleeps.append(s)
        raise KeyboardInterrupt

    try:
        run_schedule._RUN_LOCK_FD = None
        run_schedule.job = ok_job
        run_schedule.schedule.run_pending = flaky_pending
        run_schedule.time.sleep = ki_sleep
        try:
            run_schedule.main()
            raise AssertionError('main should have exited gracefully on sleep KeyboardInterrupt')
        except SystemExit as e:
            assert e.code == 0
        assert job_calls == [True]
        assert pending_calls == [True]
        assert sleeps == [5]
    finally:
        _restore_reschedule_state(saved_reschedule_state)  # 還原保存的警告抑制／pending 初值，避免跨測污染
        run_schedule.job = real_job
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def _start_log_capture():
    import logging
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture(level=logging.INFO)
    logger = run_schedule.logger
    saved_level = logger.level
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    return records, handler, saved_level


def _stop_log_capture(handler, saved_level):
    logger = run_schedule.logger
    logger.removeHandler(handler)
    logger.setLevel(saved_level)


def test_notify_failure_telegram_success_persists_cooldown():
    # A：僅 Telegram 設定且回 200+ok:true → 持久化冷卻；冷卻期內第二次呼叫不再發送
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(url, *a, **k):
        calls.append((url, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-success')
        assert len(calls) == 1
        assert calls[0][0].startswith('https://api.telegram.org/bot123456789:AAFakeTokenForTests_0123456789/sendMessage')
        assert run_schedule.load_alert_ts() > 0
        run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-success-again')
        assert len(calls) == 1
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_telegram_ok_false_not_persisted():
    # A：Telegram 回 ok:false（即使 HTTP 200）→ 不得持久化，下次仍會重試
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': False, 'description': 'bad request'})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-ok-false')
        assert run_schedule.load_alert_ts() == 0.0
        run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-ok-false-again')
        assert len(calls) == 2
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_telegram_non_dict_body_not_persisted():
    # A：Telegram 回非 dict JSON body → 不得持久化、不得崩潰
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, ['not', 'a', 'dict'])

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-non-dict')
        assert result is None
        assert len(calls) == 1
        assert run_schedule.load_alert_ts() == 0.0
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-non-dict-again')
        assert result is None
        assert len(calls) == 2
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_telegram_json_value_error_not_persisted():
    # A：Telegram resp.json() 拋 ValueError → body={}、不得持久化、不得崩潰
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    class BadJsonResp:
        status_code = 200
        text = 'not-json-body'

        def json(self):
            raise ValueError('no json here')

    def counting_post(*a, **k):
        calls.append((a, k))
        return BadJsonResp()

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-json-value-error')
        assert result is None
        assert len(calls) == 1
        assert run_schedule.load_alert_ts() == 0.0
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-json-value-error-again')
        assert result is None
        assert len(calls) == 2
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_telegram_placeholder_skipped_and_warned():
    # A：Telegram token/chat_id 為 YOUR_ 佔位符 → 略過且警告、不打網路、不持久化
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': True})

    records, handler, saved_level = _start_log_capture()
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = 'YOUR_TELEGRAM_BOT_TOKEN'
        fake_config.TELEGRAM_CHAT_ID = 'YOUR_TELEGRAM_CHAT_ID'
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-placeholder')
        assert calls == []
        assert run_schedule.load_alert_ts() == 0.0
        log_text = '\n'.join(records)
        assert 'channel=telegram outcome=disabled level=warning reason=placeholder_configuration' in log_text
        assert 'TELEGRAM_BOT_TOKEN' not in log_text
        assert 'TELEGRAM_CHAT_ID' not in log_text
    finally:
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_interval_minutes_default_is_60():
    # F：共用假 config 故意未定義 SCHEDULE_INTERVAL_MINUTES → import 時走預設 60
    assert not hasattr(fake_config, 'SCHEDULE_INTERVAL_MINUTES')
    assert run_schedule.INTERVAL_MINUTES == 60


def _subprocess_interval(raw_value, env_updates):
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
            f.write(f"SCHEDULE_INTERVAL_MINUTES = {raw_value}\n")
        env = {**os.environ, 'PYTHONPATH': child_root(),
               'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
               'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
        for _key, _value in env_updates.items():
            if _value is None:
                env.pop(_key, None)
            else:
                env[_key] = _value
        return subprocess.run([sys.executable, '-c',
                               "import run_schedule\nrun_schedule.initialize_cli()\nprint('INTERVAL', run_schedule.INTERVAL_MINUTES)"],
                              cwd=tmp, env=env, capture_output=True, text=True, timeout=30)


def _assert_interval(raw_value, env_updates, expected):
    r = _subprocess_interval(raw_value, env_updates)
    assert r.returncode == 0, (raw_value, r.stdout, r.stderr)
    m = re.search(r'(?m)^INTERVAL\s+(\S+)\s*$', r.stdout)
    assert m is not None, (raw_value, r.stdout, r.stderr)
    assert int(m.group(1)) == expected, (raw_value, r.stdout, r.stderr)


def test_interval_minutes_floor_5_and_override():
    # N3：SCHEDULE_INTERVAL_MINUTES 下限 5 分鐘（子行程啟動驗常數）；
    # EZTRAVEL_ALLOW_SHORT_INTERVAL 精確 '1' 時維持原下限 1，非 '1' 不啟用
    for raw_value in ('0', '1', '3', '-2'):
        _assert_interval(raw_value, {'EZTRAVEL_ALLOW_SHORT_INTERVAL': None}, 5)
    _assert_interval('7', {'EZTRAVEL_ALLOW_SHORT_INTERVAL': None}, 7)
    for raw_value in ('0', '1'):
        _assert_interval(raw_value, {'EZTRAVEL_ALLOW_SHORT_INTERVAL': '1'}, 1)
    # override 只降地板（5→1），高於地板原值不變
    _assert_interval('3', {'EZTRAVEL_ALLOW_SHORT_INTERVAL': '1'}, 3)
    _assert_interval('1', {'EZTRAVEL_ALLOW_SHORT_INTERVAL': 'true'}, 5)
    # 含空白 ' 1' 非精確值，不啟用 override，仍套 5 分鐘地板
    _assert_interval('1', {'EZTRAVEL_ALLOW_SHORT_INTERVAL': ' 1'}, 5)


def test_interval_minutes_edge_cases():
    # 釘選非數值/邊界值契約：int() 失敗或型別邊界時的 fallback/夾限行為
    # no override：nan/inf/'abc' 無法安全解析 → fallback 60；bool 由 validator 先於 int 拒絕
    # （TypeError）→ 啟動端回退 60（蓋過 #30 將 True 當 int 1 的舊期望）；-0.0 -> 0 → 地板 5
    for raw_value, expected in (
            ("float('nan')", 60),
            ("float('inf')", 60),
            ("'abc'", 60),
            ('True', 60),
            ('False', 60),
            ('-0.0', 5)):
        _assert_interval(raw_value, {'EZTRAVEL_ALLOW_SHORT_INTERVAL': None}, expected)
    # override '1'：bool 仍先被 validator 拒絕 → 啟動端回退 60（地板放寬不影響 bool 拒絕）
    for raw_value, expected in (('True', 60), ('False', 60)):
        _assert_interval(raw_value, {'EZTRAVEL_ALLOW_SHORT_INTERVAL': '1'}, expected)


def test_interval_minutes_broken_config_subprocess_fallback_60():
    # F：子行程 import run_schedule 且 config.py 匯入時拋例外 → INTERVAL_MINUTES 回退 60，
    # 警告只印例外類別名、不洩漏例外訊息中的機密字串
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write("raise RuntimeError('boom-secret-interval-value')\n")
    env = {**os.environ, 'PYTHONPATH': child_root(),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    r = subprocess.run([sys.executable, '-c',
                        "import run_schedule\nrun_schedule.initialize_cli()\nprint('INTERVAL', run_schedule.INTERVAL_MINUTES)"],
                       cwd=tmp, env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'INTERVAL 60' in r.stdout
    out = r.stdout + r.stderr
    assert '改用預設 60' in out and 'RuntimeError' in out
    assert 'boom-secret-interval-value' not in out


def test_config_systemexit_plain_import_subprocess_scheduler_survives():
    # 啟動段 plain import：config 頂層 sys.exit(3) → 只印類別名警告並以預設值繼續，
    # 排程器存活（INTERVAL 60、逾時推導回退 600）；不印 exit code（sys.exit(字串) 亦同）
    for config_text, secret in (
            ("import sys\nsys.exit(3)\n", None),
            ("import sys\nsys.exit('TOPSECRET_EXIT_CODE_VALUE_123456')\n",
             'TOPSECRET_EXIT_CODE_VALUE_123456')):
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
            f.write(config_text)
        env = {**os.environ, 'PYTHONPATH': child_root(),
               'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
               'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
        r = subprocess.run([sys.executable, '-c',
                            "import run_schedule\nrun_schedule.initialize_cli()\n"
                            "print('INTERVAL', run_schedule.INTERVAL_MINUTES)\n"
                            "print('TIMEOUT', run_schedule.JOB_TIMEOUT_SECONDS)"],
                           cwd=tmp, env=env, capture_output=True, text=True, timeout=30)
        out = r.stdout + r.stderr
        assert r.returncode == 0, (r.returncode, out)
        assert 'INTERVAL 60' in r.stdout and 'TIMEOUT 600' in r.stdout, out
        assert '改用預設 60' in out and 'SystemExit' in out, out
        assert 'Traceback' not in out, out
        if secret is not None:
            assert secret not in out, out


def test_startup_interval_matrix_subprocess_registration_and_initial_job():
    # Stage 2 A：子行程啟動值矩陣——每案例斷言 INTERVAL、註冊恰 1 筆且 interval 等於期望、
    # 初始 job 執行 1 次（以 patched run_script 計數，註冊仍是真正的 run_schedule.job）；
    # 非法值回退 60＋警告（只印類別名、無 Traceback）。
    _STARTUP_SCRIPT = """
import run_schedule
run_schedule.initialize_cli()
print('INTERVAL', run_schedule.INTERVAL_MINUTES)
calls = []
run_schedule.run_script = lambda *a, **k: calls.append(True)
run_schedule.schedule.jobs[:] = []
run_schedule._RUN_LOCK_FD = None
def _ki(*a, **k):
    print('DURING_NJOBS', len(run_schedule.schedule.jobs))
    if run_schedule.schedule.jobs:
        _dj = run_schedule.schedule.jobs[0]
        print('DURING_REG_INTERVAL', _dj.interval)
        print('DURING_REG_UNIT', str(_dj.unit))
        print('DURING_REG_JOB_IS', getattr(_dj.job_func, 'func', _dj.job_func) is run_schedule.job)
    raise KeyboardInterrupt
run_schedule.schedule.run_pending = _ki
run_schedule.time.sleep = _ki
try:
    run_schedule.main()
    print('MAIN_RETURNED_WITHOUT_EXIT')
except SystemExit as _e:
    print('MAIN_EXIT', _e.code)
print('JOBCALLS', len(calls))
print('NJOBS', len(run_schedule.schedule.jobs))
if run_schedule.schedule.jobs:
    _j = run_schedule.schedule.jobs[0]
    print('REG_INTERVAL', _j.interval)
    print('REG_UNIT', str(_j.unit))
    print('REG_JOB_IS', getattr(_j.job_func, 'func', _j.job_func) is run_schedule.job)
"""
    _cases = (
        ("SCHEDULE_INTERVAL_MINUTES = 30\n", 30, False),
        ("SCHEDULE_INTERVAL_MINUTES = True\n", 60, True),
        ("SCHEDULE_INTERVAL_MINUTES = False\n", 60, True),
        ("SCHEDULE_INTERVAL_MINUTES = 10**15\n", 60, True),
        ("SCHEDULE_INTERVAL_MINUTES = 'not-a-number'\n", 60, True),
        ("SCHEDULE_INTERVAL_MINUTES = None\n", 60, True),
        ("SCHEDULE_INTERVAL_MINUTES = 0\n", 5, False),  # N3 地板 5：0 夾限為 5（無 override）
        ("", 60, False),  # 缺鍵：getattr 預設 60，經驗證後仍 60 且無警告
    )
    for config_text, expected_interval, expect_warning in _cases:
        tmp = tempfile.mkdtemp()
        with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
            f.write(config_text)
        env = {**os.environ, 'PYTHONPATH': child_root(),
               'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
               'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
        # 地板隔離：子行程 env 複本顯式移除 override，避免本機環境靜默改期望值（父環境不變）
        env.pop('EZTRAVEL_ALLOW_SHORT_INTERVAL', None)
        env.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
        r = subprocess.run([sys.executable, '-c', _STARTUP_SCRIPT],
                           cwd=tmp, env=env, capture_output=True, text=True, timeout=30)
        out = r.stdout + r.stderr
        label = config_text.strip() or '<missing SCHEDULE_INTERVAL_MINUTES>'
        assert r.returncode == 0, (label, r.returncode, out)
        assert 'Traceback' not in r.stderr, (label, out)
        # 逐行解析 stdout 為 {KEY: value} 精確比對（整行值錨定，避免 'INTERVAL 30' 子字串誤配 'INTERVAL 300'）
        parsed = {}
        for _line in r.stdout.splitlines():
            _parts = _line.split(maxsplit=1)
            if len(_parts) == 2:
                parsed[_parts[0]] = _parts[1].strip()
        assert parsed.get('INTERVAL') == str(expected_interval), (label, parsed, out)
        assert parsed.get('MAIN_EXIT') == '0', (label, parsed, out)
        assert parsed.get('JOBCALLS') == '1', (label, parsed, out)  # 初始 job 恰執行 1 次
        assert parsed.get('DURING_NJOBS') == '1', (label, parsed, out)  # 退出清理前註冊恰 1 筆
        assert parsed.get('DURING_REG_INTERVAL') == str(expected_interval), (label, parsed, out)
        assert parsed.get('DURING_REG_UNIT') == 'minutes', (label, parsed, out)
        assert parsed.get('DURING_REG_JOB_IS') == 'True', (label, parsed, out)
        assert parsed.get('NJOBS') == '0', (label, parsed, out)  # StageB：退出 finally 已摘除本次 job
        if expect_warning:
            assert '改用預設 60' in out, (label, out)
        else:
            assert '改用預設 60' not in out, (label, out)  # 合法案例：整體輸出（stdout+stderr）皆無回退警告


def test_main_real_config_reload_reschedules_and_timeout_uses_reloaded_snapshot():
    # Stage2 D（子行程版，比照子行程啟動矩陣／熱重載子行程 pattern，sanitize 全域在子行程隔離，
    # 父行程不改任何 sanitize_util 全域）：暫存真實 config.py（0600）+ 子行程以真實
    # run_schedule.main 驅動，僅 patch subprocess.run 為 capture stub 與 time.sleep hook；
    # every／_maybe_reschedule／get_config／job 皆真實。sleep hook 第 1 次逐 tick 改寫 config
    # （同 inode 截斷寫、chmod 600、os.utime ns 確保鍵變更；間隔 30→45 且日期範圍改變使逾時改變）、
    # 第 2 次把 registry job next_run 設過去製造到期、第 3 次 KI 收尾。
    import shutil, types
    tmp = tempfile.mkdtemp()
    try:
        def cfg_text(interval, end_date):
            return (
                f"SCHEDULE_INTERVAL_MINUTES = {interval}\n"
                "START_DATE = '2027-01-01'\n"
                f"END_DATE = {end_date!r}\n"
                "RESOURCE_TYPES = ['Ct', 'EzTravel']\n"
                "REQUEST_DELAY_SECONDS = 0\n"
                "LINE_CHANNEL_ACCESS_TOKEN = ''\n"
                "LINE_USER_ID = ''\n"
                "TELEGRAM_BOT_TOKEN = ''\n"
                "TELEGRAM_CHAT_ID = ''\n"
                "GMAIL_USER = ''\n"
                "GMAIL_PASSWORD = ''\n"
                "TO_EMAIL = ''\n"
            )

        cfg_a_text = cfg_text(30, '2027-01-10')
        cfg_b_text = cfg_text(45, '2027-01-20')
        cfg_path = os.path.join(tmp, 'config.py')
        with open(cfg_path, 'w', encoding='utf-8') as f:
            f.write(cfg_a_text)
        os.chmod(cfg_path, 0o600)
        os.utime(cfg_path, ns=(1700000000100000000, 1700000000100000000))
        script = r"""
import os
from datetime import datetime, timedelta
import sanitize_util
import run_schedule
run_schedule.initialize_cli()

print('INTERVAL', run_schedule.INTERVAL_MINUTES)
_cfg0 = sanitize_util.get_config()
print('EXPECTED_A', run_schedule._compute_job_timeout_seconds(_cfg0))
cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
timeouts = []

class _StubOk:
    returncode = 0
    stdout = 'ok'
    stderr = ''

def _capture_run(*a, **k):
    timeouts.append(k.get('timeout'))
    return _StubOk()

run_schedule.subprocess.run = _capture_run
sleep_calls = []

def _sleep_hook(seconds):
    sleep_calls.append(seconds)
    if len(sleep_calls) == 1:
        with open(cfg_path, 'w', encoding='utf-8') as f:
            f.write(__CFG_B_REPR__)
        os.chmod(cfg_path, 0o600)
        os.utime(cfg_path, ns=(1700000000500000000, 1700000000500000000))
    elif len(sleep_calls) == 2:
        for _registered_job in list(run_schedule.schedule.jobs):
            _registered_job.next_run = datetime.now() - timedelta(seconds=1)
    else:
        print('DURING_NJOBS', len(run_schedule.schedule.jobs))
        if run_schedule.schedule.jobs:
            print('DURING_REG_INTERVAL', run_schedule.schedule.jobs[0].interval)
        raise KeyboardInterrupt

run_schedule.time.sleep = _sleep_hook
run_schedule.schedule.jobs[:] = []
run_schedule._RUN_LOCK_FD = None
try:
    run_schedule.main()
    print('MAIN_RETURNED_WITHOUT_EXIT')
except SystemExit as _e:
    print('MAIN_EXIT', _e.code)
_cfg_after = sanitize_util.get_config()
print('EXPECTED_B', run_schedule._compute_job_timeout_seconds(_cfg_after))
print('TIMEOUTS', ' '.join(str(_t) for _t in timeouts))
print('SLEEPS', ' '.join(str(_s) for _s in sleep_calls))
print('NJOBS', len(run_schedule.schedule.jobs))
if run_schedule.schedule.jobs:
    print('REG_INTERVAL', run_schedule.schedule.jobs[0].interval)
print('LOCK_FD_NONE', run_schedule._RUN_LOCK_FD is None)
print('SNAPSHOT_INTERVAL', getattr(_cfg_after, 'SCHEDULE_INTERVAL_MINUTES', None))
print('SNAPSHOT_END', getattr(_cfg_after, 'END_DATE', None))
"""
        script = script.replace('__CFG_B_REPR__', repr(cfg_b_text))
        script_path = os.path.join(tmp, 'run_main_reload.py')
        with open(script_path, 'w', encoding='utf-8') as f:
            f.write(script)
        env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
               'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
               'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
        env.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        env.pop('PYTHONDONTWRITEBYTECODE', None)
        env.pop('PYTHONPYCACHEPREFIX', None)

        def _expected_timeout(end_date):
            return run_schedule._compute_job_timeout_seconds(types.SimpleNamespace(
                START_DATE='2027-01-01', END_DATE=end_date, RESOURCE_TYPES=['Ct', 'EzTravel'],
                REQUEST_DELAY_SECONDS=0, LINE_CHANNEL_ACCESS_TOKEN='', LINE_USER_ID='',
                TELEGRAM_BOT_TOKEN='', TELEGRAM_CHAT_ID='', GMAIL_USER='', GMAIL_PASSWORD='', TO_EMAIL=''))

        had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
        old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
        try:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
            expected_a = _expected_timeout('2027-01-10')  # 父行程同快照動態實算
            expected_b = _expected_timeout('2027-01-20')
        finally:
            if had_env:
                os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
            else:
                os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        assert expected_a != expected_b
        r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=30)
        out = r.stdout + r.stderr
        assert r.returncode == 0, out
        assert 'Traceback' not in out, out
        parsed = {}
        for _line in r.stdout.splitlines():
            _parts = _line.split(maxsplit=1)
            if len(_parts) == 2:
                parsed[_parts[0]] = _parts[1].strip()
        assert parsed.get('INTERVAL') == '30', parsed
        assert parsed.get('MAIN_EXIT') == '0', parsed
        assert parsed.get('EXPECTED_A') == str(expected_a), parsed
        assert parsed.get('EXPECTED_B') == str(expected_b), parsed  # 子行程以重載後快照實算
        _timeouts = [int(_v) for _v in parsed.get('TIMEOUTS', '').split()]
        assert _timeouts == [expected_a, expected_b], parsed  # 初始 A、重載後 B（動態推導值）
        assert _timeouts[0] != _timeouts[1], parsed
        assert parsed.get('DURING_NJOBS') == '1', parsed  # 退出清理前重載後恰一筆（新 45 job，舊已 cancel）
        assert parsed.get('DURING_REG_INTERVAL') == '45', parsed
        assert parsed.get('NJOBS') == '0', parsed  # StageB：退出 finally 已摘除新 45 job
        assert parsed.get('SNAPSHOT_INTERVAL') == '45', parsed
        assert parsed.get('SNAPSHOT_END') == '2027-01-20', parsed
        assert parsed.get('SLEEPS', '').split() == ['1', '1', '1'], parsed  # sleep hook 預期恰 3 次（第3次 KI）
        assert parsed.get('LOCK_FD_NONE') == 'True', parsed
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_notify_failure_cooldown_expiry_resends():
    # F：冷卻時間戳已超過 6 小時 → notify 再次發送（冷卻期內的抑制已由既有 LINE 測試覆蓋）
    import time as _time
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': True})

    try:
        old_ts = _time.time() - run_schedule.FAILURE_ALERT_COOLDOWN_SECONDS - 60
        run_schedule.save_alert_ts(old_ts)
        assert abs(run_schedule.load_alert_ts() - old_ts) < 1e-6
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        run_schedule.notify_failure('機票爬蟲任務', 'detail-cooldown-expired')
        assert len(calls) == 1
        assert run_schedule.load_alert_ts() > old_ts
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_cooldown_exact_boundary_attempts_send():
    # i：elapsed 恰 == 冷卻秒數 → 嘗試發送（< 略過的反面）；僅差 1 秒未到期 → 抑制。
    # 凍結 time.time 至 fixed 並種入 fixed-cooldown，使 elapsed 精確等於邊界（用真實時間種入時
    # 執行延遲會讓 elapsed 略大於邊界，無法鎖定 == 行為）。
    import types as _types
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    real_time_module = run_schedule.time
    calls = []
    fixed = 1_700_000_000.0
    cooldown = run_schedule.FAILURE_ALERT_COOLDOWN_SECONDS

    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        run_schedule.save_alert_ts(fixed - cooldown)
        run_schedule.time = _types.SimpleNamespace(time=lambda: fixed, sleep=lambda s: None)
        run_schedule.notify_failure('機票爬蟲任務', 'detail-cooldown-exact-boundary')
        assert len(calls) == 1
        # 僅差 1 秒未到期：elapsed == cooldown - 1 → 仍在冷卻期內，不發送
        run_schedule.save_alert_ts(fixed - cooldown + 1)
        run_schedule.notify_failure('機票爬蟲任務', 'detail-cooldown-just-before-boundary')
        assert len(calls) == 1
    finally:
        run_schedule.time = real_time_module
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_fresh_cooldown_suppresses_before_config_check():
    # F：實際順序（讀碼確認）為先查冷卻、後 import config——新鮮冷卻 + config 損毀時，
    # 應在冷卻檢查即返回：只有「冷卻期內」警告，沒有「無法讀取 config.py」錯誤、也不打網路
    import time as _time
    _reset_state()
    real_post = requests.post
    calls = []
    _absent = object()
    saved_config_module = sys.modules.get('config', _absent)

    def counting_post(*a, **k):
        calls.append((a, k))
        raise AssertionError('requests.post 不應被呼叫')

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.save_alert_ts(_time.time())  # 新鮮冷卻時間戳
        fresh_ts = run_schedule.load_alert_ts()
        assert fresh_ts > 0
        sys.modules['config'] = None  # 模擬 config 無法匯入
        requests.post = counting_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-fresh-cooldown-broken-config')
        assert result is None
        assert calls == []
        assert run_schedule.load_alert_ts() == fresh_ts
        log_text = '\n'.join(records)
        assert '失敗通知在冷卻期內' in log_text
        assert '無法讀取 config.py' not in log_text
    finally:
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        if saved_config_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_config_module
        _reset_state()


def test_load_and_save_alert_ts_corrupt_json_text():
    # D：狀態檔內容為損毀 JSON 文字 → load 回 0.0；save 後檔案須為合法 JSON，
    # 且因損毀內容視為 {}，其他鍵被重置、只剩時間戳鍵（實際既有語意）
    real_state_path = run_schedule.STATE_PATH
    tmp_state = os.path.join(_TMPDIR, 'corrupt_alert_state.json')
    try:
        run_schedule.STATE_PATH = tmp_state
        with open(tmp_state, 'w', encoding='utf-8') as f:
            f.write('{not valid json')
        assert run_schedule.load_alert_ts() == 0.0
        run_schedule.save_alert_ts(12345.0)
        with open(tmp_state, 'r', encoding='utf-8') as f:
            saved_state = json.load(f)
        assert saved_state == {'scheduler_last_failure_alert': 12345.0}
        assert run_schedule.load_alert_ts() == 12345.0
    finally:
        run_schedule.STATE_PATH = real_state_path
        try:
            os.remove(tmp_state)
        except OSError:
            pass


def test_run_script_exit_code_mapping():
    import scraper
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    assert run_schedule.EXIT_LOCK_ERROR == scraper.EXIT_LOCK_ERROR == 6
    assert run_schedule.EXIT_RATE_LIMITED_INCOMPLETE == scraper.EXIT_RATE_LIMITED_INCOMPLETE == 7
    assert run_schedule.EXIT_STREAK_PERSIST_FAILED == scraper.EXIT_STREAK_PERSIST_FAILED == 8
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    calls = []
    stdout_secret = 'FAKE_STDOUT_SECRET_RC_TAIL_123456'
    stderr_secret = 'FAKE_STDERR_SECRET_RC_TAIL_123456'

    def make_stub(rc):
        class Stub:
            returncode = rc
            stdout = f'out line\nGMAIL_PASSWORD={stdout_secret}\nout tail'
            stderr = f'err line\nGMAIL_PASSWORD={stderr_secret}\nerr tail'
        return Stub()

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.notify_failure = lambda *a, **k: calls.append((a, k))
        for rc, expect_notify in ((2, 0), (5, 0), (3, 1), (4, 1), (6, 1), (7, 1), (8, 1), (-9, 1)):
            calls.clear()
            records.clear()
            run_schedule.subprocess.run = lambda *a, _rc=rc, **k: make_stub(_rc)
            run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
            assert len(calls) == expect_notify, f'rc={rc} notify calls={len(calls)}'
            if expect_notify:
                assert f'exit code={rc}' in calls[0][0][1]
            if rc in (2, 5):
                # rc2/rc5 皆不得 notify，且 stdout+stderr 尾行須逐行脫敏記錄（rc5 亦須記 stderr）
                log_text = '\n'.join(records)
                assert '標準輸出（最後 20 行）:' in records, f'rc={rc} records={records!r}'
                assert '錯誤訊息（最後 20 行）:' in records, f'rc={rc} records={records!r}'
                assert 'out line' in log_text and 'out tail' in log_text
                assert 'err line' in log_text and 'err tail' in log_text
                assert stdout_secret not in log_text
                assert stderr_secret not in log_text
                assert '***' in log_text
                assert all('\n' not in r for r in records)
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        _stop_log_capture(handler, saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify


def test_main_contended_lock_returns_1():
    import state_util
    if state_util.fcntl is None:
        if not os.environ.get('PYTEST_CURRENT_TEST'):
            return
        try:
            import pytest
        except Exception:
            return
        pytest.skip('無 fcntl 時無法取得 contended lock')
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_job = run_schedule.job
    real_state_path = run_schedule.STATE_PATH
    tmp_state = os.path.join(_TMPDIR, 'contended_lock_state.json')
    holder_fd = None
    calls = []
    try:
        run_schedule.STATE_PATH = tmp_state
        run_schedule._RUN_LOCK_FD = None
        run_schedule.job = lambda *a, **k: calls.append(True)
        holder_fd = state_util.try_acquire_lock(tmp_state)
        assert holder_fd is not None
        result = run_schedule.main()
        assert result == 1
        assert calls == []
        assert run_schedule._RUN_LOCK_FD is None  # contended 出口未持有鎖
        assert state_util.try_acquire_lock(tmp_state) is None  # holder 仍排他
        assert os.path.exists(tmp_state + '.run.lock')  # 鎖檔仍存在
    finally:
        run_schedule.job = real_job
        run_schedule.STATE_PATH = real_state_path
        if holder_fd is not None:
            try:
                os.close(holder_fd)
            except OSError:
                pass
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        for _p in (tmp_state, tmp_state + '.lock', tmp_state + '.run.lock'):
            try:
                os.remove(_p)
            except OSError:
                pass


def test_main_concurrent_start_only_one_owner_loser_returns_1_without_overwriting_fd():
    # StageC P3-2（A-shape local 暫存＋mutex 發布，與舊「直接指派全域」成對）：
    # 兩 thread 併發呼叫 main()，Barrier(2) 保證兩者皆通過重入檢查後才委派真實
    # try_acquire_lock，故舊形狀的敗者會以 None 覆寫勝者全域 fd；A-shape 下敗者
    # (contended) 絕不寫全域。勝方狀態：startup job 經 run_script stub 恰 1 次、
    # registry 恰 [host, 勝方 job]、全域 fd/token 與勝方 wrapper 回傳一致且 trap
    # probe（state_util 直取）回 None；放行後勝方 SystemExit(0)、全域雙 None、
    # registry 迴歸 [host]、/proc/self/fd 與基線相同（無 fd 洩漏）。
    import state_util
    import threading
    import types
    if state_util.fcntl is None:
        if not os.environ.get('PYTEST_CURRENT_TEST'):
            return
        try:
            import pytest
        except Exception:
            return
        pytest.skip('無 fcntl 時無法驗證 contended lock')
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_state_path = run_schedule.STATE_PATH
    real_try_acquire = run_schedule.try_acquire_lock
    real_run_script = run_schedule.run_script
    real_sleep = run_schedule.time.sleep
    import sanitize_util
    real_get_config = sanitize_util.get_config
    real_jobs = list(run_schedule.schedule.jobs)
    prior_pending = list(run_schedule._PENDING_ROLLBACK_JOBS)
    tmp_state = os.path.join(_TMPDIR, 'concurrent_start_lock_state.json')
    barrier = threading.Barrier(2)
    winner_in_sleep = threading.Event()
    winner_release = threading.Event()
    acquire_results = {}  # thread ident -> result（先登記占位、委派後記錄）
    acquire_record_lock = threading.Lock()
    acquire_completed = 0
    both_acquired = threading.Event()  # 兩呼叫者皆已委派並記錄真實結果時 set（勝方可先進 sleep）
    thread_results = {}  # index -> ('return', rc) / ('systemexit', code) / ('exception', 名稱)
    run_script_calls = []
    sleep_calls = []
    get_config_calls = []
    host_calls = []
    probe_fd = None
    threads = []
    host_job = None
    snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=run_schedule.INTERVAL_MINUTES)

    def acquire_wrapper(path):
        nonlocal acquire_completed
        ident = threading.get_ident()
        acquire_results[ident] = _SENTINEL  # 先登記占位：Barrier 相遇前即已登記
        barrier.wait(timeout=10)
        result = real_try_acquire(path)
        with acquire_record_lock:
            acquire_results[ident] = result
            acquire_completed += 1
            if acquire_completed == 2:
                both_acquired.set()
        if result is None:
            # 敗者等勝方進入 sleep（發布必已完成）才回傳 None：使「敗者寫全域」變異的
            # 覆寫確定發生在勝方發布之後（identity 斷言可確定抓到），正確碼不受影響。
            winner_in_sleep.wait(timeout=10)
        return result

    def recording_run_script(*a, **k):
        run_script_calls.append((a, k))

    def get_config_stub():
        get_config_calls.append(True)
        return snapshot

    def sleep_wrapper(seconds):
        sleep_calls.append(seconds)
        winner_in_sleep.set()
        winner_release.wait(timeout=10)
        raise KeyboardInterrupt

    def run_main_capture(index):
        try:
            thread_results[index] = ('return', run_schedule.main())
        except SystemExit as e:
            thread_results[index] = ('systemexit', e.code)
        except BaseException as e:  # noqa: BLE001 - 記錄後由主測試緒斷言，不在此吞沒
            thread_results[index] = ('exception', e.__class__.__name__)

    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.STATE_PATH = tmp_state
        host_job = run_schedule.schedule.every(60).minutes.do(lambda *a, **k: host_calls.append(True))
        host_job.next_run = datetime.now() + timedelta(hours=1)  # 未來到期：run_pending 不 dispatch
        run_schedule.try_acquire_lock = acquire_wrapper
        run_schedule.run_script = recording_run_script
        run_schedule.time.sleep = sleep_wrapper
        sanitize_util.get_config = get_config_stub
        threads = [threading.Thread(target=run_main_capture, args=(i,), daemon=True) for i in range(2)]
        baseline_fds = set(os.listdir('/proc/self/fd')) if os.path.isdir('/proc/self/fd') else None
        for thread in threads:
            thread.start()
        assert winner_in_sleep.wait(timeout=10)
        assert both_acquired.wait(timeout=10)
        # 兩者皆已登記 acquire 結果：恰一 int（勝）一 None（敗）
        assert len(acquire_results) == 2
        assert _SENTINEL not in acquire_results.values()
        winner_ident = next(ident for ident, result in acquire_results.items() if type(result) is int)
        loser_ident = next(ident for ident, result in acquire_results.items() if result is None)
        winner_fd = acquire_results[winner_ident]
        ident_to_index = {thread.ident: index for index, thread in enumerate(threads)}
        winner_index = ident_to_index[winner_ident]
        loser_index = ident_to_index[loser_ident]
        threads[loser_index].join(timeout=10)
        assert not threads[loser_index].is_alive()  # 敗方已結束
        assert threads[winner_index].is_alive()  # 勝方仍在 sleep 阻塞中
        assert thread_results.get(loser_index) == ('return', 1)  # 敗方回 1、無例外
        # 全域 fd/token 仍是勝方（未被敗方覆寫）且 fd 有效
        assert run_schedule._RUN_LOCK_FD == winner_fd
        assert type(run_schedule._RUN_LOCK_FD) is int
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is not None
        os.fstat(winner_fd)
        # trap：勝方持鎖期間直取 flock 必回 None（其 fd 由 state_util 內部關閉）
        assert state_util.try_acquire_lock(tmp_state) is None
        # registry 恰 [host, 勝方 job]；run_script 僅勝方啟動 1 次、host 從未跑
        assert len(run_schedule.schedule.jobs) == 2
        assert run_schedule.schedule.jobs[0] is host_job
        assert run_schedule.schedule.jobs[1] is not host_job
        assert len(run_script_calls) == 1
        assert host_calls == []
        assert get_config_calls
        assert sleep_calls == [1]  # 勝方恰在主迴圈首輪 sleep(1) 阻塞中
        # 放行勝方：sleep 拋 KI → main 優雅 SystemExit(0)
        winner_release.set()
        threads[winner_index].join(timeout=10)
        assert not threads[winner_index].is_alive()
        assert thread_results.get(winner_index) == ('systemexit', 0)
        # 結尾順序：先斷言勝方 fd 已關（fstat 拋 OSError，此時尚無開檔動作避免號碼重用掩蓋）
        try:
            os.fstat(winner_fd)
        except OSError:
            pass
        else:
            raise AssertionError('勝方結束後其 fd 應已關閉、fstat 應拋 OSError')
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        # probe 取得成功並立即關閉（flock 已釋放）
        probe_fd = state_util.try_acquire_lock(tmp_state)
        assert type(probe_fd) is int
        os.close(probe_fd)
        probe_fd = None
        # StageB 清理：registry 迴歸 [host]；無 fd 洩漏
        assert len(run_schedule.schedule.jobs) == 1
        assert run_schedule.schedule.jobs[0] is host_job
        assert len(run_script_calls) == 1
        assert host_calls == []
        if baseline_fds is not None:
            assert set(os.listdir('/proc/self/fd')) == baseline_fds
    finally:
        winner_in_sleep.set()
        winner_release.set()
        for thread in threads:
            thread.join(timeout=10)
        run_schedule.try_acquire_lock = real_try_acquire
        run_schedule.run_script = real_run_script
        run_schedule.time.sleep = real_sleep
        sanitize_util.get_config = real_get_config
        run_schedule.STATE_PATH = real_state_path
        run_schedule.schedule.jobs[:] = real_jobs
        run_schedule._PENDING_ROLLBACK_JOBS[:] = prior_pending
        current_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        if type(current_fd) is int and current_fd != prior_lock_fd:
            try:
                os.close(current_fd)
            except OSError:
                pass
        if type(probe_fd) is int:
            try:
                os.close(probe_fd)
            except OSError:
                pass
        for _p in (tmp_state, tmp_state + '.lock', tmp_state + '.run.lock'):
            try:
                os.remove(_p)
            except OSError:
                pass


def test_main_publish_window_keyboard_interrupt_closes_unpublished_fd():
    # StageC T3：發布窗口 KI。以假 mutex 在 main 第二次進入臨界區（發布段、第一次
    # 為重入檢查）時拋 KI，精確落在 try_acquire_lock 已回傳真 fd、尚未發布全域
    # 之間：main 的 BaseException 清理應關閉未發布的 local fd 並 reraise，全域
    # fd/token 維持 None、job 未被呼叫，事後 probe 可重新取鎖（flock 已釋放）。
    import state_util
    if state_util.fcntl is None:
        if not os.environ.get('PYTEST_CURRENT_TEST'):
            return
        try:
            import pytest
        except Exception:
            return
        pytest.skip('無 fcntl 時無法驗證 flock 釋放')
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_state_path = run_schedule.STATE_PATH
    real_try_acquire = run_schedule.try_acquire_lock
    real_mutex = run_schedule._RUN_LOCK_MUTEX
    real_job = run_schedule.job
    tmp_state = os.path.join(_TMPDIR, 'publish_window_ki_state.json')
    recorded = []
    job_calls = []
    probe_fd = None

    def recording_try_acquire(path):
        result = real_try_acquire(path)
        recorded.append(result)
        return result

    class _FailOnSecondEnterMutex:
        # 第一次進入（重入檢查）委派真 mutex；第二次進入（發布）直接拋 KI
        def __init__(self, real):
            self._real = real
            self.enters = 0

        def __enter__(self):
            self.enters += 1
            if self.enters == 2:
                raise KeyboardInterrupt
            self._real.acquire()
            return self

        def __exit__(self, *_exc):
            self._real.release()
            return False

    def ki_job(*a, **k):
        job_calls.append(True)
        raise KeyboardInterrupt

    try:
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.STATE_PATH = tmp_state
        run_schedule.try_acquire_lock = recording_try_acquire
        run_schedule._RUN_LOCK_MUTEX = _FailOnSecondEnterMutex(real_mutex)
        run_schedule.job = ki_job
        ki_seen = False
        try:
            run_schedule.main()
        except KeyboardInterrupt:
            ki_seen = True
        assert ki_seen  # KI 應穿透 main（未發布段清理後 reraise，不轉 return 1）
        assert len(recorded) == 1 and type(recorded[0]) is int
        unpublished_fd = recorded[0]
        assert job_calls == []
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        # local fd 已由 main 清理關閉（probe 前先斷言，避免號碼重用掩蓋）
        try:
            os.fstat(unpublished_fd)
        except OSError:
            pass
        else:
            raise AssertionError('未發布 fd 應已關閉、fstat 應拋 OSError')
        # flock 已隨關閉釋放：probe 可取得並立即關閉
        probe_fd = state_util.try_acquire_lock(tmp_state)
        assert type(probe_fd) is int
        os.close(probe_fd)
        probe_fd = None
    finally:
        run_schedule._RUN_LOCK_MUTEX = real_mutex
        run_schedule.try_acquire_lock = real_try_acquire
        run_schedule.job = real_job
        run_schedule.STATE_PATH = real_state_path
        current_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        if type(current_fd) is int and current_fd != prior_lock_fd:
            try:
                os.close(current_fd)
            except OSError:
                pass
        if type(probe_fd) is int:
            try:
                os.close(probe_fd)
            except OSError:
                pass
        # 發布窗口失敗路徑可能殘留已記錄未發布 fd（正常路徑已由 main 關閉，二次 close 吞 OSError）
        for _fd in recorded:
            if type(_fd) is int:
                try:
                    os.close(_fd)
                except OSError:
                    pass
        for _p in (tmp_state, tmp_state + '.lock', tmp_state + '.run.lock'):
            try:
                os.remove(_p)
            except OSError:
                pass


@pytest.mark.parametrize('path_kind', [
    pytest.param('reentry', id='reentry'),
    pytest.param('defensive-occupied', id='defensive-occupied'),
])
def test_main_reentry_and_defensive_logs_emitted_outside_mutex(path_kind):
    # Round3 StageC P2-1 A：logger.error 於呼叫當下不得持有 _RUN_LOCK_MUTEX（mutex
    # 臨界區內禁止 logger IO）。stub logger.error 就地記錄訊息與 mutex.locked()：
    # (i) 重入路徑 dummy fd 預置全域→main 回 1、dummy/token 不變且仍可 fstat；
    # (ii) 防禦佔用路徑假 try_acquire 先設全域為 winner fd+token（真 fd）、再回傳
    # 另一真 local fd→main 回 1、全域與 winner fd 不變、local fd 已關（fstat 拋）、
    # contended log 原文。兩路徑皆斷言 locked() is False、三出口原文不變。
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_job = run_schedule.job
    real_try_acquire = run_schedule.try_acquire_lock
    logger_obj = run_schedule.logger
    saved_error_attr = vars(logger_obj).get('error', _SENTINEL)
    mutex = run_schedule._RUN_LOCK_MUTEX
    records = []
    job_calls = []
    local_fds = []
    dummy_fd = None
    winner_fd = None

    def recording_error(*args, **kwargs):
        records.append((args[0] if args else None, mutex.locked()))

    def recording_job(*a, **k):
        job_calls.append(True)
        raise AssertionError('job 不應被呼叫')

    try:
        logger_obj.error = recording_error
        run_schedule.job = recording_job
        if path_kind == 'reentry':
            dummy_fd = os.open(os.devnull, os.O_RDONLY)
            dummy_token = object()
            run_schedule._RUN_LOCK_FD = dummy_fd
            run_schedule._RUN_LOCK_OWNER_TOKEN = dummy_token
            result = run_schedule.main()
            assert result == 1
            assert job_calls == []
            assert records == [('排程器已在執行（重入 main()）', False)]
            assert run_schedule._RUN_LOCK_FD == dummy_fd
            assert run_schedule._RUN_LOCK_OWNER_TOKEN is dummy_token
            os.fstat(dummy_fd)  # 重入出口不得誤關既有鎖 fd
        else:
            winner_fd = os.open(os.devnull, os.O_RDONLY)
            winner_token = object()

            def fake_try_acquire(path):
                # 先設全域為 winner（模擬勝方已發布），再回傳另一真 local fd
                run_schedule._RUN_LOCK_FD = winner_fd
                run_schedule._RUN_LOCK_OWNER_TOKEN = winner_token
                local_fd = os.open(os.devnull, os.O_RDONLY)
                local_fds.append(local_fd)
                return local_fd

            run_schedule._RUN_LOCK_FD = None
            run_schedule._RUN_LOCK_OWNER_TOKEN = None
            run_schedule.try_acquire_lock = fake_try_acquire
            result = run_schedule.main()
            assert result == 1
            assert job_calls == []
            assert records == [('已有另一個排程器在執行（singleton 鎖被持有），本次啟動退出，不重複執行排程', False)]
            assert run_schedule._RUN_LOCK_FD == winner_fd
            assert run_schedule._RUN_LOCK_OWNER_TOKEN is winner_token
            os.fstat(winner_fd)  # winner fd 未被誤關
            assert len(local_fds) == 1
            try:
                os.fstat(local_fds[0])
            except OSError:
                pass
            else:
                raise AssertionError('防禦佔用出口應已關閉 local fd、fstat 應拋 OSError')
    finally:
        run_schedule.job = real_job
        run_schedule.try_acquire_lock = real_try_acquire
        if saved_error_attr is _SENTINEL:
            try:
                del logger_obj.error
            except AttributeError:
                pass
        else:
            logger_obj.error = saved_error_attr
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        for _fd in (dummy_fd, winner_fd, *local_fds):
            if _fd is not None:
                try:
                    os.close(_fd)
                except OSError:
                    pass  # 防禦路徑 local fd 已由 main 關閉時吞掉
    assert not mutex.locked()
    if saved_error_attr is _SENTINEL:
        assert 'error' not in vars(logger_obj)
    else:
        assert vars(logger_obj).get('error') is saved_error_attr


def test_main_publish_at_token_assignment_keyboard_interrupt_releases_published_fd():
    # Round3 StageC P2-2 B：publish 中段（全域 fd 已指派、token 尚未指派）中斷。
    # 以 sys.settrace 於主執行緒 main 呼叫期間、frame lineno 命中 token 指派行
    # （動態自 run_schedule.py 原始碼搜尋精確指派行並排除註解／docstring 命中）
    # 時拋 KeyboardInterrupt 一次並卸 trace：新統一 handler 應見全域 fd == 本
    # local fd（本 thread 已發布者身分）、雙重置全域並於 mutex 內關 fd 後 reraise。
    # setup 比照 T3（真 fd 經 wrapper 回傳並記錄）；同步執行無 thread，trace 於
    # finally 還原先前函式。防掛：job 安全樁拋 KI——trace 若未命中而意外進 body，
    # main 僅會轉 sys.exit(0) 使本測乾淨失敗，不會落入無限排程迴圈。
    import state_util
    if state_util.fcntl is None:
        if not os.environ.get('PYTEST_CURRENT_TEST'):
            return
        try:
            import pytest
        except Exception:
            return
        pytest.skip('無 fcntl 時無法驗證 flock 釋放')
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_state_path = run_schedule.STATE_PATH
    real_try_acquire = run_schedule.try_acquire_lock
    real_job = run_schedule.job
    tmp_state = os.path.join(_TMPDIR, 'publish_token_assignment_ki_state.json')
    recorded = []
    job_calls = []
    probe_fd = None
    prior_trace = sys.gettrace()

    def recording_try_acquire(path):
        result = real_try_acquire(path)
        recorded.append(result)
        return result

    def ki_job(*a, **k):
        job_calls.append(True)
        raise KeyboardInterrupt

    # 動態搜尋 token 指派行行號：精確比對 strip 後內容（註解行以 # 開頭、docstring
    # 內文不會恰等於該指派行，自然排除）；斷言唯一命中避免搜到錯誤指派。
    with open(os.path.abspath(run_schedule.__file__), encoding='utf-8') as f:
        source_lines = f.read().splitlines()
    target_matches = [
        lineno for lineno, line in enumerate(source_lines, 1)
        if line.strip() == '_RUN_LOCK_OWNER_TOKEN = owner_token']
    assert len(target_matches) == 1
    target_lineno = target_matches[0]

    fired = []

    def local_trace(frame, event, arg):
        if (event == 'line' and frame.f_code is run_schedule.main.__code__
                and frame.f_lineno == target_lineno and not fired):
            fired.append(True)
            sys.settrace(None)  # 卸 trace：handler 與後續程式碼不再被本 trace 攔截
            raise KeyboardInterrupt
        return local_trace

    def global_trace(frame, event, arg):
        if event == 'call' and frame.f_code is run_schedule.main.__code__:
            return local_trace
        return None

    try:
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.STATE_PATH = tmp_state
        run_schedule.try_acquire_lock = recording_try_acquire
        run_schedule.job = ki_job
        ki_seen = False
        try:
            sys.settrace(global_trace)
            try:
                run_schedule.main()
            except KeyboardInterrupt:
                ki_seen = True
        finally:
            sys.settrace(prior_trace)  # 嚴格還原先前 trace 函式（無則 None）
        assert fired == [True]  # trace 恰命中 token 指派行一次並自卸
        assert ki_seen  # KI 應穿透 main（handler 清理後 reraise，不轉回傳）
        assert len(recorded) == 1 and type(recorded[0]) is int
        recorded_fd = recorded[0]
        assert job_calls == []
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        # 已發布 fd 已由 handler 關閉（probe 前先斷言，避免號碼重用掩蓋）
        try:
            os.fstat(recorded_fd)
        except OSError:
            pass
        else:
            raise AssertionError('已發布 fd 應已關閉、fstat 應拋 OSError')
        # flock 已隨關閉釋放：probe 可取得並立即關閉；無 dangling fd／mutex
        probe_fd = state_util.try_acquire_lock(tmp_state)
        assert type(probe_fd) is int
        os.close(probe_fd)
        probe_fd = None
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        assert not run_schedule._RUN_LOCK_MUTEX.locked()
        assert sys.gettrace() is prior_trace
    finally:
        sys.settrace(prior_trace)
        run_schedule.try_acquire_lock = real_try_acquire
        run_schedule.job = real_job
        run_schedule.STATE_PATH = real_state_path
        current_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        if type(current_fd) is int and current_fd != prior_lock_fd:
            try:
                os.close(current_fd)
            except OSError:
                pass
        if type(probe_fd) is int:
            try:
                os.close(probe_fd)
            except OSError:
                pass
        for _fd in recorded:
            if type(_fd) is int:
                try:
                    os.close(_fd)
                except OSError:
                    pass
        for _p in (tmp_state, tmp_state + '.lock', tmp_state + '.run.lock'):
            try:
                os.remove(_p)
            except OSError:
                pass


def test_main_defensive_flag_before_close_ki_does_not_close_reused_fd():
    # Round3 P3 旗標前置：防禦佔用分支於 os.close(local) 前先設 local_fd_released=True。
    # close 包裝第一次呼叫委派真 close 後開啟 competitor fd 重用該號碼並拋特定 KI 實例：
    # KI 穿透 main（防禦 try 僅吞 OSError），統一 handler 因旗標已置 True 不再 close 該號碼，
    # competitor fstat 仍可、winner 全域 fd/token 不變；旗標若改回 close 後設定，handler 會誤關 competitor。
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_job = run_schedule.job
    real_try_acquire = run_schedule.try_acquire_lock
    real_close = os.close
    mutex = run_schedule._RUN_LOCK_MUTEX
    winner_fd = None
    winner_token = object()
    local_evidence = []
    competitor_fds = []
    close_calls = []
    job_calls = []
    specific_ki = KeyboardInterrupt()

    def recording_job(*a, **k):
        job_calls.append(True)

    def fake_try_acquire(path):
        # 先設全域為 winner（模擬勝方已發布），再回傳另一真 local fd
        run_schedule._RUN_LOCK_FD = winner_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = winner_token
        local_fd = os.open(os.devnull, os.O_RDONLY)
        local_evidence.append(local_fd)
        return local_fd

    def close_wrapper(fd):
        close_calls.append(fd)
        if len(close_calls) == 1:
            real_close(fd)
            competitor_fds.append(os.open(os.devnull, os.O_RDONLY))
            raise specific_ki
        return real_close(fd)

    try:
        winner_fd = os.open(os.devnull, os.O_RDONLY)
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.job = recording_job
        run_schedule.try_acquire_lock = fake_try_acquire
        os.close = close_wrapper
        caught = None
        try:
            run_schedule.main()
        except KeyboardInterrupt as e:
            caught = e
        assert caught is specific_ki  # KI 穿透 main，未被防禦分支吞掉或轉回傳
        assert job_calls == []
        assert len(local_evidence) == 1
        local_fd = local_evidence[0]
        assert len(competitor_fds) == 1
        competitor_fd = competitor_fds[0]
        assert competitor_fd == local_fd  # 號碼重用前提（最低可用號碼）
        os.fstat(competitor_fd)  # competitor 未被誤關
        assert close_calls == [local_fd]  # handler 未再 close（旗標前置生效）
        assert run_schedule._RUN_LOCK_FD == winner_fd
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is winner_token
        os.fstat(winner_fd)
        assert not mutex.locked()
    finally:
        os.close = real_close  # 先還原包裝，teardown 的 close 不再經攔截
        run_schedule.job = real_job
        run_schedule.try_acquire_lock = real_try_acquire
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        for _fd in (*competitor_fds, winner_fd, *local_evidence):
            if _fd is not None:
                try:
                    real_close(_fd)
                except OSError:
                    pass  # local 號碼已由包裝委派真 close，殘餘／重試吞 OSError


@pytest.mark.parametrize('bad_fd', [
    pytest.param(False, id='false'),
    pytest.param(True, id='true'),
])
def test_main_bool_lock_fd_treated_as_contended_without_publish_or_close(bad_fd):
    # Round3 安全 Low 型別守門：try_acquire_lock 回傳 bool（True 與 stdout fd 1 數值相等）時
    # type(...) is not int 守門視同取鎖失敗：回 1、contended 原文 log、全域不發布、
    # 不 close 本值、job 零呼叫。
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_job = run_schedule.job
    real_try_acquire = run_schedule.try_acquire_lock
    logger_obj = run_schedule.logger
    saved_error_attr = vars(logger_obj).get('error', _SENTINEL)
    records = []
    job_calls = []
    acquire_calls = []

    def recording_error(*args, **kwargs):
        records.append(args[0] if args else None)

    def recording_job(*a, **k):
        job_calls.append(True)

    def bool_try_acquire(path):
        acquire_calls.append(path)
        return bad_fd

    try:
        logger_obj.error = recording_error
        run_schedule.job = recording_job
        run_schedule.try_acquire_lock = bool_try_acquire
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        result = run_schedule.main()
        assert result == 1
        assert acquire_calls == [run_schedule.STATE_PATH]
        assert records == ['已有另一個排程器在執行（singleton 鎖被持有），本次啟動退出，不重複執行排程']
        assert run_schedule._RUN_LOCK_FD is None  # 未發布
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        os.fstat(1)  # 本值未被 close（True 誤關將關閉 stdout fd 1）
        assert job_calls == []
    finally:
        run_schedule.job = real_job
        run_schedule.try_acquire_lock = real_try_acquire
        if saved_error_attr is _SENTINEL:
            try:
                del logger_obj.error
            except AttributeError:
                pass
        else:
            logger_obj.error = saved_error_attr
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
    if saved_error_attr is _SENTINEL:
        assert 'error' not in vars(logger_obj)
    else:
        assert vars(logger_obj).get('error') is saved_error_attr


def test_compute_timeout_env_zero_caps_at_62_days():
    saved = _save_attrs(sys.modules['config'], ['START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS'])
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        sys.modules['config'].START_DATE = '2020-01-01'
        sys.modules['config'].END_DATE = '2027-12-31'
        sys.modules['config'].RESOURCE_TYPES = ['Ct', 'EzTravel']
        sys.modules['config'].REQUEST_DELAY_SECONDS = 0.7
        os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = '0'
        assert run_schedule._compute_job_timeout_seconds() == 7826
    finally:
        _restore_attrs(sys.modules['config'], saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


class _BadStrConfigValue:
    """str() 拋 RuntimeError 的 config 值（Phase 3 通道隔離測試用）。"""

    def __str__(self):
        raise RuntimeError('config str boom')


def test_notify_failure_line_badstr_still_sends_telegram_and_persists():
    # Phase 3 A：LINE token str() 拋例外 → 仍嘗試 Telegram，且送達後寫入冷卻
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(url, *a, **k):
        calls.append((url, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = _BadStrConfigValue()
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-line-badstr')  # 不得拋出
        assert result is None
        assert len(calls) == 1
        assert 'api.telegram.org' in calls[0][0]
        assert run_schedule.load_alert_ts() > 0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_telegram_badstr_still_sends_line_and_persists():
    # Phase 3 A：Telegram token str() 拋例外 → LINE 照常送達並寫入冷卻
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def counting_post(url, *a, **k):
        calls.append((url, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = _BadStrConfigValue()
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-telegram-badstr')  # 不得拋出
        assert result is None
        assert len(calls) == 1
        assert 'api.line.me' in calls[0][0]
        assert run_schedule.load_alert_ts() > 0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_config_hot_reload_subprocess():
    # Phase 3 B：不重啟行程，config.py 檔案鍵變更後 notify 與 sanitize 都用新 token
    # Round-2 Phase 4：同秒（整數秒相同）同 size、僅 mtime_ns 變更——舊 loader
    # 會命中同秒同 size 的 .pyc 而載入舊 A，快照讀 source 則須載入 B（判別性測試）。
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'
    token_b = token_a.replace('A', 'B').replace('1', '2')  # 等長 → size 不變
    assert len(token_a) == len(token_b)
    _base_ns = 1700000000100000000  # 1700000000.1s

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    os.chmod(os.path.join(tmp, 'config.py'), 0o600)  # B4：真實檔案須 0600 才放行發送（子行程重寫截斷同 inode 保留 mode）
    os.utime(os.path.join(tmp, 'config.py'), ns=(_base_ns, _base_ns))
    script = r"""
import os
import requests
captured = []
class Resp:
    status_code = 200
    text = '{"ok": true}'
    def json(self):
        return {'ok': True}
def fake_post(url, *a, **k):
    captured.append((url, k))
    return Resp()
requests.post = fake_post
import sanitize_util, run_schedule
import py_compile
py_compile.compile(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py'),
                   doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
run_schedule.initialize_cli()
run_schedule.notify_failure('job', 'detail one')
print('AUTH1', captured[-1][1]['headers']['Authorization'])
cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
import importlib.util as _ilu
print('PYC_EXISTS', os.path.exists(_ilu.cache_from_source(cfg_path)))
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__TOKEN_B_CFG__)
os.utime(cfg_path, ns=(1700000000500000000, 1700000000500000000))  # 同整數秒 +0.4s（ns 變更、size 不變）
try:
    os.remove(os.environ['SCHEDULER_STATE_PATH'])
except OSError:
    pass
run_schedule.notify_failure('job', 'detail two')
print('AUTH2', captured[-1][1]['headers']['Authorization'])
print('SANITIZED', sanitize_util.sanitize('leaked ' + __TOKEN_B__ + ' end'))
print('CALLS', len(captured))
"""
    script = (script.replace('__TOKEN_B_CFG__', repr(cfg_text(token_b)))
                    .replace('__TOKEN_B__', repr(token_b)))
    script_path = os.path.join(tmp, 'run_hot_reload.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'PYC_EXISTS True' in r.stdout, r.stdout  # 預先建立 timestamp .pyc（cache_from_source）
    auth1 = next(line for line in r.stdout.splitlines() if line.startswith('AUTH1'))
    auth2 = next(line for line in r.stdout.splitlines() if line.startswith('AUTH2'))
    assert token_a in auth1 and token_b not in auth1
    assert token_b in auth2 and token_a not in auth2
    sanitized_line = next(line for line in r.stdout.splitlines() if line.startswith('SANITIZED'))
    assert token_b not in sanitized_line and '***' in sanitized_line
    assert 'CALLS 2' in r.stdout


def test_config_forged_mtime_ctime_reload_subprocess():
    # Round-2 Phase 5 INFO：_stat_key 含 st_ctime_ns——同 size 改寫內容後把
    # mtime_ns 偽造回「完全相同」，ctime_ns 必因寫入／utime 而不同，鍵仍須變更並
    # reload 到新內容（若鍵不含 ctime，ok-key 比對會誤判未變而回傳舊 A）。
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'
    token_b = token_a.replace('A', 'B').replace('1', '2')  # 等長 → size 不變
    assert len(token_a) == len(token_b)
    _base_ns = 1700000000100000000  # 1700000000.1s

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    os.utime(os.path.join(tmp, 'config.py'), ns=(_base_ns, _base_ns))
    script = r"""
import os
import sanitize_util, run_schedule
run_schedule.initialize_cli()
cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
cfg0 = sanitize_util.get_config()
assert cfg0 is not None and cfg0.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__, cfg0
print('A_OK', cfg0.LINE_CHANNEL_ACCESS_TOKEN)
# 同 size 改寫為 B，再把 mtime_ns 偽造回與 A 完全相同（ctime 必不同）
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__TOKEN_B_CFG__)
os.utime(cfg_path, ns=(1700000000100000000, 1700000000100000000))
cfg_b = sanitize_util.get_config()
assert cfg_b is not None and cfg_b.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_B_REPR__, cfg_b
print('FORGED_MTIME_LOADED_B', cfg_b.LINE_CHANNEL_ACCESS_TOKEN)
print('DONE')
"""
    script = (script.replace('__TOKEN_A_REPR__', repr(token_a))
                    .replace('__TOKEN_B_REPR__', repr(token_b))
                    .replace('__TOKEN_B_CFG__', repr(cfg_text(token_b))))
    script_path = os.path.join(tmp, 'run_forged_mtime.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert f'A_OK {token_a}' in r.stdout
    assert f'FORGED_MTIME_LOADED_B {token_b}' in r.stdout
    assert 'DONE' in r.stdout


def test_log_backup_permissions_chmod_0600_on_startup_subprocess():
    # Phase 3 E：排程器啟動時既有 .1/.2 備份一併 chmod 0600
    tmp = tempfile.mkdtemp()
    log_path = os.path.join(tmp, 'schedule_log.log')
    for suffix in ('.1', '.2'):
        with open(log_path + suffix, 'w', encoding='utf-8') as f:
            f.write('old log backup\n')
        os.chmod(log_path + suffix, 0o644)
    env = {**os.environ, 'PYTHONPATH': child_root(),
           'SCHEDULER_LOG_PATH': log_path,
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    r = subprocess.run([sys.executable, '-c', "import run_schedule\nrun_schedule.initialize_cli()\nprint('imported')"],
                       cwd=tmp, env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'imported' in r.stdout
    for suffix in ('.1', '.2'):
        assert stat.S_IMODE(os.stat(log_path + suffix).st_mode) == 0o600, suffix


def test_config_first_sight_after_import_rewrite_subprocess():
    # Phase 3 double-review：子行程 import run_schedule（plain import config A 並 pin）後，
    # 在任何 sanitize/get_config/notify 呼叫之前改寫為 B；首次 notify 須以變更偵測
    # reload 到 B（舊 first-sight「僅記錄鍵」會回傳陳舊 A），且 sanitize 須遮 B。
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'
    token_b = token_a.replace('A', 'B').replace('1', '2')  # 等長 → size 不變（同秒同 size 判別）
    assert len(token_a) == len(token_b)
    _base_ns = 1700000000100000000  # 1700000000.1s

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    os.chmod(os.path.join(tmp, 'config.py'), 0o600)  # B4：真實檔案須 0600 才放行發送（重寫截斷同 inode 保留 mode）
    os.utime(os.path.join(tmp, 'config.py'), ns=(_base_ns, _base_ns))
    script = r"""
import os
import requests
captured = []
class Resp:
    status_code = 200
    text = '{"ok": true}'
    def json(self):
        return {'ok': True}
def fake_post(url, *a, **k):
    captured.append((url, k))
    return Resp()
requests.post = fake_post
import run_schedule
import py_compile
py_compile.compile(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py'),
                   doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
run_schedule.initialize_cli()
import importlib.util as _ilu
_cfg_path0 = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
print('PYC_EXISTS', os.path.exists(_ilu.cache_from_source(_cfg_path0)))
# 改寫為 B 發生在任何 sanitize/get_config/notify 呼叫之前
cfg_path = _cfg_path0
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__TOKEN_B_CFG__)
os.utime(cfg_path, ns=(1700000000500000000, 1700000000500000000))  # 同整數秒 +0.4s
try:
    os.remove(os.environ['SCHEDULER_STATE_PATH'])
except OSError:
    pass
run_schedule.notify_failure('job', 'detail first sight B')
print('AUTH', captured[-1][1]['headers']['Authorization'] if captured else 'NONE')
print('CALLS', len(captured))
import sanitize_util
print('SANITIZED', sanitize_util.sanitize('leaked ' + __TOKEN_B__ + ' end'))
"""
    script = (script.replace('__TOKEN_B_CFG__', repr(cfg_text(token_b)))
                    .replace('__TOKEN_B__', repr(token_b)))
    script_path = os.path.join(tmp, 'run_first_sight.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'PYC_EXISTS True' in r.stdout, r.stdout
    auth_line = next(line for line in r.stdout.splitlines() if line.startswith('AUTH'))
    assert token_b in auth_line and token_a not in auth_line, auth_line
    assert 'CALLS 1' in r.stdout
    sanitized_line = next(line for line in r.stdout.splitlines() if line.startswith('SANITIZED'))
    assert token_b not in sanitized_line and '***' in sanitized_line, sanitized_line


def test_config_atomic_reload_failure_subprocess():
    # Phase 3 double-review：atomic reload 失敗時舊模組不被半套污染、get_config 回 None
    # fail-safe（notify 不送、sanitize 走樣式遮蔽）；刪檔後仍 None；寫入有效 C 後恢復並送出 C。
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'
    token_b = 'TOKEN_B_3333333333'
    token_c = 'TOKEN_C_4444444444'
    assert len(token_a) == len(token_b) == len(token_c)
    _base_ns = 1700000000100000000  # 1700000000.1s

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    # broken B 墊齊至與 A 相同 byte 長度：同秒同 size 下舊 loader 會誤用 A 的 .pyc，
    # 快照讀 source 才會執行到 raise（判別性）；token 亦等長。
    _broken_head = (
        f"LINE_CHANNEL_ACCESS_TOKEN = {token_b!r}\n"
        "raise RuntimeError('boom-broken-reload')\n"
    )
    _pad_len = len(cfg_text(token_a).encode('utf-8')) - len(_broken_head.encode('utf-8')) - 2
    assert _pad_len >= 0
    broken_b = _broken_head + '#' + ('x' * _pad_len) + '\n'
    assert len(broken_b.encode('utf-8')) == len(cfg_text(token_a).encode('utf-8'))
    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    os.chmod(os.path.join(tmp, 'config.py'), 0o600)  # B4：真實檔案須 0600 才放行發送（重寫截斷同 inode 保留 mode）
    os.utime(os.path.join(tmp, 'config.py'), ns=(_base_ns, _base_ns))
    script = r"""
import os
import sys
import requests
captured = []
class Resp:
    status_code = 200
    text = '{"ok": true}'
    def json(self):
        return {'ok': True}
def fake_post(url, *a, **k):
    captured.append((url, k))
    return Resp()
requests.post = fake_post
import sanitize_util, run_schedule
import py_compile
py_compile.compile(os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py'),
                   doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
run_schedule.initialize_cli()

def reset_state():
    try:
        os.remove(os.environ['SCHEDULER_STATE_PATH'])
    except OSError:
        pass

def set_time(path, ns_value):
    os.utime(path, ns=(ns_value, ns_value))

cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
cfg0 = sanitize_util.get_config()
assert cfg0 is not None and cfg0.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__, cfg0
print('A_OK', cfg0.LINE_CHANNEL_ACCESS_TOKEN)
import importlib.util as _ilu
print('PYC_EXISTS', os.path.exists(_ilu.cache_from_source(cfg_path)))
# 改寫為「先賦值 token 再 raise」的 B：atomic reload 失敗時舊 __dict__ 不得被污染
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__BROKEN_B_CFG_REPR__)
set_time(cfg_path, 1700000000500000000)  # 同整數秒 +0.4s、同 size（mtime_ns 變更）
reset_state()
assert sanitize_util.get_config() is None
print('B_GET_NONE')
assert sys.modules['config'].LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__
print('B_ATOMIC_UNTOUCHED')
run_schedule.notify_failure('job', 'detail broken B')
print('B_CALLS', len(captured))
assert len(captured) == 0
out = sanitize_util.sanitize('GMAIL_PASSWORD=' + __TOKEN_B_REPR__)
print('B_SANITIZED', out)
assert __TOKEN_B_REPR__ not in out and '***' in out
# 刪檔：鍵消失，但 reload-fail 鍵檢查在前，get_config 仍為 None（不回舊模組）
os.remove(cfg_path)
reset_state()
assert sanitize_util.get_config() is None
print('DEL_GET_NONE')
run_schedule.notify_failure('job', 'detail deleted config')
print('DEL_CALLS', len(captured))
assert len(captured) == 0
# 寫入有效 C（新鍵）：get_config 恢復 C 值，notify 以 C 送出（刪後重建須重新 chmod 0600）
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__TOKEN_C_CFG_REPR__)
os.chmod(cfg_path, 0o600)
set_time(cfg_path, 1700000000900000000)  # 同整數秒 +0.8s、同 size
cfg_c = sanitize_util.get_config()
assert cfg_c is not None and cfg_c.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_C_REPR__, cfg_c
print('C_OK', cfg_c.LINE_CHANNEL_ACCESS_TOKEN)
reset_state()
run_schedule.notify_failure('job', 'detail C recovered')
print('C_CALLS', len(captured))
print('C_AUTH', captured[-1][1]['headers']['Authorization'] if captured else 'NONE')
assert len(captured) == 1 and __TOKEN_C_REPR__ in captured[-1][1]['headers']['Authorization']
print('DONE')
"""
    script = (script.replace('__TOKEN_A_REPR__', repr(token_a))
                    .replace('__TOKEN_B_REPR__', repr(token_b))
                    .replace('__TOKEN_C_REPR__', repr(token_c))
                    .replace('__BROKEN_B_CFG_REPR__', repr(broken_b))
                    .replace('__TOKEN_C_CFG_REPR__', repr(cfg_text(token_c))))
    script_path = os.path.join(tmp, 'run_atomic_failure.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'PYC_EXISTS True' in r.stdout, r.stdout
    assert f'A_OK {token_a}' in r.stdout
    assert 'B_GET_NONE' in r.stdout and 'B_ATOMIC_UNTOUCHED' in r.stdout
    assert 'B_CALLS 0' in r.stdout
    sanitized_line = next(line for line in r.stdout.splitlines() if line.startswith('B_SANITIZED'))
    assert token_b not in sanitized_line and '***' in sanitized_line, sanitized_line
    assert 'DEL_GET_NONE' in r.stdout and 'DEL_CALLS 0' in r.stdout
    assert f'C_OK {token_c}' in r.stdout
    assert 'C_CALLS 1' in r.stdout
    auth_line = next(line for line in r.stdout.splitlines() if line.startswith('C_AUTH'))
    assert token_c in auth_line and token_a not in auth_line and token_b not in auth_line, auth_line
    assert 'DONE' in r.stdout


def test_config_deleted_after_success_fail_closed_then_recreate_subprocess():
    # Round-2 Phase 4：成功載入並釘選後刪除 config.py → get_config() None、
    # notify_failure 送 0、sanitize 退回樣式遮蔽（情境鍵值遮蔽）；重建有效 C
    # （新 mtime）後恢復並以 C 送出；再換成目錄 → get_config() 仍 None。
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'
    token_c = token_a.replace('A', 'C').replace('1', '4')
    assert len(token_a) == len(token_c)
    _base_ns = 1700000000100000000  # 1700000000.1s

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    os.utime(os.path.join(tmp, 'config.py'), ns=(_base_ns, _base_ns))
    script = r"""
import os
import requests
captured = []
class Resp:
    status_code = 200
    text = '{"ok": true}'
    def json(self):
        return {'ok': True}
def fake_post(url, *a, **k):
    captured.append((url, k))
    return Resp()
requests.post = fake_post
import sanitize_util, run_schedule
run_schedule.initialize_cli()

def reset_state():
    try:
        os.remove(os.environ['SCHEDULER_STATE_PATH'])
    except OSError:
        pass

cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
cfg0 = sanitize_util.get_config()
assert cfg0 is not None and cfg0.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__, cfg0
print('A_OK', cfg0.LINE_CHANNEL_ACCESS_TOKEN)
# 刪除後：fail-closed（不回舊模組）、notify 送 0、sanitize 以樣式遮蔽情境 token
os.remove(cfg_path)
reset_state()
assert sanitize_util.get_config() is None
print('DEL_GET_NONE')
run_schedule.notify_failure('job', 'detail deleted after success')
print('DEL_CALLS', len(captured))
assert len(captured) == 0
out = sanitize_util.sanitize('GMAIL_PASSWORD=' + __TOKEN_A_REPR__)
print('DEL_SANITIZED', out)
assert __TOKEN_A_REPR__ not in out and '***' in out
# Round-2 Phase 5 LOW-1：刪除後 get_config() 仍為 None（發送閘門不變、notify 已送 0），
# 但 sanitize 退回最後可用模組作精確遮蔽：裸露 token（無情境鍵可樣式遮蔽）亦須遮為 ***
bare_out = sanitize_util.sanitize('bare ' + __TOKEN_A_REPR__ + ' end')
print('DEL_BARE_SANITIZED', bare_out)
assert __TOKEN_A_REPR__ not in bare_out and '***' in bare_out
assert sanitize_util.get_config() is None
# 重建有效 C（新 mtime_ns）：get_config 恢復 C、notify 以 C 送出（刪後重建須重新 chmod 0600）
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__TOKEN_C_CFG_REPR__)
os.chmod(cfg_path, 0o600)
os.utime(cfg_path, ns=(1700000000500000000, 1700000000500000000))
cfg_c = sanitize_util.get_config()
assert cfg_c is not None and cfg_c.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_C_REPR__, cfg_c
print('C_OK', cfg_c.LINE_CHANNEL_ACCESS_TOKEN)
reset_state()
run_schedule.notify_failure('job', 'detail C recreated')
print('C_CALLS', len(captured))
print('C_AUTH', captured[-1][1]['headers']['Authorization'] if captured else 'NONE')
assert len(captured) == 1 and __TOKEN_C_REPR__ in captured[-1][1]['headers']['Authorization']
# 換成目錄：get_config() 仍 None（非一般檔案，快照讀取拒絕）
os.remove(cfg_path)
os.mkdir(cfg_path)
os.utime(cfg_path, ns=(1700000000900000000, 1700000000900000000))
assert sanitize_util.get_config() is None
print('DIR_GET_NONE')
reset_state()
run_schedule.notify_failure('job', 'detail config is directory')
print('DIR_CALLS', len(captured))
assert len(captured) == 1
print('DONE')
"""
    script = (script.replace('__TOKEN_A_REPR__', repr(token_a))
                    .replace('__TOKEN_C_REPR__', repr(token_c))
                    .replace('__TOKEN_C_CFG_REPR__', repr(cfg_text(token_c))))
    script_path = os.path.join(tmp, 'run_deleted_config.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert f'A_OK {token_a}' in r.stdout
    assert 'DEL_GET_NONE' in r.stdout and 'DEL_CALLS 0' in r.stdout
    sanitized_line = next(line for line in r.stdout.splitlines() if line.startswith('DEL_SANITIZED'))
    assert token_a not in sanitized_line and '***' in sanitized_line, sanitized_line
    bare_line = next(line for line in r.stdout.splitlines() if line.startswith('DEL_BARE_SANITIZED'))
    assert token_a not in bare_line and '***' in bare_line, bare_line
    assert f'C_OK {token_c}' in r.stdout
    assert 'C_CALLS 1' in r.stdout
    auth_line = next(line for line in r.stdout.splitlines() if line.startswith('C_AUTH'))
    assert token_c in auth_line and token_a not in auth_line, auth_line
    assert 'DIR_GET_NONE' in r.stdout and 'DIR_CALLS 1' in r.stdout
    assert 'DONE' in r.stdout


def test_config_chmod000_after_success_fail_closed_then_restore_subprocess():
    # Round-2 Phase 4：成功載入後 chmod 000 → get_config() None（fail-closed）；
    # 恢復 600（mtime/size 未變）→ ok 鍵相同直接恢復回傳模組。root 可繞過權限，跳過。
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        if not os.environ.get('PYTEST_CURRENT_TEST'):
            return
        try:
            import pytest
        except Exception:
            return
        pytest.skip('euid==0 時 chmod 000 無法阻擋讀取')
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    script = r"""
import os
import sanitize_util, run_schedule
run_schedule.initialize_cli()
cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
cfg0 = sanitize_util.get_config()
assert cfg0 is not None and cfg0.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__, cfg0
print('A_OK', cfg0.LINE_CHANNEL_ACCESS_TOKEN)
os.chmod(cfg_path, 0o000)
try:
    assert sanitize_util.get_config() is None
    print('CHMOD000_GET_NONE')
finally:
    os.chmod(cfg_path, 0o600)
cfg_r = sanitize_util.get_config()
assert cfg_r is not None and cfg_r.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__, cfg_r
print('RESTORED_OK', cfg_r.LINE_CHANNEL_ACCESS_TOKEN)
print('DONE')
"""
    script = script.replace('__TOKEN_A_REPR__', repr(token_a))
    script_path = os.path.join(tmp, 'run_chmod000_config.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert f'A_OK {token_a}' in r.stdout
    assert 'CHMOD000_GET_NONE' in r.stdout
    assert f'RESTORED_OK {token_a}' in r.stdout
    assert 'DONE' in r.stdout
    try:
        os.chmod(os.path.join(tmp, 'config.py'), 0o600)
    except OSError:
        pass


def test_get_config_ok_key_no_read_bits_fail_closed_with_access_true():
    # Round-2 Phase 5 LOW-2：ok-key 分支須另驗 mode 讀位（0o444）——即使
    # os.access(R_OK) 回 True（root 繞過權限，模擬之），mode & 0o444 == 0 仍須
    # fail-closed 回 None。若移除該讀位檢查，本測試（access 被 patch 為 True）必失敗。
    # 非 root 的真實 chmod 000 子行程測試（上方）不受影響、仍須通過。
    import importlib.util as _ilu
    import types as _types
    import sanitize_util
    tmp = tempfile.mkdtemp()
    cfg_path = os.path.join(tmp, 'config.py')
    with open(cfg_path, 'w', encoding='utf-8') as f:
        f.write("LINE_CHANNEL_ACCESS_TOKEN = 'TOKEN_A_1111111111'\n"
                "LINE_USER_ID = 'U' + '0' * 32\n")
    os.chmod(cfg_path, 0o000)
    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    _global_names = ('_config_ok_key', '_config_reload_fail_key', '_config_origin',
                     '_config_origin_module', '_last_good_config_module', '_config_fail_key')
    saved_globals = {k: getattr(sanitize_util, k, None) for k in _global_names}
    real_access = os.access
    module = _types.ModuleType('config')
    module.__file__ = cfg_path
    module.__spec__ = _ilu.spec_from_file_location('config', cfg_path)
    module.LINE_CHANNEL_ACCESS_TOKEN = 'TOKEN_A_1111111111'
    try:
        sys.modules['config'] = module
        sanitize_util._config_ok_key = sanitize_util._stat_key(cfg_path)
        assert sanitize_util._config_ok_key is not None
        sanitize_util._config_reload_fail_key = None
        sanitize_util._config_origin = cfg_path
        sanitize_util._config_origin_module = module
        os.access = lambda *a, **k: True  # root 模擬：access 回 True 也不得放行無讀位檔案
        assert sanitize_util.get_config() is None
    finally:
        os.access = real_access
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        for _k, _v in saved_globals.items():
            setattr(sanitize_util, _k, _v)
        try:
            os.chmod(cfg_path, 0o600)
        except OSError:
            pass


def test_config_chmod000_reload_path_no_exec_with_access_true():
    # Round-2 Phase 5b：chmod 000 改變 ctime_ns → 檔案鍵變更，走 reload
    # 路徑（非 ok-key 分支），快照須在 exec 前以 mode 讀位拒絕（counter
    # 不得增加）。os.access 強制 True 模擬 root 的 access 繞過；非 root
    # 子行程另以暫時補權限開 fd、隨即還原 000 的 os.open 包裝模擬
    # CAP_DAC_OVERRIDE 的成功 open（fstat 仍見 mode 000）。移除快照
    # mode 檢查時，模擬 open 成功後將 exec 執行設定檔（counter 2、
    # get_config 非 None），本測試必失敗。
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'
    counter_path = os.path.join(tmp, 'counter.txt')

    def cfg_text(token):
        return (
            f"with open({counter_path!r}, 'a', encoding='utf-8') as _cf:\n"
            "    _cf.write('x\\n')\n"
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            "LINE_USER_ID = 'U' + '0' * 32\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    script = r"""
import os
import sanitize_util, run_schedule
run_schedule.initialize_cli()
cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
counter_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'counter.txt')
def exec_count():
    try:
        with open(counter_path, encoding='utf-8') as f:
            return len(f.read().splitlines())
    except OSError:
        return 0
cfg0 = sanitize_util.get_config()
assert cfg0 is not None and cfg0.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__, cfg0
assert exec_count() == 1, exec_count()
print('INIT_OK 1')
os.chmod(cfg_path, 0o000)  # ctime 變更 -> 鍵變更，走 reload 路徑（非 ok-key）
_real_access = os.access
_real_open = os.open
def _root_sim_open(path, flags, mode=0o777, **kwargs):
    # 模擬 CAP_DAC_OVERRIDE：暫補讀權限開 fd 後立即還原 000，fstat 仍見 000
    if isinstance(path, (str, bytes, os.PathLike)) and os.path.abspath(path) == cfg_path:
        os.chmod(cfg_path, 0o600)
        try:
            return _real_open(cfg_path, flags, mode, **kwargs)
        finally:
            os.chmod(cfg_path, 0o000)
    return _real_open(path, flags, mode, **kwargs)
os.access = lambda *a, **k: True
os.open = _root_sim_open
try:
    _result = sanitize_util.get_config()
finally:
    os.access = _real_access
    os.open = _real_open
assert _result is None, _result
assert exec_count() == 1, exec_count()
print('CHMOD000_RELOAD_REJECTED 1')
os.chmod(cfg_path, 0o600)  # ctime 再次變更 -> 重新 reload 應成功（counter 2）
cfg_r = sanitize_util.get_config()
assert cfg_r is not None and cfg_r.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__, cfg_r
assert exec_count() == 2, exec_count()
print('RECOVERED_OK 2')
print('DONE')
"""
    script = script.replace('__TOKEN_A_REPR__', repr(token_a))
    script_path = os.path.join(tmp, 'run_chmod000_reload.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    try:
        r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                           capture_output=True, text=True, timeout=30)
        assert r.returncode == 0, r.stderr
        assert 'INIT_OK 1' in r.stdout
        assert 'CHMOD000_RELOAD_REJECTED 1' in r.stdout
        assert 'RECOVERED_OK 2' in r.stdout
        assert 'DONE' in r.stdout
    finally:
        try:
            os.chmod(os.path.join(tmp, 'config.py'), 0o600)
        except OSError:
            pass


def test_config_fifo_after_success_fail_closed_subprocess():
    # Round-2 Phase 4 double-review BLOCKING 1：成功載入後 config.py 換成 FIFO
    # （直接路徑與 symlink 指向 FIFO 兩階段）→ get_config() 須在逾時內回 None
    # fail-closed（O_NONBLOCK 開啟後經 S_ISREG 拒絕，不得如舊 O_RDONLY 阻塞）、
    # notify_failure 送 0 次。
    if not hasattr(os, 'mkfifo'):
        return
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    script = r"""
import os
import requests
captured = []
class Resp:
    status_code = 200
    text = '{"ok": true}'
    def json(self):
        return {'ok': True}
def fake_post(url, *a, **k):
    captured.append((url, k))
    return Resp()
requests.post = fake_post
import sanitize_util, run_schedule
run_schedule.initialize_cli()

def reset_state():
    try:
        os.remove(os.environ['SCHEDULER_STATE_PATH'])
    except OSError:
        pass

cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
cfg0 = sanitize_util.get_config()
assert cfg0 is not None and cfg0.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A_REPR__, cfg0
print('A_OK', cfg0.LINE_CHANNEL_ACCESS_TOKEN)
# 直接 FIFO：get_config() 須不阻塞地回 None、notify 送 0
os.remove(cfg_path)
os.mkfifo(cfg_path)
assert sanitize_util.get_config() is None
print('FIFO_GET_NONE')
reset_state()
run_schedule.notify_failure('job', 'detail fifo config')
print('FIFO_CALLS', len(captured))
assert len(captured) == 0
# symlink 指向 FIFO target：同樣回 None、notify 仍送 0
fifo_target = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fifo_target')
os.mkfifo(fifo_target)
os.remove(cfg_path)
os.symlink(fifo_target, cfg_path)
assert sanitize_util.get_config() is None
print('SYMLINK_FIFO_GET_NONE')
reset_state()
run_schedule.notify_failure('job', 'detail symlink to fifo config')
print('SYMLINK_FIFO_CALLS', len(captured))
assert len(captured) == 0
print('DONE')
"""
    script = script.replace('__TOKEN_A_REPR__', repr(token_a))
    script_path = os.path.join(tmp, 'run_fifo_config.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert f'A_OK {token_a}' in r.stdout
    assert 'FIFO_GET_NONE' in r.stdout and 'FIFO_CALLS 0' in r.stdout
    assert 'SYMLINK_FIFO_GET_NONE' in r.stdout and 'SYMLINK_FIFO_CALLS 0' in r.stdout
    assert 'DONE' in r.stdout


def test_notify_failure_mid_send_delete_stops_telegram_subprocess():
    # Round-2 Phase 5：LINE 送出期間刪除 config.py 並回 200 → 下一管道（Email）前
    # 再查 get_config() 為 None，須略過剩餘管道（僅 1 次 post）、記固定 config event，
    # 且 LINE 已送達的 sent 使冷卻照常落盤（load_alert_ts > 0）。
    # adapter 在 Email 與 Telegram 前都會再查；若移除再查，陳舊 config 的憑證將繼續送出。
    tmp = tempfile.mkdtemp()
    token_c = 'TOKEN_C_4444444444'
    tg_token = '123456789:AAFakeTokenForTests_0123456789'

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            f"TELEGRAM_BOT_TOKEN = {tg_token!r}\nTELEGRAM_CHAT_ID = '123456789'\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_c))
    os.chmod(os.path.join(tmp, 'config.py'), 0o600)  # B4：真實檔案須 0600 才放行發送
    script = r"""
import os
import requests
captured = []
cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')
class Resp:
    status_code = 200
    text = '{"ok": true}'
    def json(self):
        return {'ok': True}
def fake_post(url, *a, **k):
    captured.append((url, k))
    if 'api.line.me' in url:
        os.remove(cfg_path)  # LINE 送出期間 config 失效
    return Resp()
requests.post = fake_post
import run_schedule
run_schedule.initialize_cli()
run_schedule.notify_failure('job', 'detail mid-send delete')
print('CALLS', len(captured))
for _url, _kwargs in captured:
    print('URL', _url)
print('COOLDOWN_POSITIVE', run_schedule.load_alert_ts() > 0)
print('DONE')
"""
    script_path = os.path.join(tmp, 'run_mid_send_delete.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root())),
           'SCHEDULER_LOG_PATH': os.path.join(tmp, 'schedule_log.log'),
           'SCHEDULER_STATE_PATH': os.path.join(tmp, '.scheduler_state.json')}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'CALLS 1' in r.stdout, r.stdout
    assert 'api.line.me' in r.stdout and 'api.telegram.org' not in r.stdout, r.stdout
    assert 'COOLDOWN_POSITIVE True' in r.stdout, r.stdout
    combined = r.stdout + r.stderr
    assert 'channel=config outcome=stopped level=warning' in combined, (r.stdout, r.stderr)
    assert '通知設定已失效' not in combined, (r.stdout, r.stderr)
    assert 'DONE' in r.stdout


def test_job_timeout_seconds_equals_compute_and_600_under_fake_config():
    # Phase 4f：模組常數須與即時推導一致；在 conftest 假 config（2 天／2 來源／延遲 0，N3 地板下有效延遲為 0.3）下推導值仍低於下限，故為下限 600
    saved = _save_attrs(fake_config, ('START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        fake_config.START_DATE = '2027-01-01'
        fake_config.END_DATE = '2027-01-02'  # 共 2 天
        fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
        fake_config.REQUEST_DELAY_SECONDS = 0
        assert run_schedule.JOB_TIMEOUT_SECONDS == 600
        assert run_schedule._compute_job_timeout_seconds() == 600
        assert run_schedule.JOB_TIMEOUT_SECONDS == run_schedule._compute_job_timeout_seconds()
    finally:
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)


def test_schedule_registration_exactly_one_job_with_interval():
    # Phase 4g：驅動 main()（patched run_pending 以 KeyboardInterrupt 退出）後，
    # schedule.jobs 恰有一個 job，interval == INTERVAL_MINUTES（分鐘單位）、job_func 為 run_schedule.job
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    saved_reschedule_state = _save_reschedule_state()  # 保存警告抑制／pending 初值，finally 精確還原
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_run_script = run_schedule.run_script
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    during_jobs = []

    def ki_pending(*a, **k):
        during_jobs[:] = list(run_schedule.schedule.jobs)  # 退出清理前捕捉 during registry
        raise KeyboardInterrupt

    def ki_sleep(s):
        raise KeyboardInterrupt

    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        # 只 patch run_script 為 no-op：啟動時的 job() 不打子行程，
        # 但 main 註冊的仍是真正的 run_schedule.job 函式本體
        run_schedule.run_script = lambda *a, **k: None
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = ki_sleep
        try:
            run_schedule.main()
            raise AssertionError('main should have exited via KeyboardInterrupt path')
        except SystemExit as e:
            assert e.code == 0
        assert len(during_jobs) == 1  # 退出清理前恰註冊 1 筆（原斷言改於 KI hook 內驗證）
        registered = during_jobs[0]
        assert registered.interval == run_schedule.INTERVAL_MINUTES
        assert str(registered.unit) == 'minutes'
        job_func = getattr(registered.job_func, 'func', registered.job_func)
        assert job_func is run_schedule.job
        assert run_schedule.schedule.jobs == []  # StageB：main 退出 finally 已摘除本次新增 job
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        _restore_reschedule_state(saved_reschedule_state)  # 還原保存的警告抑制／pending 初值，避免跨測污染
        run_schedule.run_script = real_run_script
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_first_registration_failure_falls_back_to_60():
    # Stage 2 C（選 4(a) 防禦式容錯）：main 首次註冊拋 RuntimeError → 只記類別名 log
    # （不印原始訊息機密）並以 60 分鐘改註冊成功；斷言 every 呼叫 [30, 60]、註冊恰 1 筆且 interval 60，
    # 初始 job 仍恰執行 1 次（run_pending 以 KeyboardInterrupt 收尾）
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    saved_reschedule_state = _save_reschedule_state()  # 保存警告抑制／pending 初值，finally 精確還原
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    every_calls = []
    job_calls = []
    during_jobs = []

    def flaky_every(interval):
        every_calls.append(interval)
        if len(every_calls) == 1:
            raise RuntimeError('first-registration-boom-secret-value')
        return real_every(interval)

    def ki_pending(*a, **k):
        during_jobs[:] = list(run_schedule.schedule.jobs)  # 退出清理前捕捉 during registry
        raise KeyboardInterrupt

    def ki_sleep(s):
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule.INTERVAL_MINUTES = 30  # 與 fallback 60 區分，釘選改註冊間隔
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = flaky_every
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = ki_sleep
        try:
            run_schedule.main()
            raise AssertionError('main should have exited via KeyboardInterrupt path')
        except SystemExit as e:
            assert e.code == 0
        # every_calls 恰 [30, 60] 同時釘住 current_interval 已切至 60：主迴圈首輪 _maybe_reschedule
        # 讀假快照（缺鍵→60），須與 current_interval=60 相同才不會再 every(60) 重註冊
        # （若 current_interval 仍為 30，首輪將觸發第三次 every(60) 註冊而使序列變 [30, 60, 60]）。
        assert every_calls == [30, 60]
        assert len(job_calls) == 1
        assert len(during_jobs) == 1  # 退出清理前恰 fallback 註冊 1 筆
        registered = during_jobs[0]
        assert registered.interval == 60
        assert str(registered.unit) == 'minutes'
        assert run_schedule.schedule.jobs == []  # StageB：退出 finally 已摘除 fallback job
        log_text = '\n'.join(records)
        assert 'RuntimeError' in log_text and '60' in log_text
        assert 'first-registration-boom-secret-value' not in log_text
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        _restore_reschedule_state(saved_reschedule_state)  # 還原保存的警告抑制／pending 初值，避免跨測污染
        _stop_log_capture(handler, saved_level)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_first_registration_systemexit_falls_back_to_60():
    # Stage 2 P2-1：main 首次註冊拋 SystemExit（含機密字串碼）→ 亦應 fallback 60 註冊成功；
    # 最終逸出碼為迴圈 KeyboardInterrupt 路徑的 sys.exit(0)，不得是首次註冊的機密碼；
    # log 只含 SystemExit 類別名、機密字串不得入 log。複製 C 測 setup（INTERVAL=30 與 fallback 60 區分）。
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    saved_reschedule_state = _save_reschedule_state()  # 保存警告抑制／pending 初值，finally 精確還原
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    every_calls = []
    job_calls = []

    during_jobs = []

    def flaky_every(interval):
        every_calls.append(interval)
        if len(every_calls) == 1:
            raise SystemExit('FIRST_REG_SECRET_CODE')
        return real_every(interval)

    def ki_pending(*a, **k):
        during_jobs[:] = list(run_schedule.schedule.jobs)  # 退出清理前捕捉 during registry
        raise KeyboardInterrupt

    def ki_sleep(s):
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule.INTERVAL_MINUTES = 30  # 與 fallback 60 區分，釘選改註冊間隔
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = flaky_every
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = ki_sleep
        try:
            run_schedule.main()
            raise AssertionError('main should have exited via KeyboardInterrupt path')
        except SystemExit as e:
            assert e.code == 0  # KI 退出路徑（run_main 模式）的 sys.exit(0)
            assert e.code != 'FIRST_REG_SECRET_CODE'
        assert every_calls == [30, 60]
        assert len(job_calls) == 1
        assert len(during_jobs) == 1  # 退出清理前恰 fallback 註冊 1 筆
        registered = during_jobs[0]
        assert registered.interval == 60
        assert str(registered.unit) == 'minutes'
        assert getattr(registered.job_func, 'func', registered.job_func) is run_schedule.job
        assert run_schedule.schedule.jobs == []  # StageB：退出 finally 已摘除 fallback job
        log_text = '\n'.join(records)
        assert 'SystemExit' in log_text and '60' in log_text
        assert 'FIRST_REG_SECRET_CODE' not in log_text
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        _restore_reschedule_state(saved_reschedule_state)  # 還原保存的警告抑制／pending 初值，避免跨測污染
        _stop_log_capture(handler, saved_level)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def _run_first_registration_fallback_survives_logger_failure_case(logger_failure):
    # Stage 2 P2-2 共用本體：首次註冊拋含機密 RuntimeError、fallback 的 logger.error
    # 依 logger_failure 參數改拋 RuntimeError／SystemExit（patch.object context 於離開時
    # 以 finally 語意還原 logger.error），內層 logger try 應吞掉 logger 例外並續以 60 註冊。
    from unittest.mock import patch
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    saved_reschedule_state = _save_reschedule_state()  # 保存警告抑制／pending 初值，finally 精確還原
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    every_calls = []
    job_calls = []
    logger_attempts = []

    def flaky_every(interval):
        every_calls.append(interval)
        if len(every_calls) == 1:
            raise RuntimeError('first-registration-boom-secret-value')
        return real_every(interval)

    def raising_error(message, *_a, **_k):
        logger_attempts.append(message)
        if logger_failure == 'systemexit':
            raise SystemExit(9)
        raise RuntimeError('logger.error failed')

    during_jobs = []

    def ki_pending(*a, **k):
        during_jobs[:] = list(run_schedule.schedule.jobs)  # 退出清理前捕捉 during registry
        raise KeyboardInterrupt

    def ki_sleep(s):
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule.INTERVAL_MINUTES = 30  # 與 fallback 60 區分，釘選改註冊間隔
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = flaky_every
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = ki_sleep
        exit_code = None
        with patch.object(run_schedule.logger, 'error', raising_error):
            try:
                run_schedule.main()
            except SystemExit as e:
                exit_code = e.code
        # patch.object 已還原 logger.error（with 的 finally 語意）；能走到此處斷言本身即證
        # logger 例外未外拋、無 traceback 逸出（logger 故障時 log 記錄無從寫入，機密不入 log
        # 改以 attempted 訊息＋records 雙重檢查，見下）。
        assert exit_code == 0  # KI 退出路徑的 sys.exit(0)；logger 例外未遮蔽原始註冊路徑
        assert every_calls == [30, 60]
        assert len(job_calls) == 1
        assert len(during_jobs) == 1  # 退出清理前恰 fallback 註冊 1 筆
        registered = during_jobs[0]
        assert registered.interval == 60
        assert str(registered.unit) == 'minutes'
        assert getattr(registered.job_func, 'func', registered.job_func) is run_schedule.job
        assert run_schedule.schedule.jobs == []  # StageB：退出 finally 已摘除 fallback job
        assert len(logger_attempts) == 1  # 僅首次註冊 fallback 嘗試記錄一次
        attempted = str(logger_attempts[0])
        assert 'RuntimeError' in attempted and '60' in attempted
        assert 'first-registration-boom-secret-value' not in attempted
        log_text = '\n'.join(records)
        assert 'first-registration-boom-secret-value' not in log_text
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        _restore_reschedule_state(saved_reschedule_state)  # 還原保存的警告抑制／pending 初值，避免跨測污染
        _stop_log_capture(handler, saved_level)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


@pytest.mark.parametrize('logger_failure', [
    pytest.param('runtimeerror', id='logger-runtimeerror'),
    pytest.param('systemexit', id='logger-systemexit'),
])
def test_main_first_registration_fallback_survives_logger_failure(logger_failure):
    # Stage 2 P2-2：pytest 下 parametrize 拆 RuntimeError／SystemExit 兩節點（同一斷言本體）；
    # 直接執行路徑由 run_all 展開 parametrize 案例逐一呼叫（見 run_all），與 pytest 兩節點對齊
    _run_first_registration_fallback_survives_logger_failure_case(logger_failure)


def test_main_first_registration_fallback_self_heals_to_snapshot_30():
    # Stage 2 P3-1：首次註冊失敗 fallback 60 僅為保證註冊的基線；下一輪 _maybe_reschedule
    # 讀快照 30（與 current_interval=60 不同）→ 以 30 重註冊並 cancel 60 舊 job（自癒），
    # every 序列 [30（首次失敗）, 60（fallback）, 30（自癒）]、registry 僅餘 30 一筆。
    import sanitize_util
    import types
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_get_config = sanitize_util.get_config
    real_last_good_timeout = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_jobs = list(run_schedule.schedule.jobs)
    saved_reschedule_state = _save_reschedule_state()
    every_calls = []
    job_calls = []
    during_jobs = []

    def flaky_every(interval):
        every_calls.append(interval)
        if len(every_calls) == 1:
            raise RuntimeError('first-registration-boom-secret-value')
        return real_every(interval)

    def ki_pending(*a, **k):
        during_jobs[:] = list(run_schedule.schedule.jobs)  # 退出清理前捕捉 during registry
        raise KeyboardInterrupt

    def ki_sleep(s):
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS = None
        run_schedule._RUN_LOCK_FD = None
        run_schedule.INTERVAL_MINUTES = 30  # 與 fallback 60 區分，釘選改註冊間隔
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = flaky_every
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = ki_sleep
        sanitize_util.get_config = lambda: types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        try:
            run_schedule.main()
            raise AssertionError('main should have exited via KeyboardInterrupt path')
        except SystemExit as e:
            assert e.code == 0
        assert every_calls == [30, 60, 30]
        assert len(job_calls) == 1
        assert len(during_jobs) == 1  # 退出清理前 registry 僅餘自癒 30 一筆
        registered = during_jobs[0]
        assert registered.interval == 30
        assert str(registered.unit) == 'minutes'
        assert getattr(registered.job_func, 'func', registered.job_func) is run_schedule.job
        assert run_schedule.schedule.jobs == []  # StageB：退出 finally 已摘除自癒 job
        log_text = '\n'.join(records)
        assert 'RuntimeError' in log_text and '60' in log_text
        assert 'first-registration-boom-secret-value' not in log_text
    finally:
        _stop_log_capture(handler, saved_level)
        sanitize_util.get_config = real_get_config
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = real_last_good_timeout
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_reschedule_state)
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def _set_both_notify_channels():
    fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
    fake_config.LINE_USER_ID = 'U' + '0' * 32
    fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
    fake_config.TELEGRAM_CHAT_ID = '123456789'


def test_notify_failure_line_500_telegram_ok_persists_cooldown():
    # Phase 4h：LINE HTTP 500 + Telegram 200 ok → 冷卻仍須持久化、不拋例外
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def mixed_post(url, *a, **k):
        calls.append(url)
        if 'api.line.me' in url:
            return _Resp(500, {'ok': False}, 'server error')
        return _Resp(200, {'ok': True})

    try:
        _set_both_notify_channels()
        requests.post = mixed_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-line500-tg-ok')  # 不得拋出
        assert result is None
        assert len(calls) == 2
        assert run_schedule.load_alert_ts() > 0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_telegram_raises_line_ok_persists_cooldown():
    # Phase 4h：Telegram post 拋例外 + LINE 200 → 冷卻仍須持久化、不拋例外
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    calls = []

    def mixed_post(url, *a, **k):
        calls.append(url)
        if 'api.telegram.org' in url:
            raise RuntimeError('telegram post boom')
        return _Resp(200, {'ok': True})

    try:
        _set_both_notify_channels()
        requests.post = mixed_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-line-ok-tg-raises')  # 不得拋出
        assert result is None
        assert len(calls) == 2
        assert run_schedule.load_alert_ts() > 0
    finally:
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_compute_timeout_env_true_space1_empty_caps_at_62_days():
    # Phase 4n：EZTRAVEL_ALLOW_LONG_RANGE 僅字面 '1' 放行；'true'／' 1'／'' 皆夾於 62 天（7826）
    saved = _save_attrs(sys.modules['config'], ['START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS'])
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        sys.modules['config'].START_DATE = '2020-01-01'
        sys.modules['config'].END_DATE = '2027-12-31'
        sys.modules['config'].RESOURCE_TYPES = ['Ct', 'EzTravel']
        sys.modules['config'].REQUEST_DELAY_SECONDS = 0.7
        for env_value in ('true', ' 1', ''):
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_value
            assert run_schedule._compute_job_timeout_seconds() == 7826, repr(env_value)
    finally:
        _restore_attrs(sys.modules['config'], saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)



def test_notify_failure_pre_send_recheck_real_config_origin():
    # P2-1：同一次失敗通知中 config 於 entry 後變寬時，發送前再驗證阻斷未開始的 send。
    # 真實 temp config.py (0600) + module __file__ origin（production-like），不靠 find_spec patch。
    import importlib.util
    import logging
    import shutil
    import sanitize_util
    _reset_state()
    tmp = tempfile.mkdtemp()
    config_path = os.path.join(tmp, 'config.py')
    config_src = """LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
LINE_USER_ID = 'U' + '0' * 32
TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
TELEGRAM_CHAT_ID = '123456789'
"""
    with open(config_path, 'w', encoding='utf-8') as f:
        f.write(config_src)
    os.chmod(config_path, 0o600)

    saved_module = sys.modules.get('config')
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    saved_ok_key = sanitize_util._config_ok_key
    saved_reload_fail_key = sanitize_util._config_reload_fail_key
    saved_fail_key = sanitize_util._config_fail_key
    saved_last_good = sanitize_util._last_good_config_module
    real_post = requests.post
    real_blocked = sanitize_util.config_permission_blocked
    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _Capture()
    run_schedule.logger.addHandler(handler)

    def _load_module():
        spec = importlib.util.spec_from_file_location('config', config_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules['config'] = mod
        sanitize_util.pin_loaded_config()
        return mod

    calls = []
    def counting_post(*a, **k):
        calls.append((a, k))
        return _Resp(200, {'ok': True})

    try:
        # Case A: entry 通過後、LINE post 前變寬 -> pre-send recheck 阻斷，零呼叫、不寫冷卻。
        _load_module()
        os.chmod(config_path, 0o600)
        _reset_state()
        calls.clear(); records.clear()
        n = {'i': 0}
        def wrapped_blocked_a(*a, **k):
            n['i'] += 1
            res = real_blocked(*a, **k)
            if n['i'] == 1:  # entry 通過後立刻變寬
                os.chmod(config_path, 0o644)
            return res
        sanitize_util.config_permission_blocked = wrapped_blocked_a
        requests.post = counting_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-before-line')
        assert result is None
        assert calls == [], calls
        assert run_schedule.load_alert_ts() == 0.0
        assert sum('chmod 600' in r and '阻斷' in r for r in records) == 1, records

        # Case B: LINE 送達成功後、Telegram post 前變寬 -> 只送 LINE，冷卻已落盤（sent True），Telegram 不送。
        _load_module()
        os.chmod(config_path, 0o600)
        _reset_state()
        calls.clear(); records.clear()
        n = {'i': 0}
        def wrapped_blocked_b(*a, **k):
            n['i'] += 1
            # 權限檢查呼叫序（LINE+Telegram 已設定、Email 未設定）：
            # 1=LINE 前 provider、2=LINE send gate、3=Email 前 provider、
            # 4=Telegram 前 provider（於此通過後把檔案變寬）、5=Telegram send gate 擋下。
            if n['i'] == 4:
                res = real_blocked(*a, **k)
                os.chmod(config_path, 0o644)
                return res
            return real_blocked()
        sanitize_util.config_permission_blocked = wrapped_blocked_b
        requests.post = counting_post
        result2 = run_schedule.notify_failure('機票爬蟲任務', 'detail-mid-telegram')
        assert result2 is None
        assert len(calls) == 1 and 'api.line.me' in calls[0][0][0], calls
        assert run_schedule.load_alert_ts() > 0
        assert sum('chmod 600' in r for r in records) == 1, records
        assert any('阻斷' in r for r in records), records
    finally:
        run_schedule.logger.removeHandler(handler)
        sanitize_util.config_permission_blocked = real_blocked
        requests.post = real_post
        if saved_module is None:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        sanitize_util._config_ok_key = saved_ok_key
        sanitize_util._config_reload_fail_key = saved_reload_fail_key
        sanitize_util._config_fail_key = saved_fail_key
        sanitize_util._last_good_config_module = saved_last_good
        shutil.rmtree(tmp, ignore_errors=True)
        _reset_state()




def test_notify_failure_systemexit_during_cooldown_save_does_not_propagate():
    # P2-A follow-up：已送達後若 save_alert_ts 也拋 SystemExit，不得外洩（僅記 log）
    import sanitize_util, types
    from unittest.mock import patch
    _reset_state()
    cfg = types.SimpleNamespace(
        LINE_CHANNEL_ACCESS_TOKEN='REAL_LINE_TOKEN_ABC_12345678901234567890',
        LINE_USER_ID='U' + '1' * 32,
        TELEGRAM_BOT_TOKEN='123456789:AAFakeTokenForTests_0123456789',
        TELEGRAM_CHAT_ID='123456789',
    )
    post_calls = []

    class R:
        status_code = 200
        text = '{"ok":true}'
        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        post_calls.append(url)
        return R()

    perm_calls = {'n': 0}
    def fake_perm(*_a, **_k):
        perm_calls['n'] += 1
        if perm_calls['n'] == 3:
            raise SystemExit('boom-after-line')
        return (False, None)

    def boom_save(_ts):
        raise SystemExit('save-boom')

    with patch.object(sanitize_util, 'get_config', return_value=cfg), \
         patch.object(sanitize_util, 'config_permission_blocked', side_effect=fake_perm), \
         patch.object(requests, 'post', side_effect=fake_post), \
         patch.object(run_schedule, 'save_alert_ts', side_effect=boom_save):
        run_schedule.notify_failure('job', 'detail')  # must not raise

    assert any('api.line.me' in u for u in post_calls)
    assert not any('api.telegram.org' in u for u in post_calls)
    _reset_state()

def test_notify_failure_blocks_when_config_version_changes_before_send():
    # P2-B：config 版本漂移（原子替換）時，發送前版本驗證阻斷未開始的 send，且不寫冷卻。
    import importlib.util, shutil, sanitize_util, types
    from unittest.mock import patch
    _reset_state()
    tmp = tempfile.mkdtemp()
    config_path = os.path.join(tmp, 'config.py')
    config_src = """LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
LINE_USER_ID = 'U' + '0' * 32
TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
TELEGRAM_CHAT_ID = '123456789'
"""
    with open(config_path, 'w', encoding='utf-8') as f:
        f.write(config_src)
    os.chmod(config_path, 0o600)
    saved_module = sys.modules.get('config')
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    saved_ok_key = sanitize_util._config_ok_key
    saved_reload_fail_key = sanitize_util._config_reload_fail_key
    saved_fail_key = sanitize_util._config_fail_key
    saved_last_good = sanitize_util._last_good_config_module
    real_post = requests.post
    try:
        spec = importlib.util.spec_from_file_location('config', config_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules['config'] = mod
        sanitize_util.pin_loaded_config()

        post_calls = []
        def fake_post(*a, **k):
            post_calls.append(a[0])
            return types.SimpleNamespace(status_code=200, text='{"ok":true}', json=lambda: {'ok': True})

        real_get = sanitize_util.get_config
        def get_then_replace():
            m = real_get()
            tmp2 = config_path + '.new'
            with open(tmp2, 'w', encoding='utf-8') as f:
                f.write(config_src + "\n# rotated\n")
            os.chmod(tmp2, 0o600)
            os.replace(tmp2, config_path)
            return m

        with patch.object(requests, 'post', side_effect=fake_post), \
             patch.object(sanitize_util, 'get_config', side_effect=get_then_replace):
            run_schedule.notify_failure('job', 'detail')

        assert post_calls == []
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        requests.post = real_post
        if saved_module is None:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        sanitize_util._config_ok_key = saved_ok_key
        sanitize_util._config_reload_fail_key = saved_reload_fail_key
        sanitize_util._config_fail_key = saved_fail_key
        sanitize_util._last_good_config_module = saved_last_good
        shutil.rmtree(tmp, ignore_errors=True)
        _reset_state()

def test_notify_failure_lazy_expected_version_after_provider_reload():
    # F2：版本鍵必須在 provider 首次 get_config() 之後才取樣。真實 0600 config 於
    # provider 首查「之前」被原子替換時，get_config 會 reload 並更新版本鍵；延遲取樣
    # 應以新鍵重驗（照常送出、寫冷卻、無版本漂移警告）；若 eager 取樣（入口即記舊鍵），
    # 會被自身 reload 誤判為漂移而阻斷，本測試即失敗。
    import importlib.util, logging, shutil, sanitize_util
    from unittest.mock import patch
    _reset_state()
    tmp = tempfile.mkdtemp()
    config_path = os.path.join(tmp, 'config.py')
    config_src = """LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
LINE_USER_ID = 'U' + '0' * 32
TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
TELEGRAM_CHAT_ID = '123456789'
"""
    with open(config_path, 'w', encoding='utf-8') as f:
        f.write(config_src)
    os.chmod(config_path, 0o600)
    saved_module = sys.modules.get('config')
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    saved_ok_key = sanitize_util._config_ok_key
    saved_reload_fail_key = sanitize_util._config_reload_fail_key
    saved_fail_key = sanitize_util._config_fail_key
    saved_last_good = sanitize_util._last_good_config_module
    real_post = requests.post
    records = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = _Capture()
    run_schedule.logger.addHandler(handler)
    try:
        spec = importlib.util.spec_from_file_location('config', config_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules['config'] = mod
        sanitize_util.pin_loaded_config()

        post_calls = []

        def fake_post(*a, **k):
            post_calls.append(a[0])
            return _Resp(200, {'ok': True})

        real_get = sanitize_util.get_config
        replaced = {'done': False}

        def get_then_replace_inside_provider():
            # notify_failure 先前的 sanitize_truncated 也會呼叫 get_config；以呼叫端
            # frame 名稱只鎖定 provider 的首次呼叫，於 real_get 之前完成原子替換，
            # 讓該次 get_config 看到新鍵並 reload（正是延遲取樣要涵蓋的情境）。
            if not replaced['done'] and sys._getframe(1).f_code.co_name == '_cfg_provider':
                tmp2 = config_path + '.new'
                with open(tmp2, 'w', encoding='utf-8') as f:
                    f.write(config_src + "\n# rotated before provider read\n")
                os.chmod(tmp2, 0o600)
                os.replace(tmp2, config_path)
                replaced['done'] = True
            return real_get()

        with patch.object(requests, 'post', side_effect=fake_post), \
             patch.object(sanitize_util, 'get_config', get_then_replace_inside_provider):
            run_schedule.notify_failure('job', 'detail')

        assert replaced['done'] is True, '測試前提：provider 首查前必須完成原子替換'
        assert len(post_calls) == 2, post_calls
        assert any('api.line.me' in u for u in post_calls), post_calls
        assert any('api.telegram.org' in u for u in post_calls), post_calls
        assert run_schedule.load_alert_ts() > 0
        assert not any('已變更' in r for r in records), records
    finally:
        run_schedule.logger.removeHandler(handler)
        requests.post = real_post
        if saved_module is None:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        sanitize_util._config_ok_key = saved_ok_key
        sanitize_util._config_reload_fail_key = saved_reload_fail_key
        sanitize_util._config_fail_key = saved_fail_key
        sanitize_util._last_good_config_module = saved_last_good
        shutil.rmtree(tmp, ignore_errors=True)
        _reset_state()


def test_notify_failure_systemexit_from_config_attr_does_not_propagate():
    # SystemExit from hostile config attribute access must not escape notify_failure
    import sanitize_util
    import types
    from unittest.mock import patch, Mock
    _reset_state()
    post_calls = []

    class Bad:
        def __getattr__(self, name):
            raise SystemExit('boom-secret')

    def fake_post(*a, **k):
        post_calls.append((a, k))
        # 不應被呼叫：若回傳假成功，通知會看似送達而讓「no POST」斷言失真；直接炸掉。
        # （例外會被管道邊界吞掉，故最終仍以 post_calls 斷言實際零呼叫。）
        raise AssertionError(
            f'不應呼叫 requests.post（{types.SimpleNamespace.__name__} 假回應不得被建立）')

    get_config_mock = Mock(return_value=Bad())
    with patch.object(sanitize_util, 'get_config', get_config_mock), \
         patch.object(sanitize_util, 'config_permission_blocked', return_value=(False, None)), \
         patch.object(requests, 'post', side_effect=fake_post):
        run_schedule.notify_failure('job', 'detail')  # should not raise
    assert get_config_mock.called
    assert post_calls == []
    assert run_schedule.load_alert_ts() == 0.0



def test_notify_failure_systemexit_after_line_success_still_writes_cooldown():
    # P2-A：LINE 已確認送達後，後續管道觸發 SystemExit 不得漏寫冷卻（避免重複告警）
    import sanitize_util
    import types
    from unittest.mock import patch
    _reset_state()
    cfg = types.SimpleNamespace(
        LINE_CHANNEL_ACCESS_TOKEN='REAL_LINE_TOKEN_ABC_12345678901234567890',
        LINE_USER_ID='U' + '1' * 32,
        TELEGRAM_BOT_TOKEN='123456789:AAFakeTokenForTests_0123456789',
        TELEGRAM_CHAT_ID='123456789',
    )
    post_calls = []

    class R:
        status_code = 200
        text = '{"ok":true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        post_calls.append(url)
        return R()

    perm_calls = {'n': 0}

    def fake_perm(*_a, **_k):
        perm_calls['n'] += 1
        # 第 1=entry, 第2=LINE pre-send, 第3=post-LINE inter-channel -> 在此拋 SystemExit
        if perm_calls['n'] == 3:
            raise SystemExit('boom-secret')
        return (False, None)

    with patch.object(sanitize_util, 'get_config', return_value=cfg), \
         patch.object(sanitize_util, 'config_permission_blocked', side_effect=fake_perm), \
         patch.object(requests, 'post', side_effect=fake_post):
        run_schedule.notify_failure('job', 'detail')  # must not raise

    assert any('api.line.me' in u for u in post_calls)
    assert not any('api.telegram.org' in u for u in post_calls)
    assert run_schedule.load_alert_ts() > 0
    _reset_state()


def test_notify_failure_systemexit_before_any_success_does_not_write_cooldown():
    # P2-A：任何管道都未成功送達時，SystemExit 不得寫入冷卻
    import sanitize_util
    import types
    from unittest.mock import patch
    _reset_state()
    cfg = types.SimpleNamespace(
        LINE_CHANNEL_ACCESS_TOKEN='REAL_LINE_TOKEN_ABC_12345678901234567890',
        LINE_USER_ID='U' + '1' * 32,
        TELEGRAM_BOT_TOKEN='123456789:AAFakeTokenForTests_0123456789',
        TELEGRAM_CHAT_ID='123456789',
    )
    post_calls = []

    def fake_post(url, *a, **k):
        post_calls.append(url)
        return types.SimpleNamespace(status_code=500, text='err', json=lambda: {})

    def boom_perm(*_a, **_k):
        raise SystemExit('boom-secret')

    with patch.object(sanitize_util, 'get_config', return_value=cfg), \
         patch.object(sanitize_util, 'config_permission_blocked', side_effect=boom_perm), \
         patch.object(requests, 'post', side_effect=fake_post):
        run_schedule.notify_failure('job', 'detail')  # must not raise

    assert post_calls == []
    assert run_schedule.load_alert_ts() == 0.0
    _reset_state()

def test_notify_failure_logs_structured_adapter_outcomes_exactly_once():
    # 結構化事件逐管道記錄一次；不得重播 result.messages 或記錄診斷原文。
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    records, handler, saved_level = _start_log_capture()
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        fake_config.GMAIL_USER = ''
        fake_config.GMAIL_PASSWORD = ''
        fake_config.TO_EMAIL = ''
        run_schedule.notify_failure('機票爬蟲任務', 'detail-sink-once')
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_attrs(fake_config, saved)
        _reset_state()
    adapter_events = [r for r in records if '通知 adapter event:' in r]
    assert len(adapter_events) == 3, adapter_events  # LINE／Email／Telegram 各一次
    assert adapter_events == [
        '通知 adapter event: channel=line outcome=disabled level=info reason=not_configured',
        '通知 adapter event: channel=email outcome=disabled level=info reason=not_configured',
        '通知 adapter event: channel=telegram outcome=disabled level=info reason=not_configured',
    ]
    assert len(set(adapter_events)) == 3, '同一則事件不得被 sink 與事後重播各記一次'


def test_notify_failure_logs_line_transport_failure_as_line_without_diagnostics():
    from unittest.mock import patch
    import sanitize_util

    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    records, handler, saved_level = _start_log_capture()
    canary = 'SCHEDULER_TRANSPORT_DIAGNOSTIC_CANARY'
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        fake_config.GMAIL_USER = ''
        fake_config.GMAIL_PASSWORD = ''
        fake_config.TO_EMAIL = ''

        with patch.object(requests, 'post', side_effect=RuntimeError(canary)), \
             patch.object(sanitize_util, 'config_permission_blocked', return_value=(False, None)):
            run_schedule.notify_failure('job', 'detail')
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_attrs(fake_config, saved)
        _reset_state()

    adapter_events = [r for r in records if '通知 adapter event:' in r]
    assert adapter_events[0] == (
        '通知 adapter event: channel=line outcome=failed level=error reason=transport_error'
    )
    assert all('channel=other' not in event for event in adapter_events)
    assert canary not in '\n'.join(records)
    assert 'RuntimeError' not in '\n'.join(adapter_events)


def test_notify_failure_logs_partial_email_and_smtp_warning_without_sensitive_details():
    from unittest.mock import patch
    import types

    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    records, handler, saved_level = _start_log_capture()
    first = 'first-recipient-canary@example.com'
    second = 'second-recipient-canary@example.com'
    body_canary = 'SMTP_BODY_DIAGNOSTIC_CANARY'
    close_class_canary = 'SmtpCloseExceptionClassCanary'
    cooldown_ts = 0.0

    class PartialSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def starttls(self, **_kwargs):
            pass

        def login(self, *_args):
            pass

        def send_message(self, _message, to_addrs=None):
            assert to_addrs == [first, second]
            return {second: (550, body_canary.encode())}

        def quit(self):
            raise type(close_class_canary, (RuntimeError,), {})()

        def close(self):
            pass

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        fake_config.GMAIL_USER = 'sender@example.com'
        fake_config.GMAIL_PASSWORD = 'FAKE_SMTP_PASSWORD_0123456789'
        fake_config.TO_EMAIL = f'{first}, {second}'

        with patch.object(
                run_schedule.notification_util, 'smtplib',
                types.SimpleNamespace(SMTP=PartialSMTP)):
            run_schedule.notify_failure('job', 'detail')
        cooldown_ts = run_schedule.load_alert_ts()
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_attrs(fake_config, saved)
        _reset_state()

    assert any(
        '通知 adapter event: channel=email outcome=partial level=warning accepted=1 refused=1' == record
        for record in records
    ), records
    assert any(
        '通知 adapter event: channel=email outcome=warning level=warning reason=smtp_close_error' == record
        for record in records
    ), records
    assert cooldown_ts > 0  # partial SMTP acceptance preserves existing sent/cooldown behavior
    joined_records = '\n'.join(records)
    assert first not in joined_records and second not in joined_records
    assert body_canary not in joined_records
    assert close_class_canary not in joined_records


def test_adapter_event_logger_validates_codes_statuses_and_bounded_counts():
    records, handler, saved_level = _start_log_capture()
    canary = 'UNTRUSTED_EVENT_CANARY'
    try:
        run_schedule._log_adapter_event('warning', {
            'channel': 'email', 'outcome': 'partial',
            'accepted': 2, 'refused': 1,
        })
        run_schedule._log_adapter_event('error', {
            'channel': 'line', 'outcome': 'failed',
            'reason': 'transport_error', 'http_status': 503,
        })
        run_schedule._log_adapter_event('error', {
            'channel': canary, 'outcome': 'failed',
        })
        run_schedule._log_adapter_event('error', {
            'channel': 'line', 'outcome': 'failed', 'reason': canary,
        })
        run_schedule._log_adapter_event('error', {
            'channel': 'telegram', 'outcome': 'failed', 'http_status': 600,
        })
        run_schedule._log_adapter_event('warning', {
            'channel': 'email', 'outcome': 'partial',
            'accepted': 10001, 'refused': 1,
        })
        run_schedule._log_adapter_event('warning', {
            'channel': 'line', 'outcome': 'blocked', 'reason': 'send_gate_denied',
        })
    finally:
        _stop_log_capture(handler, saved_level)

    assert records == [
        '通知 adapter event: channel=email outcome=partial level=warning accepted=2 refused=1',
        '通知 adapter event: channel=line outcome=failed level=error reason=transport_error HTTP 503',
    ]
    assert canary not in '\n'.join(records)


class _FakeScheduledJob:
    """N2 假排程 job：記錄 interval／job_func／註冊時刻與 next_run（自註冊時刻起算）。"""

    def __init__(self, interval, job_func):
        self.interval = interval
        self.job_func = job_func
        self.registered_at = datetime.now()
        self.next_run = self.registered_at + timedelta(minutes=interval)


class _FakeScheduleBuilder:
    def __init__(self, scheduler, interval):
        self._scheduler = scheduler
        self.interval = interval

    @property
    def minutes(self):
        return self

    def do(self, job_func):
        do_plan = getattr(self._scheduler, 'do_failure_plan', None)
        if do_plan:
            planned = do_plan.pop(0)
            if planned is not None:
                raise planned
        if getattr(self._scheduler, 'fail_next_do', False):
            self._scheduler.fail_next_do = False
            raise RuntimeError('fake do() registration failed')
        job = _FakeScheduledJob(self.interval, job_func)
        self._scheduler.jobs.append(job)
        self._scheduler.registered.append(job)
        return job


class _FakeScheduler:
    """N2 假 schedule registry：鏡像 schedule.every(n).minutes.do(func) 與 cancel_job 的最小介面。"""

    def __init__(self):
        self.jobs = []
        self.registered = []
        self.every_calls = []
        self.cancel_calls = []
        self.fail_next_do = False  # 置 True 時下一次 do() 拋錯且不註冊（測試註冊失敗原子性）
        self.fail_next_cancel = False  # 置 True 時下一次 cancel_job 拋錯且不移除（測試 rollback）
        self.cancel_plan = []  # 依序對應後續 cancel_job 呼叫：項目為例外實例時拋出，None 表示該次成功
        self.do_failure_plan = []  # 依序對應後續 do() 呼叫：項目為例外實例時拋出（一次一拋、拋完恢復），None 表示該次成功
        self.always_fail_cancel = False  # 置 True 時每次 cancel_job 皆拋 RuntimeError 且不移除（測試 pending 重試）

    def every(self, interval):
        self.every_calls.append(interval)
        return _FakeScheduleBuilder(self, interval)

    def cancel_job(self, job):
        self.cancel_calls.append(job)
        if self.cancel_plan:
            planned = self.cancel_plan.pop(0)
            if planned is not None:
                raise planned
        elif self.always_fail_cancel:
            raise RuntimeError('fake cancel_job always failed')
        elif self.fail_next_cancel:
            self.fail_next_cancel = False
            raise RuntimeError('fake cancel_job failed')
        if job in self.jobs:
            self.jobs.remove(job)


def _fake_job_func():
    pass


def _save_reschedule_state():
    # 保存 pending rollback 清單、警告抑制狀態、主迴圈重排錯誤抑制類別與 singleton
    # owner token，finally 精確還原（比照既有全域旗標慣例，不污染其他測試；
    # conftest 無 autouse 還原這些全域）
    pending = list(getattr(run_schedule, '_PENDING_ROLLBACK_JOBS', []))
    reason = getattr(run_schedule, '_RESCHEDULE_LAST_WARNING_REASON', None)
    failed = run_schedule._RESCHEDULE_SNAPSHOT_FAILED
    main_error_class = getattr(run_schedule, '_MAIN_RESCHEDULE_LAST_ERROR_CLASS', None)
    owner_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    return pending, reason, failed, main_error_class, owner_token


def _restore_reschedule_state(saved):
    pending, reason, failed = saved[:3]
    main_error_class = saved[3] if len(saved) > 3 else None
    # 切片相容：舊 4-tuple（無 token）不還原 token；新 5-tuple 精確還原（含 None）
    if len(saved) > 4 and hasattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN'):
        run_schedule._RUN_LOCK_OWNER_TOKEN = saved[4]
    if hasattr(run_schedule, '_PENDING_ROLLBACK_JOBS'):
        run_schedule._PENDING_ROLLBACK_JOBS[:] = pending
    if hasattr(run_schedule, '_RESCHEDULE_LAST_WARNING_REASON'):
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = reason
    run_schedule._RESCHEDULE_SNAPSHOT_FAILED = failed
    if hasattr(run_schedule, '_MAIN_RESCHEDULE_LAST_ERROR_CLASS'):
        run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS = main_error_class


def test_maybe_reschedule_detects_interval_change_and_reregisters():
    # N2：快照間隔變更 → cancel 舊 job 一次、以新間隔重註冊一次；
    # next_run 釘選「自重排時刻起算」（重排時刻 + 新間隔），不立即執行、不自上次執行起算
    import types
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    try:
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        assert fake.every_calls == [60]
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        before = datetime.now()
        interval, new_job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        after = datetime.now()
        assert interval == 30
        assert fake.cancel_calls == [old_job]
        assert fake.every_calls == [60, 30]
        assert fake.jobs == [new_job]
        assert new_job.interval == 30
        assert new_job.job_func is _fake_job_func
        assert before + timedelta(minutes=30) <= new_job.next_run <= after + timedelta(minutes=30)
    finally:
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染


def test_maybe_reschedule_real_schedule_next_run_from_reschedule_time():
    # N2：真實 schedule 庫下，取消舊 job、以新間隔重註冊後 next_run 約為重排時刻 + 新間隔
    import types
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    real_jobs = list(run_schedule.schedule.jobs)
    try:
        run_schedule.schedule.jobs[:] = []
        old_job = run_schedule.schedule.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=45)
        before = datetime.now()
        interval, new_job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=run_schedule.schedule, job_func=_fake_job_func, snapshot=snapshot)
        after = datetime.now()
        assert interval == 45
        assert old_job not in run_schedule.schedule.jobs
        assert new_job in run_schedule.schedule.jobs
        assert new_job.interval == 45
        assert before + timedelta(minutes=45) - timedelta(seconds=10) <= new_job.next_run <= after + timedelta(minutes=45) + timedelta(seconds=10)


    finally:
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染
        run_schedule.schedule.jobs[:] = real_jobs


def test_maybe_reschedule_unchanged_interval_is_noop():
    # N2：快照間隔與目前有效間隔相同 → 不 cancel、不重註冊，維持同一 job 物件
    import types
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    try:
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=60)
        interval, job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        assert interval == 60
        assert job is old_job
        assert fake.cancel_calls == []
        assert fake.every_calls == [60]
        assert fake.jobs == [old_job]
    finally:
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染


def test_maybe_reschedule_no_current_job_registers_without_cancel():
    # Stage 4 B4：尚無已註冊 job（scheduled_job=None）且快照間隔合法 → 直接以新間隔註冊，
    # 不呼叫 cancel、回傳新 tuple，且 registry 恰含新 job
    import types
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        fake = _FakeScheduler()
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        interval, new_job = run_schedule._maybe_reschedule(
            60, None, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        assert interval == 30
        assert fake.cancel_calls == []
        assert fake.every_calls == [30]
        assert fake.jobs == [new_job]
        assert new_job.interval == 30
        assert new_job.job_func is _fake_job_func
    finally:
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染


def test_maybe_reschedule_missing_interval_key_defaults_to_60():
    # Stage 4 B5：快照缺 SCHEDULE_INTERVAL_MINUTES 鍵 → 缺鍵預設 60，與目前 45 不同 → 重排至 (60, 新 job)
    import types
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        fake = _FakeScheduler()
        old_job = fake.every(45).minutes.do(_fake_job_func)
        interval, new_job = run_schedule._maybe_reschedule(
            45, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=types.SimpleNamespace())
        assert interval == 60
        assert new_job.interval == 60
        assert fake.cancel_calls == [old_job]
        assert fake.every_calls == [45, 60]
        assert fake.jobs == [new_job]
    finally:
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染


def test_maybe_reschedule_snapshot_failure_keeps_interval():
    # N2：get_config() 快照失敗（None）→ 維持目前有效間隔、同一 job、不 cancel／不重註冊，並警告
    import sanitize_util
    from unittest.mock import patch
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        with patch.object(sanitize_util, 'get_config', return_value=None):
            interval, job = run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func)
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染
    assert interval == 60
    assert job is old_job
    assert fake.cancel_calls == []
    assert fake.every_calls == [60]
    assert fake.jobs == [old_job]
    log_text = '\n'.join(records)
    assert '快照' in log_text and '維持目前排程間隔' in log_text


def test_maybe_reschedule_snapshot_failure_warns_once_until_snapshot_recovers():
    # N2：連續快照失敗僅首次警告；快照恢復成功（同間隔）後旗標重置，再次失敗再警告一次
    import sanitize_util
    import types
    from unittest.mock import patch
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    records, handler, saved_level = _start_log_capture()

    def warn_count():
        return sum('維持目前排程間隔' in r for r in records)

    try:
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        with patch.object(sanitize_util, 'get_config', return_value=None):
            interval, job = run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func)
            assert (interval, job) == (60, old_job)
            assert warn_count() == 1
            interval, job = run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func)
            assert (interval, job) == (60, old_job)
            assert warn_count() == 1  # 持續失敗期間不再重複警告
        # 快照恢復成功（同間隔）→ 不警告、不重註冊，旗標重置
        interval, job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func,
            snapshot=types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=60))
        assert (interval, job) == (60, old_job)
        assert warn_count() == 1
        assert run_schedule._RESCHEDULE_SNAPSHOT_FAILED is False
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON is None
        # 再次失敗 → 再警告一次
        with patch.object(sanitize_util, 'get_config', return_value=None):
            interval, job = run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func)
        assert (interval, job) == (60, old_job)
        assert warn_count() == 2
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染
    assert fake.cancel_calls == []
    assert fake.every_calls == [60]
    assert fake.jobs == [old_job]


def test_maybe_reschedule_register_failure_keeps_old_job_and_retry_succeeds_once():
    # N2 原子順序：新 job 註冊（do）首次拋錯 → 舊 job 仍在 registry、呼叫端 tuple 不變、
    # 例外上拋（主迴圈容錯後下輪重試）；重試成功後 registry 恰一筆新 job
    import types
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    try:
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        fake.fail_next_do = True
        current_interval, scheduled_job = 60, old_job  # 模擬主迴圈持有的一組狀態
        try:
            current_interval, scheduled_job = run_schedule._maybe_reschedule(
                current_interval, scheduled_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        except RuntimeError:
            pass  # 拋錯上拋：賦值未發生，tuple 維持舊值
        else:
            raise AssertionError('註冊失敗時 _maybe_reschedule 應拋錯上拋')
        assert (current_interval, scheduled_job) == (60, old_job)
        assert fake.jobs == [old_job]  # 舊 job 未被 cancel、無半註冊的新 job
        assert fake.cancel_calls == []
        # 重試成功：恰一筆新 job，舊 job 已 cancel
        interval, new_job = run_schedule._maybe_reschedule(
            current_interval, scheduled_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        assert interval == 30
        assert fake.jobs == [new_job] and len(fake.jobs) == 1
        assert fake.cancel_calls == [old_job]
        assert new_job.interval == 30
    finally:
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染


def test_maybe_reschedule_cancel_failure_rolls_back_new_job():
    # N2 原子順序：cancel 舊 job 失敗 → rollback cancel 新 job 再拋出，registry 僅餘舊 job
    import types
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    try:
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        fake.fail_next_cancel = True  # 首次 cancel（舊 job）拋錯，rollback cancel（新 job）應成功
        try:
            run_schedule._maybe_reschedule(60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        except RuntimeError:
            pass
        else:
            raise AssertionError('cancel 失敗時 _maybe_reschedule 應 rollback 後拋出原始例外')
        new_job = fake.registered[-1]
        assert new_job is not old_job
        assert fake.cancel_calls == [old_job, new_job]  # 已嘗試 cancel 舊 job 並 rollback 新 job
        assert fake.jobs == [old_job]  # 新 job 已 rollback、舊 job 仍在
        # 重試成功：registry 恰一筆新 job
        interval, retry_new_job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        assert interval == 30
        assert fake.jobs == [retry_new_job] and len(fake.jobs) == 1
    finally:
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染


def test_maybe_reschedule_real_schedule_huge_interval_invalid_keeps_old_job():
    # F3：真實 schedule 下超大間隔應在註冊前預驗證為非法間隔（invalid 路徑），不觸發註冊 OverflowError
    # 每 5 秒洗 log；連續兩輪僅警告一次、維持舊 job 且不新增註冊
    import types
    real_jobs = list(run_schedule.schedule.jobs)
    saved_state = _save_reschedule_state()
    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        old_job = run_schedule.schedule.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=10 ** 15)
        interval, job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=run_schedule.schedule, job_func=_fake_job_func, snapshot=snapshot)
        assert (interval, job) == (60, old_job)  # 不拋 OverflowError、不遺失舊 job
        interval, job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=run_schedule.schedule, job_func=_fake_job_func, snapshot=snapshot)
        assert (interval, job) == (60, old_job)
        assert list(run_schedule.schedule.jobs) == [old_job]
        assert sum('維持目前排程間隔' in r for r in records) == 1  # 超大間隔只警告一次
    finally:
        _stop_log_capture(handler, saved_level)
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_invalid_interval_value_keeps_current_interval():
    # N2：快照可得但間隔值非法 → 比照快照失敗維持目前間隔（不退回 60）、不重註冊，且僅警告一次
    import types
    fake = _FakeScheduler()
    old_job = fake.every(45).minutes.do(_fake_job_func)
    bad_snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES='not-a-number')
    assert run_schedule._interval_from_snapshot(bad_snapshot) is None  # 轉型失敗回 None，不再退回 60
    assert run_schedule._interval_from_snapshot(types.SimpleNamespace()) == 60  # 缺鍵仍預設 60
    saved_state = _save_reschedule_state()  # 保存旗標與原因初值，finally 精確還原（不無條件重置）
    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        interval, job = run_schedule._maybe_reschedule(
            45, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=bad_snapshot)
        assert (interval, job) == (45, old_job)  # 維持目前 45，不退回 60
        interval, job = run_schedule._maybe_reschedule(
            45, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=bad_snapshot)
        assert (interval, job) == (45, old_job)
        assert sum('維持目前排程間隔' in r for r in records) == 1  # 比照快照失敗：持續失敗僅首次警告
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_reschedule_state(saved_state)  # 還原保存的旗標與原因初值，避免跨測污染
    assert fake.cancel_calls == []
    assert fake.every_calls == [45]
    assert fake.jobs == [old_job]


def test_maybe_reschedule_rollback_pending_retries_do_not_grow_registry():
    # F1：cancel 舊 job 與 rollback cancel 新 job 皆持續失敗 → 新 job 登記 pending；
    # 其後每輪先清理 pending 且清理失敗即止（不註冊新 job），連續重試 3 次 registry 不增長、pending 至多 1 筆
    import types
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
    saved_state = _save_reschedule_state()
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        fake.always_fail_cancel = True
        try:
            run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        except RuntimeError:
            pass
        else:
            raise AssertionError('cancel 持續失敗時應拋出原始例外')
        pending_job = fake.registered[-1]
        assert run_schedule._PENDING_ROLLBACK_JOBS == [pending_job]
        assert fake.jobs == [old_job, pending_job]
        assert fake.every_calls == [60, 30]
        cancel_calls_after_first = list(fake.cancel_calls)
        for _ in range(3):
            try:
                run_schedule._maybe_reschedule(
                    60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
            except RuntimeError:
                pass
            else:
                raise AssertionError('pending 清理失敗時應拋出例外且本輪不註冊')
            assert run_schedule._PENDING_ROLLBACK_JOBS == [pending_job]  # 至多 1 筆，不重複登記
            assert fake.jobs == [old_job, pending_job]  # registry 不增長
            assert fake.every_calls == [60, 30]  # 每輪先清理失敗即止，未註冊新 job
        # 每輪重試僅嘗試清理 pending 頭筆一次（pending-cleanup-first）
        assert fake.cancel_calls == cancel_calls_after_first + [pending_job] * 3
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_rollback_systemexit_does_not_mask_original_cancel_error():
    # F1：rollback cancel 拋 SystemExit 應被捕捉並登記 pending，原始 cancel 例外（RuntimeError）
    # 不被遮蔽為 SystemExit 傳播路徑終止，主迴圈 Exception 容錯可於下輪重試清理
    import types
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
    fake.cancel_plan = [RuntimeError('cancel old failed'), SystemExit(3)]
    saved_state = _save_reschedule_state()
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        try:
            run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        except RuntimeError as e:
            assert str(e) == 'cancel old failed'  # 原始例外傳播，非 rollback 的 SystemExit
        except SystemExit:
            raise AssertionError('rollback SystemExit 不應遮蔽原始 cancel 例外')
        else:
            raise AssertionError('cancel 失敗時應拋出原始例外')
        new_job = fake.registered[-1]
        assert run_schedule._PENDING_ROLLBACK_JOBS == [new_job]
        assert fake.jobs == [old_job, new_job]  # rollback 失敗的新 job 仍在 registry，待 pending 清理
        # 對照組：原始 cancel 拋 KeyboardInterrupt 時仍先 rollback 新 job 再傳播中斷（rollback 成功不登記 pending）
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        fake2 = _FakeScheduler()
        old_job2 = fake2.every(60).minutes.do(_fake_job_func)
        fake2.cancel_plan = [KeyboardInterrupt(), None]
        try:
            run_schedule._maybe_reschedule(
                60, old_job2, scheduler=fake2, job_func=_fake_job_func, snapshot=snapshot)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('cancel 拋 KeyboardInterrupt 時應傳播中斷')
        rolled_back_job = fake2.registered[-1]
        assert fake2.cancel_calls == [old_job2, rolled_back_job]
        assert fake2.jobs == [old_job2]
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_rollback_pending_identity_dedup_with_evil_eq_job():
    # Round3 安全 Low identity：rollback 登記 pending 以 identity 查重（any(p is new_job)）後，
    # pending 預置的 evil-eq 假 job（__eq__ 恆 True）不誤判新 job 已在 pending——cancel-old 拋
    # Runtime、rollback cancel 新 job 亦拋 Runtime 時新 job 仍被 identity 追加，pending 恰
    # [evil, 新 job]（逐項 is 斷言）。本測聚焦該登記行，故以 no-op 取代先行 pending 清理（清理
    # 語意已由 F1 既有測覆蓋），令預置 pending 保留至 rollback 登記時點。
    import types
    saved_state = _save_reschedule_state()
    real_cleanup = run_schedule._cleanup_pending_rollback_jobs
    try:
        class _EvilEqJob:
            def __eq__(self, _other):
                return True

            __hash__ = object.__hash__

        evil_job = _EvilEqJob()
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        fake.cancel_plan = [RuntimeError('cancel old failed'), RuntimeError('rollback cancel failed')]
        run_schedule._cleanup_pending_rollback_jobs = lambda scheduler: None
        run_schedule._PENDING_ROLLBACK_JOBS[:] = [evil_job]
        try:
            run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        except RuntimeError as e:
            assert str(e) == 'cancel old failed'  # 原始 cancel 例外傳播，未被 rollback 例外遮蔽
        else:
            raise AssertionError('cancel-old 失敗時 _maybe_reschedule 應傳播原始例外')
        new_job = fake.registered[-1]
        assert new_job is not old_job
        assert len(fake.cancel_calls) == 2
        assert fake.cancel_calls[0] is old_job and fake.cancel_calls[1] is new_job
        assert len(run_schedule._PENDING_ROLLBACK_JOBS) == 2
        assert run_schedule._PENDING_ROLLBACK_JOBS[0] is evil_job
        assert run_schedule._PENDING_ROLLBACK_JOBS[1] is new_job
        assert len(fake.jobs) == 2 and fake.jobs[0] is old_job and fake.jobs[1] is new_job
    finally:
        run_schedule._cleanup_pending_rollback_jobs = real_cleanup
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_pending_cleanup_success_retry_registers_exactly_once():
    # F1：pending 清理成功後重試恰註冊一筆新 job（先清 pending 舊失敗新 job、再註冊、再 cancel 舊 job）
    import types
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
    fake.cancel_plan = [RuntimeError('cancel old failed'), RuntimeError('rollback cancel failed')]
    saved_state = _save_reschedule_state()
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        try:
            run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        except RuntimeError:
            pass
        else:
            raise AssertionError('cancel 與 rollback 皆失敗時應拋出原始例外')
        first_new_job = fake.registered[-1]
        assert run_schedule._PENDING_ROLLBACK_JOBS == [first_new_job]
        interval, new_job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        assert interval == 30
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert fake.jobs == [new_job] and len(fake.jobs) == 1
        assert new_job is not first_new_job
        assert fake.cancel_calls == [old_job, first_new_job, first_new_job, old_job]
        assert fake.every_calls == [60, 30, 30]
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_warning_reason_change_rewarns():
    # F3：警告抑制改記上次警告原因——同原因抑制、原因變更（snapshot→invalid→snapshot）重新警告
    import types
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    invalid_snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES='not-a-number')
    saved_state = _save_reschedule_state()
    records, handler, saved_level = _start_log_capture()

    def warn_count():
        return sum('維持目前排程間隔' in r for r in records)

    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=None) == (60, old_job)
        assert warn_count() == 1
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'snapshot'
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=None) == (60, old_job)
        assert warn_count() == 1  # 同原因（snapshot）抑制重複警告
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=invalid_snapshot) == (60, old_job)
        assert warn_count() == 2  # 原因變更 snapshot→invalid 重新警告
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'invalid'
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=invalid_snapshot) == (60, old_job)
        assert warn_count() == 2  # 同原因（invalid）抑制
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=None) == (60, old_job)
        assert warn_count() == 3  # 原因變更 invalid→snapshot 再次警告
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'snapshot'
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_reschedule_state(saved_state)
    assert fake.cancel_calls == []
    assert fake.every_calls == [60]
    assert fake.jobs == [old_job]


def test_maybe_reschedule_huge_interval_warns_once_and_never_registers():
    # F3：超大間隔以 datetime.now()+timedelta 預驗證失敗 → invalid 路徑：不呼叫註冊、僅警告一次
    import types
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    huge_snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=10 ** 15)
    assert run_schedule._interval_from_snapshot(huge_snapshot) is None
    saved_state = _save_reschedule_state()
    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=huge_snapshot) == (60, old_job)
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=huge_snapshot) == (60, old_job)
        assert sum('維持目前排程間隔' in r for r in records) == 1
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_reschedule_state(saved_state)
    assert fake.every_calls == [60]  # 不呼叫註冊（every 從未以超大間隔呼叫）
    assert fake.cancel_calls == []
    assert fake.jobs == [old_job]


def test_interval_from_snapshot_rejects_bool():
    # F3：SCHEDULE_INTERVAL_MINUTES 為 bool 時明確拒絕（bool 為 int 子類，不可當 1 分鐘）→ invalid 路徑
    # N3 地板：一般 int 1 無 override 時夾限為地板 5（env 隔離後斷言，避免本機 override 靜默改值）
    import types
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    had_short_interval_env = 'EZTRAVEL_ALLOW_SHORT_INTERVAL' in os.environ
    old_short_interval_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_INTERVAL')
    saved_state = _save_reschedule_state()
    try:
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_INTERVAL', None)
        assert run_schedule._interval_from_snapshot(
            types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=True)) is None
        assert run_schedule._interval_from_snapshot(
            types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=False)) is None
        assert run_schedule._interval_from_snapshot(
            types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=1)) == 5  # 一般 int 1 合法但受 N3 地板 5 夾限，僅 bool 被拒
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        bool_snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=True)
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=bool_snapshot) == (60, old_job)
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'invalid'
    finally:
        _restore_reschedule_state(saved_state)
        if had_short_interval_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_INTERVAL'] = old_short_interval_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_INTERVAL', None)
    assert fake.every_calls == [60]
    assert fake.cancel_calls == []
    assert fake.jobs == [old_job]


@pytest.mark.parametrize('raw,expected', [
    pytest.param('30', 30, id='str-30'),
    pytest.param(30.9, 30, id='float-30.9'),
    pytest.param(0, 5, id='zero-clamped-to-floor-5'),  # N3 地板：無 override 時 0 → 5
    pytest.param(-5, 5, id='negative-clamped-to-floor-5'),  # N3 地板：無 override 時負值 → 5
    pytest.param(None, None, id='none-invalid'),
    pytest.param(float('inf'), None, id='inf-invalid'),
    pytest.param(True, None, id='bool-invalid'),
    pytest.param(10 ** 15, None, id='huge-overflow-invalid'),
    pytest.param(_SENTINEL, 60, id='missing-key-default-60'),
])
def test_interval_from_snapshot_value_matrix(raw, expected):
    # Stage 2 B：_interval_from_snapshot 值矩陣參數化，釘選改呼叫共用驗證器後與重構前等價的對外語意
    # （沿用既有快照物件模式：SimpleNamespace；_SENTINEL 代表缺鍵物件）
    # N3 地板：顯式隔離 EZTRAVEL_ALLOW_SHORT_INTERVAL，避免本機 override 靜默改期望值
    import types
    had_short_interval_env = 'EZTRAVEL_ALLOW_SHORT_INTERVAL' in os.environ
    old_short_interval_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_INTERVAL')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_INTERVAL', None)
        if raw is _SENTINEL:
            snapshot = types.SimpleNamespace()
        else:
            snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=raw)
        assert run_schedule._interval_from_snapshot(snapshot) == expected
    finally:
        if had_short_interval_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_INTERVAL'] = old_short_interval_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_INTERVAL', None)


def test_interval_from_snapshot_hostile_property():
    # Stage 2 hostile：SCHEDULE_INTERVAL_MINUTES 為 property getter 拋例外時，
    # RuntimeError／SystemExit → None（除 KI 外 BaseException 皆回 None）；
    # KeyboardInterrupt → 穿出（比照既有 KI 慣例斷言）；附加 AttributeError 一案：
    # 由 getattr(..., 60) 預設值語意視為缺鍵回 60，不經 except。
    class _HostileSnapshot:
        def __init__(self, exc):
            self._exc = exc

        @property
        def SCHEDULE_INTERVAL_MINUTES(self):
            raise self._exc

    assert run_schedule._interval_from_snapshot(
        _HostileSnapshot(RuntimeError('hostile-property-boom'))) is None
    assert run_schedule._interval_from_snapshot(
        _HostileSnapshot(SystemExit(9))) is None
    assert run_schedule._interval_from_snapshot(
        _HostileSnapshot(AttributeError('hostile-property-missing'))) == 60
    try:
        run_schedule._interval_from_snapshot(_HostileSnapshot(KeyboardInterrupt()))
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError('property 拋 KeyboardInterrupt 時應傳播中斷')


def test_maybe_reschedule_warning_failure_still_transitions_flag():
    # F3：logger.warning 拋例外時旗標先轉態再 log 且例外被吞——同原因下輪不再嘗試警告；
    # 原因變更時再次嘗試（SystemExit 同樣被吞、旗標仍轉態）
    import types
    from unittest.mock import patch
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    invalid_snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES='not-a-number')
    saved_state = _save_reschedule_state()
    attempts = []
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False

        def raising_warning(*_a, **_k):
            attempts.append('runtime')
            raise RuntimeError('logger.warning failed')

        with patch.object(run_schedule.logger, 'warning', raising_warning):
            assert run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=None) == (60, old_job)
            assert attempts == ['runtime']  # warning 例外不外拋
            assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'snapshot'  # 旗標先轉態
            assert run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=None) == (60, old_job)
            assert attempts == ['runtime']  # 同原因不再警告、不再呼叫 logger.warning

        def exiting_warning(*_a, **_k):
            attempts.append('systemexit')
            raise SystemExit(9)

        with patch.object(run_schedule.logger, 'warning', exiting_warning):
            assert run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func,
                snapshot=invalid_snapshot) == (60, old_job)
            assert attempts == ['runtime', 'systemexit']  # 原因變更重新嘗試警告，SystemExit 被吞
            assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'invalid'
            assert run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func,
                snapshot=invalid_snapshot) == (60, old_job)
            assert attempts == ['runtime', 'systemexit']
    finally:
        _restore_reschedule_state(saved_state)
    assert fake.every_calls == [60]
    assert fake.cancel_calls == []
    assert fake.jobs == [old_job]


def test_warn_main_reschedule_error_once_logs_once_per_class_and_after_reset():
    # Stage 1 P2-1：_warn_main_reschedule_error_once 直接單測（比照 _warn_reschedule_suppressed 模式）：
    # 同類別連續失敗僅 log 一次、重置後同類別重記、類別變更重記；
    # logger.error 拋 RuntimeError／SystemExit 時 _warn 不外拋、旗標先轉態（同類別再呼叫不再嘗試）
    from unittest.mock import patch
    saved_state = _save_reschedule_state()
    attempts = []

    def counting_error(*_a, **_k):
        attempts.append('counted')

    try:
        run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS = None
        with patch.object(run_schedule.logger, 'error', counting_error):
            # (a) RuntimeError 首次記一次、同類別再記仍一次
            run_schedule._warn_main_reschedule_error_once(RuntimeError('boom'))
            assert attempts == ['counted']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'RuntimeError'
            run_schedule._warn_main_reschedule_error_once(RuntimeError('boom again'))
            assert attempts == ['counted']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'RuntimeError'
            # (b) 成功重置後 RuntimeError 重新記一次（累計 2 次）
            run_schedule._reset_main_reschedule_error()
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS is None
            run_schedule._warn_main_reschedule_error_once(RuntimeError('boom after reset'))
            assert attempts == ['counted', 'counted']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'RuntimeError'
            # (c) 類別變更為 ValueError 重新記一次（累計 3 次）、同類別再記仍 3 次
            run_schedule._warn_main_reschedule_error_once(ValueError('bad value'))
            assert attempts == ['counted', 'counted', 'counted']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'ValueError'
            run_schedule._warn_main_reschedule_error_once(ValueError('bad again'))
            assert attempts == ['counted', 'counted', 'counted']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'ValueError'

        # (d1) logger.error 拋 RuntimeError：_warn 不外拋、旗標已轉態，同類別再呼叫 attempts 不增加
        run_schedule._reset_main_reschedule_error()
        assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS is None

        def raising_error_runtime(*_a, **_k):
            attempts.append('runtime_logger_fail')
            raise RuntimeError('logger.error failed')

        with patch.object(run_schedule.logger, 'error', raising_error_runtime):
            run_schedule._warn_main_reschedule_error_once(RuntimeError('boom'))
            assert attempts == ['counted', 'counted', 'counted', 'runtime_logger_fail']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'RuntimeError'
            run_schedule._warn_main_reschedule_error_once(RuntimeError('boom again'))
            assert attempts == ['counted', 'counted', 'counted', 'runtime_logger_fail']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'RuntimeError'

        # (d2) logger.error 拋 SystemExit：_warn 不外拋、旗標已轉態至 SystemExit，同類別再呼叫不再嘗試
        def raising_error_systemexit(*_a, **_k):
            attempts.append('systemexit_logger_fail')
            raise SystemExit(9)

        with patch.object(run_schedule.logger, 'error', raising_error_systemexit):
            run_schedule._warn_main_reschedule_error_once(SystemExit(9))
            assert attempts == ['counted', 'counted', 'counted', 'runtime_logger_fail', 'systemexit_logger_fail']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'SystemExit'
            run_schedule._warn_main_reschedule_error_once(SystemExit(9))
            assert attempts == ['counted', 'counted', 'counted', 'runtime_logger_fail', 'systemexit_logger_fail']
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS == 'SystemExit'
    finally:
        _restore_reschedule_state(saved_state)


def _preset_pending_rollback_job(fake=None):
    # 預置 pending（沿用 3596 模式直接操作 _PENDING_ROLLBACK_JOBS + fake registry）：
    # old_job 為目前有效 job，pending_job 模擬 rollback cancel 失敗殘留在 registry 的新 job
    fake = fake if fake is not None else _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    pending_job = fake.every(30).minutes.do(_fake_job_func)
    run_schedule._PENDING_ROLLBACK_JOBS[:] = [pending_job]
    return fake, old_job, pending_job


def test_maybe_reschedule_pending_cleanup_runs_before_snapshot_failure():
    # Stage 1 A：pending 清理前移——快照為 None（壞快照）輪次也先清 pending、僅舊 job 留 registry、未註冊新 job
    saved_state = _save_reschedule_state()
    try:
        fake, old_job, pending_job = _preset_pending_rollback_job()
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        interval, job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=None)
        assert (interval, job) == (60, old_job)
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert fake.jobs == [old_job]
        assert fake.cancel_calls == [pending_job]
        assert fake.every_calls == [60, 30]  # 未註冊新 job（僅預置時兩次註冊）
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'snapshot'  # 清理後才走快照失敗警告路徑
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_pending_cleanup_runs_before_invalid_interval():
    # Stage 1 A：間隔非法輪次同樣先清 pending、僅舊 job 留 registry、未註冊新 job
    import types
    saved_state = _save_reschedule_state()
    try:
        fake, old_job, pending_job = _preset_pending_rollback_job()
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        invalid_snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES='not-a-number')
        interval, job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=invalid_snapshot)
        assert (interval, job) == (60, old_job)
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert fake.jobs == [old_job]
        assert fake.cancel_calls == [pending_job]
        assert fake.every_calls == [60, 30]
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'invalid'
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_pending_cleanup_runs_before_same_interval_snapshot():
    # Stage 1 Round2：快照間隔 == current 輪次也先清 pending、回原 (interval, old) tuple、
    # 僅舊 job 留 registry、未註冊新 job（4484 族僅覆蓋壞快照/非法間隔，非同間隔等價路徑）；
    # 同間隔合法路徑在早退前重置警告抑制狀態（與壞快照路徑轉態相反）
    import types
    saved_state = _save_reschedule_state()
    try:
        fake, old_job, pending_job = _preset_pending_rollback_job()
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = 'snapshot'
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = True
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=60)
        interval, job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        assert (interval, job) == (60, old_job)
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert fake.jobs == [old_job]
        assert fake.cancel_calls == [pending_job]  # 僅清理 pending，未 cancel 舊 job
        assert fake.every_calls == [60, 30]  # 未註冊新 job（僅預置時兩次註冊）
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON is None
        assert run_schedule._RESCHEDULE_SNAPSHOT_FAILED is False
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_pending_cleanup_failure_propagates_before_bad_snapshot():
    # Stage 1 A：清理失敗 + 壞快照（None 與非法間隔）：例外直接上拋（不吞、不走警告抑制路徑）、
    # pending 保留清單頭、registry 不變、未註冊新 job
    import types
    saved_state = _save_reschedule_state()
    try:
        fake, old_job, pending_job = _preset_pending_rollback_job()
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        fake.always_fail_cancel = True
        for bad_snapshot in (None, types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES='not-a-number')):
            try:
                run_schedule._maybe_reschedule(
                    60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=bad_snapshot)
            except RuntimeError:
                pass
            else:
                raise AssertionError('pending 清理失敗時應直接拋出例外')
            assert run_schedule._PENDING_ROLLBACK_JOBS == [pending_job]
            assert fake.jobs == [old_job, pending_job]
            assert fake.every_calls == [60, 30]  # 每輪皆未註冊新 job
            # 清理在快照判斷之前失敗：未進警告路徑，抑制旗標不變
            assert run_schedule._RESCHEDULE_LAST_WARNING_REASON is None
            assert run_schedule._RESCHEDULE_SNAPSHOT_FAILED is False
        assert fake.cancel_calls == [pending_job, pending_job]
    finally:
        _restore_reschedule_state(saved_state)


def _run_logger_info_failure_case(boom):
    # Stage 1 B 單案例本體（SystemExit／RuntimeError 各一份，狀態於此 try/finally 精確還原）：
    # 成功路徑 logger.info 拋例外不外拋，_maybe_reschedule 仍回傳新 tuple、registry 恰 [new_job]、
    # 次輪同快照不重複註冊
    import types
    from unittest.mock import patch
    snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
    saved_state = _save_reschedule_state()
    try:
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        attempts = []

        def raising_info(*_a, _boom=boom, **_k):
            attempts.append(True)
            raise _boom

        with patch.object(run_schedule.logger, 'info', raising_info):
            interval, new_job = run_schedule._maybe_reschedule(
                60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
            assert interval == 30
            assert attempts == [True]
            assert fake.jobs == [new_job] and len(fake.jobs) == 1
            assert run_schedule._PENDING_ROLLBACK_JOBS == []
            # 次輪同快照：原樣回傳同一 new_job，不重複註冊（不再呼叫 logger.info）
            assert run_schedule._maybe_reschedule(
                interval, new_job, scheduler=fake, job_func=_fake_job_func,
                snapshot=snapshot) == (30, new_job)
            assert fake.jobs == [new_job]
            assert fake.every_calls == [60, 30]
            assert attempts == [True]
        # patch 退出（logger 恢復正常）後同快照再呼叫仍不重複註冊
        assert run_schedule._maybe_reschedule(
            30, new_job, scheduler=fake, job_func=_fake_job_func,
            snapshot=snapshot) == (30, new_job)
        assert fake.jobs == [new_job] and fake.every_calls == [60, 30]
        assert fake.cancel_calls == [old_job]
    finally:
        _restore_reschedule_state(saved_state)


@pytest.mark.parametrize('boom', [
    pytest.param(SystemExit(9), id='systemexit'),
    pytest.param(RuntimeError('logger.info failed'), id='runtimeerror'),
])
def test_maybe_reschedule_logger_info_failure_still_returns_new_job(boom):
    # Stage 1 B（P3-2）：pytest 下以 parametrize 拆 SystemExit／RuntimeError 兩節點（同一斷言本體）；
    # 直接執行路徑由 run_all 展開 parametrize 案例逐一呼叫（見 run_all）
    _run_logger_info_failure_case(boom)


@pytest.mark.parametrize('failure_kind', [
    pytest.param('runtimeerror', id='runtimeerror'),
    pytest.param('systemexit', id='systemexit'),
])
def test_maybe_reschedule_get_config_failure_returns_current_and_cleans_pending(failure_kind):
    # Final Polish T1（P2-1）：不傳 snapshot（走 UNSET）時 get_config 拋 RuntimeError／SystemExit
    # → 比照回 None 的快照失敗：回 (current, old)、未 cancel 舊 job／未註冊新 job、registry 僅舊 job、
    # 警告原因轉 'snapshot'；預置 pending 時先於取得快照清理（_preset_pending_rollback_job 模式）。
    import sanitize_util
    from unittest.mock import patch
    saved_state = _save_reschedule_state()
    try:
        fake, old_job, pending_job = _preset_pending_rollback_job()
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        boom = SystemExit(9) if failure_kind == 'systemexit' else RuntimeError('get_config boom')
        with patch.object(sanitize_util, 'get_config', side_effect=boom):
            result = run_schedule._maybe_reschedule(60, old_job, scheduler=fake, job_func=_fake_job_func)
        assert result == (60, old_job)
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert fake.cancel_calls == [pending_job]  # 僅清理 pending，未 cancel 舊 job
        assert fake.every_calls == [60, 30]  # 僅預置時註冊，無新註冊
        assert fake.jobs == [old_job]
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'snapshot'
        assert run_schedule._RESCHEDULE_SNAPSHOT_FAILED is True
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_get_config_keyboardinterrupt_propagates_without_suppression_transition():
    # Final Polish T1：get_config 拋 KeyboardInterrupt → 穿透（非快照失敗回傳）、抑制狀態未轉；
    # pending 仍先於取得快照清理，但不註冊新 job。
    import sanitize_util
    from unittest.mock import patch
    saved_state = _save_reschedule_state()
    try:
        fake, old_job, pending_job = _preset_pending_rollback_job()
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        with patch.object(sanitize_util, 'get_config', side_effect=KeyboardInterrupt()):
            try:
                run_schedule._maybe_reschedule(60, old_job, scheduler=fake, job_func=_fake_job_func)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('get_config 拋 KeyboardInterrupt 時應穿透')
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert fake.cancel_calls == [pending_job]
        assert fake.every_calls == [60, 30]
        assert fake.jobs == [old_job]
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON is None
        assert run_schedule._RESCHEDULE_SNAPSHOT_FAILED is False
    finally:
        _restore_reschedule_state(saved_state)


def test_resolve_job_timeout_get_config_keyboardinterrupt_propagates_and_keeps_last_good():
    # Final Polish T1：_resolve 取得快照時 get_config 拋 KeyboardInterrupt → 穿透、last-good 不變
    import sanitize_util
    from unittest.mock import patch
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    try:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = 1500
        with patch.object(sanitize_util, 'get_config', side_effect=KeyboardInterrupt()):
            try:
                run_schedule._resolve_job_timeout_seconds()
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('_resolve 的 get_config 拋 KeyboardInterrupt 時應穿透')
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1500
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good


@pytest.mark.parametrize('failure_kind', [
    pytest.param('systemexit', id='systemexit'),
    pytest.param('keyboardinterrupt', id='keyboardinterrupt'),
])
def test_maybe_reschedule_do_failure_propagates_and_keeps_old_job(failure_kind):
    # Final Polish T2(a)：do_failure_plan 一次一拋（比照 cancel_plan）；do() 拋 SystemExit／
    # KeyboardInterrupt → 穿透、舊 job 保留、無 cancel、pending 空；佇列拋完恢復正常註冊。
    import types
    saved_state = _save_reschedule_state()
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        if failure_kind == 'systemexit':
            fake.do_failure_plan = [SystemExit(9)]
            expected_type = SystemExit
        else:
            fake.do_failure_plan = [KeyboardInterrupt()]
            expected_type = KeyboardInterrupt
        try:
            run_schedule._maybe_reschedule(60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        except expected_type:
            pass
        else:
            raise AssertionError('do() 失敗時例外應穿透 _maybe_reschedule')
        assert fake.do_failure_plan == []
        assert fake.jobs == [old_job]
        assert fake.registered == [old_job]
        assert fake.cancel_calls == []
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert fake.every_calls == [60, 30]
        # 佇列拋完恢復：重試恰註冊一筆新 job 並 cancel 舊 job
        interval, new_job = run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        assert interval == 30
        assert fake.jobs == [new_job] and len(fake.jobs) == 1
        assert fake.cancel_calls == [old_job]
    finally:
        _restore_reschedule_state(saved_state)


def test_warn_reschedule_suppressed_logger_keyboardinterrupt_propagates_after_transition():
    # Final Polish T4①：_warn_reschedule_suppressed 內 logger.warning 拋 KeyboardInterrupt →
    # 穿透（不在 (Exception, SystemExit) 吞例外範圍），但 reason／旗標已先轉態為 'invalid'。
    from unittest.mock import patch
    saved_state = _save_reschedule_state()
    try:
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False

        def ki_warning(*_a, **_k):
            raise KeyboardInterrupt

        with patch.object(run_schedule.logger, 'warning', ki_warning):
            try:
                run_schedule._warn_reschedule_suppressed('invalid', 'invalid interval warning')
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('logger.warning 拋 KeyboardInterrupt 時應穿透')
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'invalid'
        assert run_schedule._RESCHEDULE_SNAPSHOT_FAILED is True
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_logger_info_keyboardinterrupt_propagates_with_new_job_registered():
    # Final Polish T4②：成功重排路徑 logger.info 拋 KeyboardInterrupt → 穿透、tuple 未回
    # （呼叫端持有值不變），但 registry 恰含已註冊的新 job（註冊＋cancel 舊 job 已完成）。
    import types
    from unittest.mock import patch
    saved_state = _save_reschedule_state()
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)

        def ki_info(*_a, **_k):
            raise KeyboardInterrupt

        held = (60, old_job)  # 模擬主迴圈持有的一組 (interval, job)：例外穿透時賦值不發生
        with patch.object(run_schedule.logger, 'info', ki_info):
            try:
                held = run_schedule._maybe_reschedule(
                    60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('logger.info 拋 KeyboardInterrupt 時應穿透')
        assert held == (60, old_job)
        new_job = fake.registered[-1]
        assert fake.jobs == [new_job] and len(fake.jobs) == 1
        assert fake.cancel_calls == [old_job]
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_rollback_cancel_keyboardinterrupt_propagates_without_pending():
    # Final Polish T4④：cancel_plan=[RuntimeError, KeyboardInterrupt]——原 cancel 拋 RuntimeError
    # 觸發 rollback，rollback cancel 拋 KeyboardInterrupt 不被 (Exception, SystemExit) 攔截而穿透，
    # pending 未登記新 job（新 job 仍留在 registry 待呼叫端處理）。
    import types
    saved_state = _save_reschedule_state()
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        fake = _FakeScheduler()
        old_job = fake.every(60).minutes.do(_fake_job_func)
        snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        fake.cancel_plan = [RuntimeError('cancel old failed'), KeyboardInterrupt()]
        try:
            run_schedule._maybe_reschedule(60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=snapshot)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('rollback cancel 拋 KeyboardInterrupt 時應穿透')
        new_job = fake.registered[-1]
        assert fake.cancel_calls == [old_job, new_job]
        assert fake.jobs == [old_job, new_job]
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
    finally:
        _restore_reschedule_state(saved_state)


def test_maybe_reschedule_warn_flag_only_reset_rewarns_same_reason():
    # Final Polish T5（P3-3）：_warn 相容旗標——invalid 警告 1 次、同 invalid 抑制後，
    # 僅設 _RESCHEDULE_SNAPSHOT_FAILED=False（不動 reason），再 invalid 仍重新警告。
    import types
    fake = _FakeScheduler()
    old_job = fake.every(60).minutes.do(_fake_job_func)
    invalid_snapshot = types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES='not-a-number')
    saved_state = _save_reschedule_state()
    records, handler, saved_level = _start_log_capture()

    def warn_count():
        return sum('維持目前排程間隔' in r for r in records)

    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=invalid_snapshot) == (60, old_job)
        assert warn_count() == 1
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'invalid'
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=invalid_snapshot) == (60, old_job)
        assert warn_count() == 1  # 同 invalid 抑制
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False  # 僅旗標：不動 reason
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'invalid'
        assert run_schedule._maybe_reschedule(
            60, old_job, scheduler=fake, job_func=_fake_job_func, snapshot=invalid_snapshot) == (60, old_job)
        assert warn_count() == 2  # flag-only 重置視為原因重置，重新警告
        assert run_schedule._RESCHEDULE_LAST_WARNING_REASON == 'invalid'
        assert run_schedule._RESCHEDULE_SNAPSHOT_FAILED is True
    finally:
        _stop_log_capture(handler, saved_level)
        _restore_reschedule_state(saved_state)
    assert fake.cancel_calls == []
    assert fake.every_calls == [60]
    assert fake.jobs == [old_job]


class _FakeCommittedJob:
    """targeted helper 單元測用假 job：should_run 屬性（可拋錯）＋ run 計數（可拋錯/回傳預設值）。"""

    def __init__(self, *, should_run_value=True, run_return=None, should_run_exc=None, run_exc=None):
        self._should_run_value = should_run_value
        self._run_return = run_return
        self._should_run_exc = should_run_exc
        self._run_exc = run_exc
        self.run_calls = 0

    @property
    def should_run(self):
        if self._should_run_exc is not None:
            raise self._should_run_exc
        return self._should_run_value

    def run(self):
        self.run_calls += 1
        if self._run_exc is not None:
            raise self._run_exc
        return self._run_return


def test_dispatch_committed_job_if_due_guards_and_runs_once():
    # Stage 1 Round2 helper 單元：None／committed 在 pending／不在 registry（含 registry 與
    # pending 兩方向自訂 __eq__ 假陽性須以 is 比對排除）／未到期皆回 False 不跑；pending／
    # registry guard 先於 should_run（拋錯假 job 在 guard 內不觸發 should_run 亦回 False）；
    # 到期回 True 恰跑 1 次且不被 cancel
    saved_state = _save_reschedule_state()
    real_jobs = list(run_schedule.schedule.jobs)
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        assert run_schedule._dispatch_committed_job_if_due(None) is False
        pending_job = _FakeCommittedJob(should_run_value=True)
        run_schedule.schedule.jobs[:] = [pending_job]
        run_schedule._PENDING_ROLLBACK_JOBS[:] = [pending_job]
        assert run_schedule._dispatch_committed_job_if_due(pending_job) is False
        assert pending_job.run_calls == 0
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        stray_job = _FakeCommittedJob(should_run_value=True)
        assert run_schedule._dispatch_committed_job_if_due(stray_job) is False
        assert stray_job.run_calls == 0

        class _EvilEqJob(_FakeCommittedJob):
            def __eq__(self, _other):
                return True

            __hash__ = object.__hash__

        registered_evil = _EvilEqJob(should_run_value=True)
        committed_evil = _EvilEqJob(should_run_value=True)
        run_schedule.schedule.jobs[:] = [registered_evil]
        assert run_schedule._dispatch_committed_job_if_due(committed_evil) is False
        assert committed_evil.run_calls == 0
        # pending 方向 __eq__ 假陽性：committed 已註冊且到期、pending 為另一 __eq__ 恆 True 物件，
        # 須以 is 排除 pending 才會跑（pending 比對若改 == 會誤判 committed 在 pending 而不跑）
        pending_evil = _EvilEqJob(should_run_value=True)
        committed_evil_pending_case = _EvilEqJob(should_run_value=True)
        run_schedule.schedule.jobs[:] = [committed_evil_pending_case]
        run_schedule._PENDING_ROLLBACK_JOBS[:] = [pending_evil]
        assert run_schedule._dispatch_committed_job_if_due(committed_evil_pending_case) is True
        assert committed_evil_pending_case.run_calls == 1
        assert pending_evil.run_calls == 0
        # guard 順序：pending 身分／不在 registry 時先回 False、不觸發 should_run
        # （should_run 拋 AssertionError 亦不穿透；若 should_run 檢查前移至 guard 前會拋錯）
        pending_raising_job = _FakeCommittedJob(
            should_run_exc=AssertionError('pending guard 應先於 should_run'))
        run_schedule.schedule.jobs[:] = [pending_raising_job]
        run_schedule._PENDING_ROLLBACK_JOBS[:] = [pending_raising_job]
        assert run_schedule._dispatch_committed_job_if_due(pending_raising_job) is False
        assert pending_raising_job.run_calls == 0
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        stray_raising_job = _FakeCommittedJob(
            should_run_exc=AssertionError('registry guard 應先於 should_run'))
        run_schedule.schedule.jobs[:] = [pending_raising_job]  # registry 不含 stray
        assert run_schedule._dispatch_committed_job_if_due(stray_raising_job) is False
        assert stray_raising_job.run_calls == 0
        not_due_job = _FakeCommittedJob(should_run_value=False)
        run_schedule.schedule.jobs[:] = [not_due_job]
        assert run_schedule._dispatch_committed_job_if_due(not_due_job) is False
        assert not_due_job.run_calls == 0
        due_job = _FakeCommittedJob(should_run_value=True, run_return='ok')
        run_schedule.schedule.jobs[:] = [due_job]
        assert run_schedule._dispatch_committed_job_if_due(due_job) is True
        assert due_job.run_calls == 1
        assert any(job is due_job for job in run_schedule.schedule.jobs)
    finally:
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


@pytest.mark.parametrize('run_return', [
    pytest.param(run_schedule.schedule.CancelJob, id='canceljob-class'),
    pytest.param(run_schedule.schedule.CancelJob(), id='canceljob-instance'),
])
def test_dispatch_committed_job_if_due_canceljob_return_cancels(run_return):
    # Stage 1 Round2 helper 單元：run 回 CancelJob（類別與實例兩案）皆比照 _run_job
    # 以 schedule.cancel_job 摘除 committed、回 True 恰跑 1 次
    saved_state = _save_reschedule_state()
    real_jobs = list(run_schedule.schedule.jobs)
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        job = _FakeCommittedJob(should_run_value=True, run_return=run_return)
        run_schedule.schedule.jobs[:] = [job]
        assert run_schedule._dispatch_committed_job_if_due(job) is True
        assert job.run_calls == 1
        assert all(registered is not job for registered in run_schedule.schedule.jobs)
    finally:
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


def test_dispatch_committed_job_if_due_should_run_assertion_propagates():
    # Stage 1 Round2 helper 單元：should_run 拋 AssertionError（原生 assert next_run 語意）不吞、穿透同型別
    saved_state = _save_reschedule_state()
    real_jobs = list(run_schedule.schedule.jobs)
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        job = _FakeCommittedJob(should_run_exc=AssertionError('must run _schedule_next_run before'))
        run_schedule.schedule.jobs[:] = [job]
        try:
            run_schedule._dispatch_committed_job_if_due(job)
        except AssertionError:
            pass
        else:
            raise AssertionError('should_run 的 AssertionError 應穿透 helper')
        assert job.run_calls == 0
    finally:
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


@pytest.mark.parametrize('exc_kind', [
    pytest.param('runtimeerror', id='runtimeerror'),
    pytest.param('systemexit', id='systemexit'),
    pytest.param('keyboardinterrupt', id='keyboardinterrupt'),
])
def test_dispatch_committed_job_if_due_run_exception_propagates(exc_kind):
    # Stage 1 Round2 helper 單元：run 拋 RuntimeError／SystemExit／KeyboardInterrupt 各穿透同型別（不吞）
    saved_state = _save_reschedule_state()
    real_jobs = list(run_schedule.schedule.jobs)
    try:
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        if exc_kind == 'runtimeerror':
            exc_type, boom = RuntimeError, RuntimeError('run boom')
        elif exc_kind == 'systemexit':
            exc_type, boom = SystemExit, SystemExit(9)
        else:
            exc_type, boom = KeyboardInterrupt, KeyboardInterrupt()
        job = _FakeCommittedJob(should_run_value=True, run_exc=boom)
        run_schedule.schedule.jobs[:] = [job]
        try:
            run_schedule._dispatch_committed_job_if_due(job)
        except exc_type:
            pass
        else:
            raise AssertionError('run 例外應穿透 helper')
        assert job.run_calls == 1
    finally:
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


class _MainLoopHarness:
    """Stage 1 C 層 main() tick harness：以包裝的真實 schedule.every/do/cancel_job/run_pending
    與可控 _maybe_reschedule/get_config 驅動真實 main()，sleep 以計數/KI 收尾。
    do_stub 為每次註冊包裝帶序號 wrapper（序號對齊 registered_jobs 順序），迴圈內 dispatch
    另以 dispatch_serials 直接記錄被跑 job 身份（不再僅靠 registry 快照＋總次數間接證明）；
    wrapper 內仍呼叫共用 _job_stub 維持 dispatch 次數／啟動次數計數。
    due_selector（建構參數，預設 None）回 serial->True/False/None 決定到期：True 設逾期、
    False 設未來 1 小時、None 不動 next_run；預設 None 維持舊行為（全部強制到期，保既有測）。
    targeted 路徑另以 targeted_dispatch_serials 記錄 _dispatch_committed_job_if_due 的呼叫
    serial（attempt；committed 為 None 或從未註冊記 -1）；dispatch_serials 為實際跑到的 job
    （actual）：targeted 路徑下 job_func 僅經 committed.run() 觸發故兩者在此交集一致，
    run_pending 路徑下 dispatch_serials 同理僅含實際被跑者，pending serial 不會出現。
    schedule.jobs 與 patch、singleton 鎖 fd 與 owner token、_PENDING_ROLLBACK_JOBS/_RESCHEDULE_* 與主迴圈
    錯誤抑制全域狀態於 __exit__ 精確還原（conftest 無 autouse 還原這些全域），避免污染其他測試。"""

    def __init__(self, due_selector=None):
        import sanitize_util
        self.due_selector = due_selector
        self.prior_lock_fd = run_schedule._RUN_LOCK_FD
        self.prior_lock_owner_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
        self.real_job = run_schedule.job
        self.real_maybe_reschedule = run_schedule._maybe_reschedule
        self.real_dispatch_committed = run_schedule._dispatch_committed_job_if_due
        self.real_every = run_schedule.schedule.every
        self.real_cancel_job = run_schedule.schedule.cancel_job
        self.real_run_pending = run_schedule.schedule.run_pending
        self.real_sleep = run_schedule.time.sleep
        self._sanitize_util = sanitize_util
        self.real_get_config = sanitize_util.get_config
        self.real_jobs = list(run_schedule.schedule.jobs)
        self.saved_reschedule_state = _save_reschedule_state()
        # 可控旋鈕（測試於進入 with 前設定）
        self.maybe_stub = None  # 設定時取代 _maybe_reschedule（C1 用）；None 為真實 helper
        self.get_config_impl = None  # 設定時 get_config 改走此無參 callable；None 回目前同間隔快照
        self.cancel_failures_remaining = 0  # 前 N 次 cancel_job 拋例外且不委派真實 cancel
        self.cancel_failure_factory = None  # 設定時前 N 次 cancel 改拋此 callable 回傳的例外（如 lambda: SystemExit(9)）；None 為 RuntimeError
        self.do_failures_remaining = 0  # 前 N 次迴圈內 do() 拋例外且不註冊（啟動時首次註冊不受影響，見 _every_stub 的 in_loop 守衛）
        self.do_failure_factory = None  # 設定時迴圈內 do() 失敗改拋此 callable 回傳的例外；None 為 RuntimeError（比照 cancel_failure_factory）
        self.sleep1_ki_on_call = None  # 第 N 次 sleep(1) 拋 KeyboardInterrupt 收尾（1-indexed）
        # 計數與逐 tick 快照
        self.in_loop = False
        self.startup_job_calls = 0
        self.dispatch_calls = []
        self.dispatch_serials = []  # 迴圈內每次實際 dispatch 的 job 序號（actual；對齊 registered_jobs 順序）
        self.targeted_dispatch_serials = []  # targeted helper 呼叫序號（attempt；None/從未註冊記 -1）
        self.run_pending_calls = []
        self.every_calls = []
        self.registered_jobs = []
        self.cancel_calls = []
        self.sleeps = []
        self.sleep1_calls = 0
        self.sleep_snapshots = []
        self.get_config_calls = 0

    def _job_stub(self, *_a, **_k):
        if self.in_loop:
            self.dispatch_calls.append(True)
        else:
            self.startup_job_calls += 1

    def _every_stub(self, interval):
        self.every_calls.append(interval)
        builder = self.real_every(interval)
        real_do = builder.do

        def do_stub(job_func, _real_do=real_do):
            if self.in_loop and self.do_failures_remaining > 0:
                self.do_failures_remaining -= 1
                if self.do_failure_factory is not None:
                    raise self.do_failure_factory()
                raise RuntimeError('fake do() registration failed')
            serial = len(self.registered_jobs)  # 本次註冊序號＝append 前 registered_jobs 長度（與回傳 job 一一對齊）

            def wrapped_job(_job_func=job_func, _serial=serial):
                if self.in_loop:
                    self.dispatch_serials.append(_serial)
                return _job_func()

            registered_job = _real_do(wrapped_job)
            self.registered_jobs.append(registered_job)
            return registered_job

        builder.do = do_stub
        return builder

    def _cancel_stub(self, job_to_cancel):
        self.cancel_calls.append(job_to_cancel)
        if self.cancel_failures_remaining > 0:
            self.cancel_failures_remaining -= 1
            if self.cancel_failure_factory is not None:
                raise self.cancel_failure_factory()
            raise RuntimeError('fake cancel_job failed')
        return self.real_cancel_job(job_to_cancel)

    def _serial_for_job(self, target_job):
        # 以 identity 對照 registered_jobs 序號（勿用 ==，避免自訂 __eq__ 干擾）；從未註冊回 None
        for serial, registered_job in enumerate(self.registered_jobs):
            if registered_job is target_job:
                return serial
        return None

    def _apply_due_selector(self):
        # 對 registry 全部 job（含 pending）套用 due_selector：True 逾期、False 未來 1h、None 不動；
        # selector 為 None（建構預設）維持舊行為：全部強制到期
        now = datetime.now()
        for registered_job in list(run_schedule.schedule.jobs):
            if self.due_selector is None:
                decision = True
            else:
                serial = self._serial_for_job(registered_job)
                decision = self.due_selector(serial) if serial is not None else None
            if decision is True:
                registered_job.next_run = now - timedelta(seconds=1)
            elif decision is False:
                registered_job.next_run = now + timedelta(hours=1)
            # decision is None：不動 next_run（維持註冊/重排時刻計算值）

    def _run_pending_stub(self):
        self.run_pending_calls.append(True)
        self._apply_due_selector()
        return self.real_run_pending()

    def _dispatch_stub(self, committed_job):
        # targeted 路徑：先對 registry 全部 job（含 pending）套用 selector（pending 設到期
        # 以證明其不被執行），記錄 attempt 序號後委派真實 helper；回傳 helper 結果
        self._apply_due_selector()
        serial = self._serial_for_job(committed_job) if committed_job is not None else None
        self.targeted_dispatch_serials.append(serial if serial is not None else -1)
        return self.real_dispatch_committed(committed_job)

    def _sleep_stub(self, seconds):
        self.sleeps.append(seconds)
        if seconds == 1:
            self.sleep1_calls += 1
        self.sleep_snapshots.append({
            'seconds': seconds,
            'run_pending_calls': len(self.run_pending_calls),
            'dispatch_calls': len(self.dispatch_calls),
            'dispatch_serials': list(self.dispatch_serials),
            'targeted_dispatch_serials': list(self.targeted_dispatch_serials),
            'pending_jobs': list(run_schedule._PENDING_ROLLBACK_JOBS),
            'jobs': list(run_schedule.schedule.jobs),
            'get_config_calls': self.get_config_calls,
            'next_runs': [getattr(registered_job, 'next_run', None)
                          for registered_job in run_schedule.schedule.jobs],
        })
        if seconds == 1 and self.sleep1_ki_on_call is not None and self.sleep1_calls >= self.sleep1_ki_on_call:
            raise KeyboardInterrupt

    def _get_config_stub(self):
        self.in_loop = True
        self.get_config_calls += 1
        if self.get_config_impl is not None:
            return self.get_config_impl()
        import types
        return types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=run_schedule.INTERVAL_MINUTES)

    def _maybe_stub_wrapper(self, *a, **k):
        self.in_loop = True
        return self.maybe_stub(*a, **k)

    def __enter__(self):
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None  # 比照 fd：prior 已於 __init__ 保存，main 取得新 token 後 __exit__ 還原
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS = None
        run_schedule.job = self._job_stub  # 啟動 job() 與註冊 job 皆走此 stub（不打子行程）
        if self.maybe_stub is not None:
            run_schedule._maybe_reschedule = self._maybe_stub_wrapper
        run_schedule.schedule.every = self._every_stub
        run_schedule.schedule.cancel_job = self._cancel_stub
        run_schedule.schedule.run_pending = self._run_pending_stub
        run_schedule._dispatch_committed_job_if_due = self._dispatch_stub
        run_schedule.time.sleep = self._sleep_stub
        self._sanitize_util.get_config = self._get_config_stub
        return self

    def __exit__(self, *_exc_info):
        run_schedule.job = self.real_job
        run_schedule._maybe_reschedule = self.real_maybe_reschedule
        run_schedule.schedule.every = self.real_every
        run_schedule.schedule.cancel_job = self.real_cancel_job
        run_schedule.schedule.run_pending = self.real_run_pending
        run_schedule._dispatch_committed_job_if_due = self.real_dispatch_committed
        run_schedule.time.sleep = self.real_sleep
        self._sanitize_util.get_config = self.real_get_config
        run_schedule.schedule.jobs[:] = self.real_jobs
        _restore_reschedule_state(self.saved_reschedule_state)
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = self.prior_lock_fd  # 沿用既有 main 測試的 _RUN_LOCK_FD 還原 pattern
        run_schedule._RUN_LOCK_OWNER_TOKEN = self.prior_lock_owner_token  # 比照 fd：還原 __init__ 保存的 prior token
        if isinstance(acquired_fd, int) and acquired_fd != self.prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass
        return False

    def run_main(self):
        try:
            run_schedule.main()
            raise AssertionError('main should have exited via KeyboardInterrupt path')
        except SystemExit as e:
            assert e.code == 0


def test_mainloop_harness_dispatch_stub_records_minus_one_for_none_and_never_registered():
    # Stage 1 Round2 P3-2：harness _dispatch_stub 直接呼叫 None／從未註冊假 job 皆記 attempt -1、
    # 回 False 且 actual（dispatch_serials/dispatch_calls）恆空、不執行未註冊 job
    harness = _MainLoopHarness()
    with harness:
        assert harness._dispatch_stub(None) is False
        never_registered_job = _FakeCommittedJob(should_run_value=True)
        assert harness._dispatch_stub(never_registered_job) is False
        assert harness.targeted_dispatch_serials == [-1, -1]
        assert harness.dispatch_serials == []
        assert harness.dispatch_calls == []
        assert never_registered_job.run_calls == 0


def test_main_reschedule_failures_do_not_block_dispatch():
    # Stage 1 C1：_maybe_reschedule 連續拋 RuntimeError 兩輪、第三輪 KeyboardInterrupt 退出：
    # 主迴圈容錯後仍 dispatch（run_pending ≥2 次、到期舊 job 有被 dispatch，修前為 0），
    # 同類別連續失敗僅警告一次（log 抑制）；sleep 以計數紀錄、KI 由第三輪 _maybe 收尾
    harness = _MainLoopHarness()
    rounds = []

    def flaky_maybe(current_interval, scheduled_job):
        rounds.append((current_interval, scheduled_job))
        if len(rounds) <= 2:
            raise RuntimeError('reschedule boom')
        raise KeyboardInterrupt

    harness.maybe_stub = flaky_maybe
    records, handler, saved_level = _start_log_capture()
    try:
        with harness:
            harness.run_main()
    finally:
        _stop_log_capture(handler, saved_level)
    assert len(rounds) == 3
    assert harness.startup_job_calls == 1  # 啟動時 job() 一次（與迴圈 dispatch 分開計數）
    assert len(harness.run_pending_calls) >= 2
    assert len(harness.run_pending_calls) == 2
    assert len(harness.dispatch_calls) == 2  # 到期舊 job 每輪故障後仍被 dispatch
    assert harness.sleeps == [1, 1]
    assert harness.every_calls == [run_schedule.INTERVAL_MINUTES]
    assert len(harness.registered_jobs) == 1
    assert sum('重排檢查失敗' in r for r in records) == 1  # 同類別連續失敗僅警告一次


def test_main_pending_then_bad_snapshot_tick_cleans_and_dispatches_old_once():
    # Stage 1 C2／Round2：雙重 cancel 失敗製造 pending（tick1）+ 壞快照 tick（tick2）：
    # tick1 pending 非空改 targeted dispatch——舊 job（序號 0）到期執行 1 次、已設到期的
    # pending（序號 1）actual 0 次；tick2 先清理 pending 再走快照失敗路徑，
    # 清理後 run_pending 舊 job 再執行 1 次（累計 [0, 0]）、pending 計數 0；sleep 第二次 KI 收尾
    import types
    harness = _MainLoopHarness(due_selector=lambda serial: {0: True, 1: True}.get(serial))
    harness.cancel_failures_remaining = 2  # tick1 cancel 舊 job + rollback cancel 新 job 皆失敗
    harness.sleep1_ki_on_call = 2
    snapshot_calls = []

    def get_config_impl():
        snapshot_calls.append(True)
        if len(snapshot_calls) == 1:
            return types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
        return None  # tick2 壞快照

    harness.get_config_impl = get_config_impl
    records, handler, saved_level = _start_log_capture()
    try:
        with harness:
            harness.run_main()
    finally:
        _stop_log_capture(handler, saved_level)
    assert len(harness.registered_jobs) == 2
    old_job, pending_job = harness.registered_jobs
    assert harness.startup_job_calls == 1
    assert harness.every_calls == [run_schedule.INTERVAL_MINUTES, 30]
    assert harness.cancel_calls == [old_job, pending_job, pending_job, old_job]  # tick1 兩次失敗 + tick2 清理 pending + StageB 退出摘除當輪 committed 舊 job
    assert harness.get_config_calls == 2
    assert harness.run_pending_calls == [True]  # 僅 tick2 清理後 run_pending（tick1 走 targeted）
    assert harness.targeted_dispatch_serials == [0]  # tick1 targeted 僅 committed 序號 0
    assert len(harness.dispatch_calls) == 2  # tick1 targeted + tick2 run_pending 各 1 次
    assert harness.sleeps == [1, 1]
    tick1_snapshot, tick2_snapshot = harness.sleep_snapshots
    assert tick1_snapshot['run_pending_calls'] == 0 and tick1_snapshot['dispatch_calls'] == 1
    assert tick1_snapshot['targeted_dispatch_serials'] == [0]
    assert tick1_snapshot['dispatch_serials'] == [0]  # tick1 targeted 舊 job 恰 1 次（pending 序號 1 未被跑）
    assert tick1_snapshot['pending_jobs'] == [pending_job]
    assert tick1_snapshot['jobs'] == [old_job, pending_job]
    assert tick2_snapshot['pending_jobs'] == []  # pending tag 計數 0
    assert tick2_snapshot['jobs'] == [old_job]  # registry 僅舊 job，被 dispatch 者即舊 job
    assert tick2_snapshot['targeted_dispatch_serials'] == [0]  # tick2 清理後回 run_pending 路徑，不再 targeted
    assert tick2_snapshot['dispatch_serials'] == [0, 0]  # tick2 run_pending 舊 job 再 1 次
    assert harness.dispatch_serials == [0, 0]
    assert harness.dispatch_serials.count(1) == 0  # pending job（序號 1）從未被 dispatch
    assert sum('重排檢查失敗' in r for r in records) == 1


def _run_main_pending_cleanup_failure_case(cancel_failure_factory, expected_error_name):
    # Stage 1 C3／Round2 共用本體（RuntimeError／SystemExit 版鏡像）：cancel 失敗製造 pending
    # （tick1）+ 清理再失敗（tick2）期間 targeted 僅 dispatch committed 序號 0（selector 並將
    # pending 序號 1 設逾期以證明其不跑）；恢復 tick（tick3）清理成功並完成重排，registry 恰
    # [序號 2]、序號 2 未到期不跑且 next_run 為重排時刻+30m；sleep 第三次 KI 收尾
    import types
    harness = _MainLoopHarness(
        due_selector=lambda serial: {0: True, 1: True, 2: None}.get(serial))
    harness.cancel_failures_remaining = 3  # tick1 兩次失敗製造 pending + tick2 清理 pending 再失敗
    if cancel_failure_factory is not None:
        harness.cancel_failure_factory = cancel_failure_factory
    harness.sleep1_ki_on_call = 3
    harness.get_config_impl = lambda: types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
    records, handler, saved_level = _start_log_capture()
    before = datetime.now()
    try:
        with harness:
            harness.run_main()
    finally:
        _stop_log_capture(handler, saved_level)
    after = datetime.now()
    assert len(harness.registered_jobs) == 3
    old_job, pending_job, recovered_job = harness.registered_jobs
    assert harness.startup_job_calls == 1
    assert harness.every_calls == [run_schedule.INTERVAL_MINUTES, 30, 30]
    # tick1 cancel 舊+rollback、tick2 清理失敗、tick3 清理 pending+cancel 舊 + StageB 退出摘除當輪 committed 恢復 job
    assert harness.cancel_calls == [old_job, pending_job, pending_job, pending_job, old_job, recovered_job]
    assert harness.sleeps == [1, 1, 1]
    # 總計 2 次且 tick3 恢復重排必取快照，故 tick2 死在清理（取得快照前）未增 get_config
    assert harness.get_config_calls == 2
    tick1_snapshot, tick2_snapshot = harness.sleep_snapshots[:2]
    assert tick1_snapshot['run_pending_calls'] == 0  # pending 非空不走 run_pending，改 targeted
    assert tick1_snapshot['dispatch_calls'] == 1  # targeted 恰跑 committed 序號 0 一次
    assert tick1_snapshot['targeted_dispatch_serials'] == [0]
    assert tick1_snapshot['dispatch_serials'] == [0]  # pending 序號 1 actual 0（已設逾期仍不跑）
    assert tick1_snapshot['pending_jobs'] == [pending_job]
    assert tick1_snapshot['jobs'] == [old_job, pending_job]
    assert tick1_snapshot['get_config_calls'] == 1  # tick1 取得合法快照後重排失敗製造 pending
    assert tick1_snapshot['next_runs'][1] <= datetime.now()  # tick1 時 pending next_run 副本已逾期（selector 設到期）
    assert tick2_snapshot['get_config_calls'] == 1  # tick2 死在清理 pending（取得快照前），未再呼叫 get_config
    assert tick2_snapshot['run_pending_calls'] == 0
    assert tick2_snapshot['dispatch_calls'] == 2  # targeted 再跑序號 0 一次（累計 [0, 0]）
    assert tick2_snapshot['targeted_dispatch_serials'] == [0, 0]
    assert tick2_snapshot['dispatch_serials'] == [0, 0]
    assert tick2_snapshot['pending_jobs'] == [pending_job]
    assert tick2_snapshot['jobs'] == [old_job, pending_job]
    assert pending_job.next_run <= datetime.now()  # pending 確已逾期（selector 設到期）仍從未被跑
    recovery_snapshot = harness.sleep_snapshots[2]
    assert recovery_snapshot['get_config_calls'] == 2  # 恢復 tick 取得合法快照後完成重排
    assert recovery_snapshot['run_pending_calls'] == 1
    assert recovery_snapshot['dispatch_calls'] == 2  # 恢復 tick 未增任何 actual dispatch
    assert recovery_snapshot['targeted_dispatch_serials'] == [0, 0]  # 清理後回 run_pending 路徑
    assert recovery_snapshot['dispatch_serials'] == [0, 0]  # 序號 2 未到期不跑
    assert recovery_snapshot['pending_jobs'] == []
    assert recovery_snapshot['jobs'] == [recovered_job]  # 恢復後 registry 恰 [序號 2]
    assert harness.dispatch_serials == [0, 0]
    assert harness.dispatch_serials.count(1) == 0  # pending job（序號 1）從未被 dispatch
    assert harness.dispatch_serials.count(2) == 0  # 恢復 job（序號 2）未到期、actual 不增
    assert len(harness.run_pending_calls) == 1
    assert len(harness.dispatch_calls) == 2
    # recovered next_run 為重排時刻+30m（±10s 窗；重排時刻落在 before/after 間）
    assert before + timedelta(minutes=30, seconds=-10) <= recovered_job.next_run
    assert recovered_job.next_run <= after + timedelta(minutes=30, seconds=10)
    assert sum('重排檢查失敗' in r for r in records) == 1  # tick1/tick2 同類別僅警告一次，tick3 成功後重置
    assert any('重排檢查失敗' in r and expected_error_name in r for r in records)


def test_main_pending_cleanup_failure_dispatches_committed_until_recovery():
    # Stage 1 C3／Round2：RuntimeError 版（見共用本體 _run_main_pending_cleanup_failure_case）
    _run_main_pending_cleanup_failure_case(None, 'RuntimeError')


def test_main_systemexit_reschedule_failures_do_not_block_dispatch():
    # Stage 1 C（P2-2a）：_maybe_reschedule 連拋 SystemExit(9) 兩輪、第三輪 KeyboardInterrupt 退出：
    # SystemExit 與 RuntimeError（C1）同樣被 main 容錯——pending 為空時逐 tick 仍 run_pending／
    # dispatch 舊 job 各恰一次，SystemExit 類別警告僅一次；sleep 以計數紀錄、KI 由第三輪 _maybe 收尾
    harness = _MainLoopHarness()
    rounds = []

    def flaky_maybe(current_interval, scheduled_job):
        rounds.append((current_interval, scheduled_job))
        if len(rounds) <= 2:
            raise SystemExit(9)
        raise KeyboardInterrupt

    harness.maybe_stub = flaky_maybe
    records, handler, saved_level = _start_log_capture()
    try:
        with harness:
            harness.run_main()
    finally:
        _stop_log_capture(handler, saved_level)
    assert len(rounds) == 3
    assert harness.startup_job_calls == 1  # 啟動時 job() 一次（與迴圈 dispatch 分開計數）
    assert len(harness.run_pending_calls) == 2
    assert len(harness.dispatch_calls) == 2  # 到期舊 job 每輪 SystemExit 後仍被 dispatch
    assert harness.dispatch_serials == [0, 0]  # 兩輪 dispatch 者皆為序號 0 舊 job
    assert harness.sleeps == [1, 1]
    assert harness.every_calls == [run_schedule.INTERVAL_MINUTES]
    assert len(harness.registered_jobs) == 1
    assert sum('重排檢查失敗' in r for r in records) == 1  # 同類別連續失敗僅警告一次
    assert any('重排檢查失敗' in r and 'SystemExit' in r for r in records)
    assert len(harness.sleep_snapshots) == 2
    for tick_index, tick_snapshot in enumerate(harness.sleep_snapshots, start=1):
        assert tick_snapshot['run_pending_calls'] == tick_index  # 逐 tick 恰遞增一次
        assert tick_snapshot['dispatch_calls'] == tick_index
        assert tick_snapshot['dispatch_serials'] == [0] * tick_index
        assert tick_snapshot['pending_jobs'] == []
        assert tick_snapshot['jobs'] == list(harness.registered_jobs)  # 僅舊 job 在 registry


def test_main_reschedule_error_relogs_after_successful_tick():
    # Stage 1 P3：端到端釘選 main else 分支的 _reset_main_reschedule_error()——tick1 拋
    # RuntimeError（首次警告）、tick2 成功回傳目前 (interval, job)（重置抑制、正常 dispatch）、
    # tick3 再拋 RuntimeError 須重新警告、tick4 KeyboardInterrupt 收尾；若 else 分支 reset
    # 被移除（變異為 pass），tick3 不再 log、總次數為 1 而非 2
    harness = _MainLoopHarness()
    rounds = []

    def flaky_maybe(current_interval, scheduled_job):
        rounds.append((current_interval, scheduled_job))
        if len(rounds) == 1:
            raise RuntimeError('reschedule boom')
        if len(rounds) == 2:
            return (current_interval, scheduled_job)
        if len(rounds) == 3:
            raise RuntimeError('reschedule boom again')
        raise KeyboardInterrupt

    harness.maybe_stub = flaky_maybe
    records, handler, saved_level = _start_log_capture()
    try:
        with harness:
            harness.run_main()
    finally:
        _stop_log_capture(handler, saved_level)
    assert len(rounds) == 4
    assert all(interval == run_schedule.INTERVAL_MINUTES for interval, _job in rounds)
    assert all(job is harness.registered_jobs[0] for _interval, job in rounds)  # tick2 原樣回傳舊 job
    assert harness.startup_job_calls == 1  # 啟動時 job() 一次（與迴圈 dispatch 分開計數）
    assert len(harness.run_pending_calls) == 3
    assert len(harness.dispatch_calls) == 3  # pending 恆空：故障與成功 tick 每 tick dispatch 恰 1 次
    assert harness.dispatch_serials == [0, 0, 0]  # 三 tick dispatch 者皆為序號 0 舊 job
    assert harness.sleeps == [1, 1, 1]
    assert harness.every_calls == [run_schedule.INTERVAL_MINUTES]
    assert len(harness.registered_jobs) == 1
    # tick1 首次警告 + tick3 重置後重新警告 == 2；tick2 成功不 log 此錯誤
    assert sum('重排檢查失敗' in r for r in records) == 2
    assert sum('重排檢查失敗' in r and 'RuntimeError' in r for r in records) == 2
    assert len(harness.sleep_snapshots) == 3
    for tick_index, tick_snapshot in enumerate(harness.sleep_snapshots, start=1):
        assert tick_snapshot['run_pending_calls'] == tick_index  # 逐 tick 恰遞增一次
        assert tick_snapshot['dispatch_calls'] == tick_index
        assert tick_snapshot['dispatch_serials'] == [0] * tick_index
        assert tick_snapshot['pending_jobs'] == []
        assert tick_snapshot['jobs'] == list(harness.registered_jobs)  # 僅舊 job 在 registry


def test_main_warn_logger_keyboardinterrupt_exits_gracefully():
    # Stage 1 C（P3 KI 邊界）：_warn 內 logger.error 拋 KeyboardInterrupt 時，主迴圈呼叫處攔截
    # 轉 sys.exit(0) 優雅退出（run_main 斷言 SystemExit code 0），不以 traceback 退出、本輪不 dispatch；
    # 旗標於 log 前已轉態由 ki_error 內就地捕捉證明（attempt 時=='RuntimeError'，捕捉在 raise KI 前進行；
    # StageB 退出邊界已重置為 None）
    from unittest.mock import patch
    harness = _MainLoopHarness()
    rounds = []
    error_attempts = []
    flag_at_attempts = []

    def raising_maybe(current_interval, scheduled_job):
        rounds.append((current_interval, scheduled_job))
        raise RuntimeError('reschedule boom')

    harness.maybe_stub = raising_maybe

    def ki_error(*_a, **_k):
        # 就地捕捉：必須在 raise KeyboardInterrupt 前讀旗標，此時 _warn 已先轉態
        flag_at_attempts.append(run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS)
        error_attempts.append(_a[0] if _a else '')
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    flag_during = None
    try:
        with harness:
            with patch.object(run_schedule.logger, 'error', ki_error):
                harness.run_main()
            flag_during = run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS
    finally:
        _stop_log_capture(handler, saved_level)
    assert len(rounds) == 1
    assert flag_at_attempts == ['RuntimeError']  # attempt 時旗標已先轉態（ki_error 內 raise 前就地捕捉）
    assert flag_during is None  # StageB：main 退出 finally 已重置主迴圈錯誤抑制旗標（邊界值）
    assert len(error_attempts) == 1 and 'RuntimeError' in str(error_attempts[0])  # 嘗試次數／訊息斷言保留
    assert harness.startup_job_calls == 1
    assert harness.run_pending_calls == []
    assert harness.dispatch_calls == []
    assert harness.dispatch_serials == []
    assert harness.sleeps == []
    assert sum('排程已停止（使用者中斷）' in r for r in records) == 1


def test_main_pending_cleanup_systemexit_dispatches_committed_until_recovery():
    # Stage 1 C（P2-2b）／Round2：C3 的 SystemExit 版——cancel 失敗改拋 SystemExit(9)（雙重 cancel
    # 製造 pending、清理再失敗）：兩故障 tick 皆僅 targeted dispatch committed 序號 0，恢復 tick
    # 清理成功並完成重排；sleep 第三次 KI 收尾（本體見 _run_main_pending_cleanup_failure_case）
    _run_main_pending_cleanup_failure_case(lambda: SystemExit(9), 'SystemExit')


def test_main_pending_cleanup_failure_committed_not_due_never_dispatches():
    # Stage 1 Round2：committed 未到期（selector 序號 0=False、pending 序號 1=True、恢復序號 2=None）：
    # targeted 兩 tick（tick1 製造 pending、tick2 清理再失敗）helper 皆因 should_run=False 不跑，
    # 恢復 tick run_pending 亦不跑未到期恢復 job——3 tick actual 恆空、pending next_run 確已逾期、
    # sleeps=[1,1,1] 不忙轉；sleep 第三次 KI 收尾
    import types
    harness = _MainLoopHarness(
        due_selector=lambda serial: {0: False, 1: True, 2: None}.get(serial))
    harness.cancel_failures_remaining = 3  # tick1 兩次失敗製造 pending + tick2 清理 pending 再失敗
    harness.sleep1_ki_on_call = 3
    harness.get_config_impl = lambda: types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
    records, handler, saved_level = _start_log_capture()
    try:
        with harness:
            harness.run_main()
    finally:
        _stop_log_capture(handler, saved_level)
    assert len(harness.registered_jobs) == 3
    old_job, pending_job, recovered_job = harness.registered_jobs
    assert harness.dispatch_serials == []  # 3 tick actual 恆空
    assert harness.dispatch_calls == []
    assert harness.targeted_dispatch_serials == [0, 0]  # targeted 嘗試兩 tick（僅 tick3 前）
    assert harness.sleeps == [1, 1, 1]  # 每 tick 仍睡 1 秒，不忙轉
    assert len(harness.sleep_snapshots) == 3
    for tick_snapshot in harness.sleep_snapshots:
        assert tick_snapshot['dispatch_serials'] == []
        assert tick_snapshot['dispatch_calls'] == 0
    assert harness.sleep_snapshots[0]['pending_jobs'] == [pending_job]
    assert harness.sleep_snapshots[1]['pending_jobs'] == [pending_job]
    assert harness.sleep_snapshots[0]['jobs'] == [old_job, pending_job]
    assert harness.sleep_snapshots[1]['jobs'] == [old_job, pending_job]
    assert harness.sleep_snapshots[2]['pending_jobs'] == []
    assert harness.sleep_snapshots[2]['jobs'] == [recovered_job]
    assert harness.run_pending_calls == [True]  # 僅恢復 tick（tick3）走 run_pending
    assert pending_job.next_run <= datetime.now()  # pending 確已逾期（selector 設到期）仍不跑
    assert harness.get_config_calls == 2  # tick2 死在清理（tick1/tick3 各一次）
    assert sum('重排檢查失敗' in r for r in records) == 1


def test_main_true_helper_do_registration_failure_dispatches_old_until_recovery():
    # Final Polish T2(b)：真實 _maybe_reschedule + do_failure_factory 旋鈕——迴圈內 do() 連續
    # 註冊失敗兩輪（tick1/tick2）：逐 tick 仍 dispatch 舊 job 恰 1 次、警告僅 1 次、無多餘成功註冊；
    # 恢復輪（tick3）恰註冊一次新 job 並 cancel 舊 job，registry 恰 1 筆；sleep 第三次 KI 收尾。
    import types
    harness = _MainLoopHarness(due_selector=lambda s: True if s in (0, 1) else None)
    harness.do_failures_remaining = 2
    harness.sleep1_ki_on_call = 3
    harness.get_config_impl = lambda: types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=30)
    records, handler, saved_level = _start_log_capture()
    try:
        with harness:
            harness.run_main()
    finally:
        _stop_log_capture(handler, saved_level)
    assert harness.startup_job_calls == 1
    assert harness.every_calls == [run_schedule.INTERVAL_MINUTES, 30, 30, 30]
    assert len(harness.registered_jobs) == 2  # 僅啟動舊 job + 恢復輪新 job，失敗輪無多餘註冊
    old_job, recovered_job = harness.registered_jobs
    assert harness.cancel_calls == [old_job, recovered_job]  # 恢復輪 cancel 舊 job + StageB 退出摘除當輪 committed 恢復 job
    assert harness.sleeps == [1, 1, 1]
    assert harness.get_config_calls == 3
    assert harness.dispatch_serials == [0, 0, 1]  # 前兩 tick dispatch 舊 job 各恰一次，恢復輪 dispatch 新 job
    assert sum('重排檢查失敗' in r for r in records) == 1  # tick1/tick2 同類別僅警告一次，tick3 成功後重置
    assert len(harness.sleep_snapshots) == 3
    for tick_index, tick_snapshot in enumerate(harness.sleep_snapshots, start=1):
        assert tick_snapshot['dispatch_calls'] == tick_index  # 逐 tick dispatch 恰遞增一次
        assert tick_snapshot['pending_jobs'] == []
    assert harness.sleep_snapshots[0]['dispatch_serials'] == [0]
    assert harness.sleep_snapshots[1]['dispatch_serials'] == [0, 0]
    assert harness.sleep_snapshots[0]['jobs'] == [old_job]
    assert harness.sleep_snapshots[1]['jobs'] == [old_job]
    recovery_snapshot = harness.sleep_snapshots[2]
    assert recovery_snapshot['dispatch_serials'] == [0, 0, 1]
    assert recovery_snapshot['jobs'] == [recovered_job]  # 恢復輪恰註冊一次、registry 恰 1 筆


def test_main_first_registration_double_failure_returns_1_without_secrets():
    # Final Polish T3①／S1 + Stage2 B：擇一寫法為「改寫本既有測為兩階段」（保留原機密斷言）。
    # 首次註冊與 fallback 60 註冊皆拋含機密 RuntimeError → main 回傳 1（非拋出、無 traceback），
    # every 序列 [30, 60]；log 只含類別名，兩機密字串皆不入 log。
    # 兩階段共用同一 try、階段間不重置 _RUN_LOCK_FD／不手動關 fd（禁用會在 __enter__
    # 重置 fd 而遮蔽此性質的 _MainLoopHarness），以證明 return 1 出口經 finally 釋鎖後
    # 可再次 main()；外層 finally 僅作 teardown，不得搬到階段間。
    import state_util
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    every_calls = []
    job_calls = []
    # setup：先確保鎖檔存在以釘選 inode（釋放只關 fd、不刪／不重建鎖檔，inode 應不變）
    lock_path = run_schedule.STATE_PATH + '.run.lock'
    _setup_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(_setup_fd)
    _setup_lock_stat = os.stat(lock_path)
    setup_lock_inode = (_setup_lock_stat.st_dev, _setup_lock_stat.st_ino)

    def flaky_every(interval):
        every_calls.append(interval)
        if len(every_calls) == 1:
            raise RuntimeError('FIRST_REG_SECRET_ONE')
        if len(every_calls) == 2:
            raise RuntimeError('SECOND_REG_SECRET_TWO')
        return real_every(interval)  # 第三次起委派真實 every（階段二用）

    stage2_during_jobs = []

    def ki_pending(*a, **k):
        stage2_during_jobs[:] = list(run_schedule.schedule.jobs)  # 階段二退出清理前捕捉 during registry
        raise KeyboardInterrupt

    def ki_sleep(s):
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.INTERVAL_MINUTES = 30  # 與 fallback 60 區分，釘選兩次註冊間隔
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = flaky_every
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = ki_sleep
        # 階段一：前兩次 every 拋機密 RuntimeError，main 回傳 1 而非拋出第二次註冊例外
        result = run_schedule.main()
        assert result == 1
        assert every_calls == [30, 60]
        assert len(job_calls) == 1
        assert run_schedule.schedule.jobs == []
        log_text = '\n'.join(records)
        assert 'RuntimeError' in log_text and '60' in log_text
        assert 'FIRST_REG_SECRET_ONE' not in log_text
        assert 'SECOND_REG_SECRET_TWO' not in log_text
        # 關鍵斷言（任何 teardown 前）：finally 已釋鎖且鎖檔原 inode 仍在
        assert run_schedule._RUN_LOCK_FD is None
        probe_fd = state_util.try_acquire_lock(run_schedule.STATE_PATH)
        assert isinstance(probe_fd, int)  # 探針成功取得＝flock 已釋放（立即關閉探針自開 fd）
        os.close(probe_fd)
        assert os.path.exists(lock_path)
        _after_stage1_lock_stat = os.stat(lock_path)
        assert (_after_stage1_lock_stat.st_dev, _after_stage1_lock_stat.st_ino) == setup_lock_inode
        # 階段二：同一 try 內不重置 _RUN_LOCK_FD 再呼叫 main()（INTERVAL 設 60 避重註冊噪音；
        # sleep／run_pending 皆 KI 收尾），預期 SystemExit(0)
        run_schedule.INTERVAL_MINUTES = 60
        try:
            run_schedule.main()
            raise AssertionError('階段二 main 應經 KI 以 SystemExit(0) 退出')
        except SystemExit as e:
            assert e.code == 0
        assert every_calls == [30, 60, 60]
        assert len(stage2_during_jobs) == 1  # 階段二退出清理前恰註冊 1 筆
        assert stage2_during_jobs[0].interval == 60
        assert run_schedule.schedule.jobs == []  # StageB：階段二退出 finally 已摘除其 job
        assert len(job_calls) == 2  # 啟動 job 總計：階段一 1 次 + 階段二 1 次
        assert run_schedule._RUN_LOCK_FD is None  # 階段二出口亦經 finally 釋鎖
        assert os.path.exists(lock_path)
        _after_stage2_lock_stat = os.stat(lock_path)
        assert (_after_stage2_lock_stat.st_dev, _after_stage2_lock_stat.st_ino) == setup_lock_inode
    finally:
        # teardown：還原 patched 與 prior fd（沿用既有 pattern；僅此處，不得在階段間執行）
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        _stop_log_capture(handler, saved_level)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def _run_first_registration_double_failure_delta_case(cancel_fails):
    # Round2 P2-3 delta 測共用本體：stub every 回 builder，do() 先 append 假 job 到
    # schedule.jobs 再拋含機密 RuntimeError，兩次嘗試各一筆；預置既有 job 一筆（須保留）
    # 與 _PENDING_ROLLBACK_JOBS=[第一筆 appended, 另一保留筆]；假 cancel_job 以 identity
    # 真實摘 registry（cancel_fails 子案改拋 RuntimeError：兩筆 appended 皆登記 pending、
    # 第一筆已在 pending 保留原位不重複，見下方斷言）。main()==1、機密不入 log。
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_cancel_job = run_schedule.schedule.cancel_job
    real_jobs = list(run_schedule.schedule.jobs)
    existing_job = object()
    first_appended = object()
    retained_pending = object()
    appended_jobs = []
    every_calls = []
    cancel_calls = []
    job_calls = []
    secrets = ('DELTA_FIRST_SECRET_ONE', 'DELTA_SECOND_SECRET_TWO', 'DELTA_CANCEL_SECRET')

    class _StubBuilder:
        def __init__(self, interval):
            self.interval = interval
            self.minutes = self

        def do(self, _job_func):
            if not appended_jobs:
                job_obj = first_appended
                secret = secrets[0]
            else:
                job_obj = object()
                secret = secrets[1]
            appended_jobs.append(job_obj)
            run_schedule.schedule.jobs.append(job_obj)
            raise RuntimeError(secret)

    def stub_every(interval):
        every_calls.append(interval)
        return _StubBuilder(interval)

    def fake_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        if cancel_fails:
            raise RuntimeError(secrets[2])
        for _idx, _registered in enumerate(run_schedule.schedule.jobs):
            if _registered is job_obj:
                del run_schedule.schedule.jobs[_idx]
                break

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = [existing_job]
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule._PENDING_ROLLBACK_JOBS[:] = [first_appended, retained_pending]
        run_schedule.INTERVAL_MINUTES = 30
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = stub_every
        run_schedule.schedule.cancel_job = fake_cancel_job
        result = run_schedule.main()
        assert result == 1
        assert every_calls == [30, 60]
        assert len(job_calls) == 1
        assert len(appended_jobs) == 2
        assert appended_jobs[0] is first_appended
        assert appended_jobs[1] is not first_appended
        if cancel_fails:
            # 現行 helper 語意釘選：cancel 失敗吞掉後將該筆登記 pending（與 _cleanup
            # 「成功才 pop、失敗保留」invariant 一致）、job 留 registry 待後續清理重試。
            # discard 依 registry 迭代序 [第一筆, 第二筆]：第一筆已在 pending[0] 保留原位
            # 不重複，保留筆維持 [1]；第二筆不在 pending 才 append 至 [2]。
            assert any(_job is first_appended for _job in run_schedule.schedule.jobs)
            assert any(_job is appended_jobs[1] for _job in run_schedule.schedule.jobs)
            assert len(run_schedule.schedule.jobs) == 3
            assert run_schedule.schedule.jobs[0] is existing_job
            assert run_schedule.schedule.jobs[1] is first_appended
            assert run_schedule.schedule.jobs[2] is appended_jobs[1]
            assert len(run_schedule._PENDING_ROLLBACK_JOBS) == 3
            assert run_schedule._PENDING_ROLLBACK_JOBS[0] is first_appended
            assert run_schedule._PENDING_ROLLBACK_JOBS[1] is retained_pending
            assert run_schedule._PENDING_ROLLBACK_JOBS[2] is appended_jobs[1]
            # StageB：finally 二次 discard 對失敗保留的兩筆各再重試 cancel 一次（identity 查重不重複登記 pending）
            assert cancel_calls == [first_appended, appended_jobs[1], first_appended, appended_jobs[1]]
        else:
            assert len(run_schedule.schedule.jobs) == 1
            assert run_schedule.schedule.jobs[0] is existing_job  # registry 恰既有筆
            assert len(run_schedule._PENDING_ROLLBACK_JOBS) == 1
            assert run_schedule._PENDING_ROLLBACK_JOBS[0] is retained_pending  # pending 恰保留筆
            assert cancel_calls == [first_appended, appended_jobs[1]]  # 成功筆已離 registry，finally 不重複 cancel
        assert run_schedule._RUN_LOCK_FD is None
        assert getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None) is None
        log_text = '\n'.join(records)
        for _secret in secrets:
            assert _secret not in log_text
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        _stop_log_capture(handler, saved_level)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_token
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


@pytest.mark.parametrize('cancel_fails', [
    pytest.param(False, id='cancel-ok'),
    pytest.param(True, id='cancel-runtimeerror'),
])
def test_main_first_registration_double_failure_append_then_raise_delta(cancel_fails):
    # Round2 P2-3：雙失敗 append-then-raise delta 清理（cancel 成功／cancel 拋錯兩子案）
    _run_first_registration_double_failure_delta_case(cancel_fails)


def test_main_first_registration_fallback_success_discards_first_residue():
    # Round2 P3-1：首次 do() append 後拋、fallback 第二次成功建立假 job → 進入迴圈前
    # 應摘除首次 append-then-raise 殘留，registry 恰 [fallback job]；以 sleep 拋
    # KeyboardInterrupt 收尾證明進入迴圈（main 走 KI 路徑 sys.exit(0)）。
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_cancel_job = run_schedule.schedule.cancel_job
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    residue_job = object()
    fallback_job = object()
    appended_jobs = []
    every_calls = []
    cancel_calls = []
    sleep_calls = []
    run_pending_calls = []
    job_calls = []

    class _StubBuilder:
        def __init__(self, interval):
            self.interval = interval
            self.minutes = self

        def do(self, _job_func):
            if not appended_jobs:
                appended_jobs.append(residue_job)
                run_schedule.schedule.jobs.append(residue_job)
                raise RuntimeError('FALLBACK_SUCCESS_FIRST_SECRET')
            appended_jobs.append(fallback_job)
            run_schedule.schedule.jobs.append(fallback_job)
            return fallback_job

    def stub_every(interval):
        every_calls.append(interval)
        return _StubBuilder(interval)

    def fake_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        for _idx, _registered in enumerate(run_schedule.schedule.jobs):
            if _registered is job_obj:
                del run_schedule.schedule.jobs[_idx]
                break

    during_jobs = []
    during_cancel_calls = []

    def ki_sleep(seconds):
        sleep_calls.append(seconds)
        during_jobs[:] = list(run_schedule.schedule.jobs)  # 退出清理前捕捉 during registry
        during_cancel_calls[:] = list(cancel_calls)  # 退出清理前 cancel 序列（至退出前）
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule.INTERVAL_MINUTES = 30
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = stub_every
        run_schedule.schedule.cancel_job = fake_cancel_job
        run_schedule.schedule.run_pending = lambda *a, **k: run_pending_calls.append(True)
        run_schedule.time.sleep = ki_sleep
        try:
            run_schedule.main()
            raise AssertionError('main 應經迴圈 sleep 的 KeyboardInterrupt 以 SystemExit(0) 退出')
        except SystemExit as e:
            assert e.code == 0
        assert every_calls == [30, 60]
        assert len(job_calls) == 1
        assert sleep_calls == [1]  # 已進入主迴圈並睡 1 秒（KI 收尾）
        assert len(run_pending_calls) == 1
        assert len(during_jobs) == 1
        assert during_jobs[0] is fallback_job  # 退出清理前 registry 恰 fallback job、殘留已摘
        assert len(during_cancel_calls) == 1 and during_cancel_calls[0] is residue_job
        assert run_schedule.schedule.jobs == []  # StageB：退出 finally 已摘除 fallback job
        assert cancel_calls == [residue_job, fallback_job]  # 尾端追加退出摘除 committed fallback 的一筆
        assert run_schedule._RUN_LOCK_FD is None
        assert getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None) is None
        log_text = '\n'.join(records)
        assert 'FALLBACK_SUCCESS_FIRST_SECRET' not in log_text
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        _stop_log_capture(handler, saved_level)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_token
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_first_registration_fallback_success_cancel_failure_pending_until_cleanup():
    # Round2 Stage 4：fallback 成功路徑 discard 時 cancel 殘留失敗 → 依 _cleanup invariant
    # 「成功才 pop、失敗保留」將殘留登記 pending（比照 fallback_success 測 stub：首次 do()
    # append 到期殘留 job 後拋錯、fallback 建未到期 committed job）。進入迴圈後逐 tick：
    # tick1 cleanup 再失敗 → pending 非空走 targeted（殘留到期仍 run_calls==0、committed
    # 未到期不跑、run_pending 不呼叫）；tick2 cleanup 恢復成功 → 殘留被 cancel 摘除、
    # pending 空、registry 恰 [committed] 並回 run_pending 路徑。
    import sanitize_util
    import types
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_cancel_job = run_schedule.schedule.cancel_job
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_get_config = sanitize_util.get_config
    real_jobs = list(run_schedule.schedule.jobs)
    residue_job = _FakeCommittedJob(should_run_value=True)  # 到期殘留：若誤走 run_pending 會被跑
    committed_job = _FakeCommittedJob(should_run_value=False)  # fallback committed：未到期不跑
    appended_jobs = []
    every_calls = []
    cancel_calls = []
    cancel_failures_remaining = [2]  # discard 1 次 + tick1 cleanup 1 次失敗，tick2 cleanup 成功
    run_pending_calls = []
    get_config_calls = []
    job_calls = []
    sleep_calls = []
    sleep_snapshots = []
    first_secret = 'FALLBACK_CANCEL_FAIL_FIRST_SECRET'
    cancel_secret = 'FALLBACK_CANCEL_FAIL_CANCEL_SECRET'

    class _StubBuilder:
        def __init__(self, interval):
            self.interval = interval
            self.minutes = self

        def do(self, _job_func):
            if not appended_jobs:
                residue_job.next_run = datetime.now() - timedelta(seconds=1)
                appended_jobs.append(residue_job)
                run_schedule.schedule.jobs.append(residue_job)
                raise RuntimeError(first_secret)
            committed_job.next_run = datetime.now() + timedelta(hours=1)
            appended_jobs.append(committed_job)
            run_schedule.schedule.jobs.append(committed_job)
            return committed_job

    def stub_every(interval):
        every_calls.append(interval)
        return _StubBuilder(interval)

    def fake_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        if job_obj is residue_job and cancel_failures_remaining[0] > 0:
            cancel_failures_remaining[0] -= 1
            raise RuntimeError(cancel_secret)
        for _idx, _registered in enumerate(run_schedule.schedule.jobs):
            if _registered is job_obj:
                del run_schedule.schedule.jobs[_idx]
                break

    def fake_run_pending():
        # 行為比照真實 run_pending（到期者 run()）：tick1 若誤走此路殘留 run_calls 會增為 1
        run_pending_calls.append(True)
        for _job in list(run_schedule.schedule.jobs):
            if _job.should_run:
                _job.run()

    def stub_get_config():
        get_config_calls.append(True)
        return types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=60)

    def fake_sleep(seconds):
        sleep_calls.append(seconds)
        sleep_snapshots.append({
            'pending_jobs': list(run_schedule._PENDING_ROLLBACK_JOBS),
            'jobs': list(run_schedule.schedule.jobs),
            'residue_run_calls': residue_job.run_calls,
            'committed_run_calls': committed_job.run_calls,
            'run_pending_calls': len(run_pending_calls),
            'get_config_calls': len(get_config_calls),
            'cancel_calls': list(cancel_calls),
        })
        if len(sleep_calls) == 2:
            raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule.INTERVAL_MINUTES = 30
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = stub_every
        run_schedule.schedule.cancel_job = fake_cancel_job
        run_schedule.schedule.run_pending = fake_run_pending
        run_schedule.time.sleep = fake_sleep
        sanitize_util.get_config = stub_get_config
        try:
            run_schedule.main()
            raise AssertionError('main 應經第二輪 sleep 的 KeyboardInterrupt 以 SystemExit(0) 退出')
        except SystemExit as e:
            assert e.code == 0
        assert every_calls == [30, 60]
        assert len(job_calls) == 1  # 啟動時 job() 一次（與迴圈 dispatch 分開計數）
        assert sleep_calls == [1, 1]  # 兩 tick（含 KI 收尾 tick）皆睡 1 秒
        assert len(sleep_snapshots) == 2
        # cancel 至退出前恰 3 次全為殘留：discard 失敗、tick1 cleanup 失敗、tick2 cleanup 成功；
        # StageB 尾端追加退出摘除當輪 committed 的一筆（tick2 snapshot 已先釘住退出前序列）
        assert cancel_calls == [residue_job, residue_job, residue_job, committed_job]
        # get_config 恰 2 次：啟動 job() 逾時解析 1 次 + tick2 cleanup 成功後 1 次
        # （tick1 死在 cleanup、取得快照前）；tick2 快照 60 與 current_interval=60 同間隔不重註冊
        assert len(get_config_calls) == 2
        tick1_snapshot, tick2_snapshot = sleep_snapshots
        assert len(tick1_snapshot['pending_jobs']) == 1
        assert tick1_snapshot['pending_jobs'][0] is residue_job  # discard 登記 pending
        assert len(tick1_snapshot['jobs']) == 2
        assert tick1_snapshot['jobs'][0] is residue_job and tick1_snapshot['jobs'][1] is committed_job
        assert tick1_snapshot['residue_run_calls'] == 0  # targeted 路徑殘留不跑（已逾期亦同）
        assert tick1_snapshot['committed_run_calls'] == 0  # committed 未到期不跑
        assert tick1_snapshot['run_pending_calls'] == 0  # pending 非空、未走 run_pending
        assert tick1_snapshot['get_config_calls'] == 1  # 僅啟動那次，tick1 未取得快照
        assert len(tick1_snapshot['cancel_calls']) == 2
        assert tick2_snapshot['pending_jobs'] == []  # cleanup 成功後 pending 空
        assert len(tick2_snapshot['jobs']) == 1
        assert tick2_snapshot['jobs'][0] is committed_job  # registry 恰 [committed]、殘留已摘
        assert tick2_snapshot['residue_run_calls'] == 0 and tick2_snapshot['committed_run_calls'] == 0
        assert tick2_snapshot['run_pending_calls'] == 1  # 清理後回 run_pending 路徑
        assert tick2_snapshot['get_config_calls'] == 2
        assert len(tick2_snapshot['cancel_calls']) == 3
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert run_schedule.schedule.jobs == []  # StageB：退出 finally 已摘除 committed（tick2 snapshot 保留退出前 [committed]）
        assert residue_job.run_calls == 0 and committed_job.run_calls == 0
        assert run_schedule._RUN_LOCK_FD is None  # KI 穿透亦經 finally 釋鎖
        assert getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None) is None
        log_text = '\n'.join(records)
        assert first_secret not in log_text and cancel_secret not in log_text
        assert sum('重排檢查失敗' in r for r in records) == 1  # tick1 RuntimeError 警告一次（同類別抑制）
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        _stop_log_capture(handler, saved_level)
        sanitize_util.get_config = real_get_config
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_token
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_first_registration_keyboardinterrupt_propagates():
    # Final Polish T3②：首次註冊 every 拋 KeyboardInterrupt → 穿透 main（不在 S1 捕捉範圍），
    # every 僅 [30]（未嘗試 fallback 註冊）。
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    every_calls = []
    job_calls = []

    def flaky_every(interval):
        every_calls.append(interval)
        if len(every_calls) == 1:
            raise KeyboardInterrupt
        return real_every(interval)

    def ki_pending(*a, **k):
        raise KeyboardInterrupt

    def ki_sleep(s):
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule.INTERVAL_MINUTES = 30
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = flaky_every
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = ki_sleep
        try:
            run_schedule.main()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('首次註冊拋 KeyboardInterrupt 時應穿透 main')
        assert run_schedule._RUN_LOCK_FD is None  # KI 穿透亦經 finally 釋鎖
        assert every_calls == [30]
        assert len(job_calls) == 1
        assert run_schedule.schedule.jobs == []
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        _stop_log_capture(handler, saved_level)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_first_registration_fallback_logger_keyboardinterrupt_propagates():
    # Final Polish T4③：首次註冊 fallback 的 logger.error 拋 KeyboardInterrupt → 穿透 main
    # （內層只吞 (Exception, SystemExit)），第二次註冊不執行；attempted 訊息只含類別名不含機密。
    from unittest.mock import patch
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_jobs = list(run_schedule.schedule.jobs)
    every_calls = []
    job_calls = []
    logger_attempts = []

    def flaky_every(interval):
        every_calls.append(interval)
        if len(every_calls) == 1:
            raise RuntimeError('first-registration-boom-secret-value')
        return real_every(interval)

    def ki_error(message, *_a, **_k):
        logger_attempts.append(message)
        raise KeyboardInterrupt

    def ki_pending(*a, **k):
        raise KeyboardInterrupt

    def ki_sleep(s):
        raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule.INTERVAL_MINUTES = 30
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = flaky_every
        run_schedule.schedule.run_pending = ki_pending
        run_schedule.time.sleep = ki_sleep
        with patch.object(run_schedule.logger, 'error', ki_error):
            try:
                run_schedule.main()
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('fallback logger.error 拋 KeyboardInterrupt 時應穿透 main')
        assert every_calls == [30]  # logger 穿透後未執行 fallback 60 註冊
        assert len(job_calls) == 1
        assert run_schedule.schedule.jobs == []
        assert len(logger_attempts) == 1
        attempted = str(logger_attempts[0])
        assert 'RuntimeError' in attempted and '60' in attempted
        assert 'first-registration-boom-secret-value' not in attempted
        assert 'first-registration-boom-secret-value' not in '\n'.join(records)
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        _stop_log_capture(handler, saved_level)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_successful_restart_two_rounds_no_job_accumulation_preserves_host_job():
    # StageB N1：同行程連續兩次成功 main()（間隔 30→45）：每輪啟動 run_script 恰 1 次、當輪
    # dispatch 僅當輪註冊 job 恰 2 次（sleep 第 2 次 KI 退出），輪間 registry 恰 [host] 且
    # fd/token 皆 None、host 從未被跑。bespoke 驅動（不用 harness）：host 以真實 every 預置
    # （next_run=+1h），main 的 every/do 以序號包裝記錄實際 dispatch，真實 run_pending 前僅
    # 強制「當輪 active job」到期（host 不動）；get_config stub 回當輪同間隔快照。兩輪共用同一
    # try，teardown 僅最外層 finally 還原 patch／全域。
    import sanitize_util
    import types
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_get_config = sanitize_util.get_config
    real_jobs = list(run_schedule.schedule.jobs)
    host_run_calls = []
    run_script_kinds = []  # 'startup'（main 啟動 job()）／'dispatch'（迴圈內經 wrapper 跑 job）
    dispatch_serials = []
    every_calls = []
    registered_jobs = []
    sleep_counter = [0]
    current_interval_holder = [30]
    in_dispatch = [False]

    def host_job_func():
        host_run_calls.append(True)

    def recording_run_script(*_a, **_k):
        run_script_kinds.append('dispatch' if in_dispatch[0] else 'startup')

    def every_stub(interval):
        every_calls.append(interval)
        builder = real_every(interval)
        real_do = builder.do

        def do_stub(job_func, _real_do=real_do):
            serial = len(registered_jobs)

            def wrapped_job(_job_func=job_func, _serial=serial):
                dispatch_serials.append(_serial)
                in_dispatch[0] = True
                try:
                    return _job_func()
                finally:
                    in_dispatch[0] = False

            registered_job = _real_do(wrapped_job)
            registered_jobs.append(registered_job)
            return registered_job

        builder.do = do_stub
        return builder

    def run_pending_stub():
        for registered_job in list(run_schedule.schedule.jobs):
            if registered_job is not host_job:
                registered_job.next_run = datetime.now() - timedelta(seconds=1)
        return real_run_pending()

    def get_config_stub():
        return types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=current_interval_holder[0])

    def sleep_stub(_seconds):
        sleep_counter[0] += 1
        if sleep_counter[0] >= 2:
            raise KeyboardInterrupt

    host_job = real_every(60).minutes.do(host_job_func)
    try:
        run_schedule.schedule.jobs[:] = [host_job]
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.run_script = recording_run_script
        run_schedule.schedule.every = every_stub
        run_schedule.schedule.run_pending = run_pending_stub
        run_schedule.time.sleep = sleep_stub
        sanitize_util.get_config = get_config_stub
        for round_index, interval in enumerate((30, 45)):
            run_schedule.INTERVAL_MINUTES = interval
            current_interval_holder[0] = interval
            sleep_counter[0] = 0
            host_job.next_run = datetime.now() + timedelta(hours=1)
            run_script_before = len(run_script_kinds)
            dispatch_before = len(dispatch_serials)
            try:
                run_schedule.main()
                raise AssertionError('main 應經 sleep 計數 KeyboardInterrupt 以 SystemExit(0) 退出')
            except SystemExit as e:
                assert e.code == 0
            round_run_script_kinds = run_script_kinds[run_script_before:]
            assert round_run_script_kinds.count('startup') == 1  # 本輪啟動 job() 恰 1 次
            assert round_run_script_kinds.count('dispatch') == 2  # 本輪 dispatch 觸發 run_script 恰 2 次
            assert dispatch_serials[dispatch_before:] == [round_index, round_index]  # 僅當輪 serial 各 2 次
            assert every_calls == list((30, 45)[:round_index + 1])  # 每輪首次註冊各 1 次、無重註冊噪音
            assert len(registered_jobs) == round_index + 1
            assert run_schedule.schedule.jobs == [host_job]  # 輪間 registry 恰 [host]、無累積
            assert run_schedule._RUN_LOCK_FD is None
            assert getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None) is None
            assert host_run_calls == []  # host run_calls 恆 0
            assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert dispatch_serials == [0, 0, 1, 1]
        assert host_run_calls == []
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        sanitize_util.get_config = real_get_config
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_exit_cancel_failure_pending_residue_never_runs_on_next_invocation():
    # StageB N2：退出時 cancel 殘留失敗 → 登記 pending 且殘留留 registry、本次 committed 被清；
    # 次 invocation 同行程 cleanup 恢復成功 → 首 tick 先清殘留、殘留 run_calls 恆 0、僅新
    # committed 被 dispatch。沿用 fallback append-then-raise stub：首次 do() append 到期殘留
    # 後拋、fallback 建 committed1；invocation1 期間 residue cancel 恆失敗（fallback discard／
    # 兩 tick cleanup／退出 discard），invocation2 起改成功並建 committed2。
    import sanitize_util
    import types
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_every = run_schedule.schedule.every
    real_cancel_job = run_schedule.schedule.cancel_job
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_get_config = sanitize_util.get_config
    real_jobs = list(run_schedule.schedule.jobs)
    residue_job = _FakeCommittedJob(should_run_value=True)
    committed1_job = _FakeCommittedJob(should_run_value=False)
    committed2_job = _FakeCommittedJob(should_run_value=True)
    planned_jobs = [residue_job, committed1_job, committed2_job]
    appended_jobs = []
    every_calls = []
    cancel_calls = []
    sleep_calls = []
    sleep_snapshots = []
    job_calls = []
    residue_cancel_fails = [True]

    class _StubBuilder:
        def __init__(self, interval):
            self.interval = interval
            self.minutes = self

        def do(self, _job_func):
            job_obj = planned_jobs[len(appended_jobs)]
            appended_jobs.append(job_obj)
            run_schedule.schedule.jobs.append(job_obj)
            if job_obj is residue_job:
                raise RuntimeError('STAGEB_N2_FIRST_SECRET')
            return job_obj

    def stub_every(interval):
        every_calls.append(interval)
        return _StubBuilder(interval)

    def fake_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        if job_obj is residue_job and residue_cancel_fails[0]:
            raise RuntimeError('STAGEB_N2_CANCEL_SECRET')
        for _idx, _registered in enumerate(run_schedule.schedule.jobs):
            if _registered is job_obj:
                del run_schedule.schedule.jobs[_idx]
                break

    def fake_run_pending():
        for _job in list(run_schedule.schedule.jobs):
            if _job.should_run:
                _job.run()

    def stub_get_config():
        return types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=60)

    def fake_sleep(seconds):
        sleep_calls.append(seconds)
        sleep_snapshots.append({
            'pending_jobs': list(run_schedule._PENDING_ROLLBACK_JOBS),
            'jobs': list(run_schedule.schedule.jobs),
            'residue_run_calls': residue_job.run_calls,
            'committed1_run_calls': committed1_job.run_calls,
            'committed2_run_calls': committed2_job.run_calls,
            'cancel_calls': list(cancel_calls),
        })
        if len(sleep_calls) in (2, 4):
            raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.INTERVAL_MINUTES = 30
        run_schedule.run_script = lambda *a, **k: job_calls.append(True)
        run_schedule.schedule.every = stub_every
        run_schedule.schedule.cancel_job = fake_cancel_job
        run_schedule.schedule.run_pending = fake_run_pending
        run_schedule.time.sleep = fake_sleep
        sanitize_util.get_config = stub_get_config
        # invocation1：fallback committed1 + 退出 cancel residue 仍失敗（pending 保留）
        try:
            run_schedule.main()
            raise AssertionError('invocation1 應經第二輪 sleep KeyboardInterrupt 退出')
        except SystemExit as e:
            assert e.code == 0
        assert every_calls == [30, 60]
        assert run_schedule.schedule.jobs == [residue_job]  # registry 含 residue、本次 committed1 已清
        assert run_schedule._PENDING_ROLLBACK_JOBS == [residue_job]
        assert all(_job is not committed1_job for _job in run_schedule.schedule.jobs)
        assert cancel_calls == [residue_job, residue_job, residue_job, residue_job, committed1_job]
        tick1_snapshot, tick2_snapshot = sleep_snapshots
        assert tick1_snapshot['pending_jobs'] == [residue_job] and tick1_snapshot['jobs'] == [residue_job, committed1_job]
        assert tick2_snapshot['pending_jobs'] == [residue_job] and tick2_snapshot['jobs'] == [residue_job, committed1_job]
        assert residue_job.run_calls == 0 and committed1_job.run_calls == 0
        assert run_schedule._RUN_LOCK_FD is None
        # invocation2：cleanup 恢復成功（首 tick 先清 residue），僅新 committed2 被跑
        residue_cancel_fails[0] = False
        run_schedule.INTERVAL_MINUTES = 60
        try:
            run_schedule.main()
            raise AssertionError('invocation2 應經第四輪 sleep KeyboardInterrupt 退出')
        except SystemExit as e:
            assert e.code == 0
        assert every_calls == [30, 60, 60]
        assert len(job_calls) == 2  # 兩 invocation 啟動 job() 各 1 次
        _, _, recovery_snapshot, tick2_inv2_snapshot = sleep_snapshots
        assert recovery_snapshot['pending_jobs'] == []  # 首 tick cleanup 已先清 pending
        assert recovery_snapshot['jobs'] == [committed2_job]  # registry 僅新 committed、residue 已摘
        assert recovery_snapshot['residue_run_calls'] == 0
        assert recovery_snapshot['committed2_run_calls'] == 1  # 僅新 committed 跑
        assert recovery_snapshot['cancel_calls'][-1] is residue_job  # 本 tick 先成功 cancel residue
        assert tick2_inv2_snapshot['committed2_run_calls'] == 2
        assert residue_job.run_calls == 0  # 殘留永不執行
        assert committed1_job.run_calls == 0
        assert run_schedule.schedule.jobs == []  # invocation2 退出已摘除 committed2
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
        assert cancel_calls[-1] is committed2_job  # 尾端為退出摘除 committed2
        assert run_schedule._RUN_LOCK_FD is None
        log_text = '\n'.join(records)
        assert 'STAGEB_N2_FIRST_SECRET' not in log_text and 'STAGEB_N2_CANCEL_SECRET' not in log_text
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        _stop_log_capture(handler, saved_level)
        sanitize_util.get_config = real_get_config
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.every = real_every
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_discard_jobs_added_since_keyboardinterrupt_delayed_until_all_processed():
    # StageB N3：_discard 直接單元測——cancel 首筆拋 KeyboardInterrupt 實例時不即時穿透：
    # 全數筆仍處理（次筆成功摘除）、首筆以 identity 登記 pending 留 registry、同一 KI 實例
    # 於全數處理完畢後才穿透；再呼叫全成功時不清出錯筆外，不重複登記且清 pending。
    saved_state = _save_reschedule_state()
    real_cancel_job = run_schedule.schedule.cancel_job
    real_jobs = list(run_schedule.schedule.jobs)
    job_a = object()
    job_b = object()
    ki_instance = KeyboardInterrupt()
    cancel_calls = []
    cancel_a_fails = [True]

    def fake_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        if job_obj is job_a and cancel_a_fails[0]:
            raise ki_instance
        for _idx, _registered in enumerate(run_schedule.schedule.jobs):
            if _registered is job_obj:
                del run_schedule.schedule.jobs[_idx]
                break

    try:
        run_schedule.schedule.jobs[:] = [job_a, job_b]
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule.schedule.cancel_job = fake_cancel_job
        caught = None
        try:
            run_schedule._discard_jobs_added_since([])
        except KeyboardInterrupt as e:
            caught = e
        assert caught is ki_instance  # 延遲穿透且同實例
        assert cancel_calls == [job_a, job_b]  # KI 後仍處理其餘筆（非即時穿透）
        assert run_schedule.schedule.jobs == [job_a]  # a 留 registry、b 已摘除
        assert run_schedule._PENDING_ROLLBACK_JOBS == [job_a]  # a 已登記 pending（僅一筆）
        cancel_a_fails[0] = False
        run_schedule._discard_jobs_added_since([])  # 再呼叫全成功：不重複登記、清 pending
        assert cancel_calls == [job_a, job_b, job_a]
        assert run_schedule.schedule.jobs == []
        assert run_schedule._PENDING_ROLLBACK_JOBS == []
    finally:
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


def test_discard_jobs_added_since_keyboardinterrupt_dedupes_existing_pending():
    # StageB Round3（P3 2a）：pending 已含 job_a 時 cancel(job_a) 拋 KI 實例——
    # identity 查重不重複登記（pending 仍恰 [job_a] 一筆）、其餘筆照常摘除、該 KI 實例穿透
    saved_state = _save_reschedule_state()
    real_cancel_job = run_schedule.schedule.cancel_job
    real_jobs = list(run_schedule.schedule.jobs)
    job_a = object()
    job_b = object()
    ki_instance = KeyboardInterrupt()
    cancel_calls = []

    def fake_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        if job_obj is job_a:
            raise ki_instance
        for _idx, _registered in enumerate(run_schedule.schedule.jobs):
            if _registered is job_obj:
                del run_schedule.schedule.jobs[_idx]
                break

    try:
        run_schedule.schedule.jobs[:] = [job_a, job_b]
        run_schedule._PENDING_ROLLBACK_JOBS[:] = [job_a]  # 預置：a 已登記 pending
        run_schedule.schedule.cancel_job = fake_cancel_job
        caught = None
        try:
            run_schedule._discard_jobs_added_since([])
        except KeyboardInterrupt as e:
            caught = e
        assert caught is ki_instance  # 首（唯一）KI 實例穿透
        assert cancel_calls == [job_a, job_b]  # a 拋 KI 後其餘筆照常處理
        assert run_schedule.schedule.jobs == [job_a]  # a 留 registry、b 已摘除
        assert len(run_schedule._PENDING_ROLLBACK_JOBS) == 1  # 不重複登記
        assert run_schedule._PENDING_ROLLBACK_JOBS[0] is job_a
    finally:
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


def test_discard_jobs_added_since_multiple_keyboardinterrupts_only_first_penetrates():
    # StageB Round3（P3 2b）：cancel a 拋 KI1、cancel b 拋 KI2（不同實例）、c 成功——
    # 只穿透首實例 KI1，a/b 皆登記 pending 留 registry、c 摘除，全數筆皆處理
    saved_state = _save_reschedule_state()
    real_cancel_job = run_schedule.schedule.cancel_job
    real_jobs = list(run_schedule.schedule.jobs)
    job_a = object()
    job_b = object()
    job_c = object()
    ki_first = KeyboardInterrupt()
    ki_second = KeyboardInterrupt()
    cancel_calls = []

    def fake_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        if job_obj is job_a:
            raise ki_first
        if job_obj is job_b:
            raise ki_second
        for _idx, _registered in enumerate(run_schedule.schedule.jobs):
            if _registered is job_obj:
                del run_schedule.schedule.jobs[_idx]
                break

    try:
        run_schedule.schedule.jobs[:] = [job_a, job_b, job_c]
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule.schedule.cancel_job = fake_cancel_job
        caught = None
        try:
            run_schedule._discard_jobs_added_since([])
        except KeyboardInterrupt as e:
            caught = e
        assert caught is ki_first  # 多筆 KI 只穿透首實例
        assert caught is not ki_second
        assert cancel_calls == [job_a, job_b, job_c]  # KI 後仍處理其餘筆（含第二筆 KI 與成功筆）
        assert run_schedule.schedule.jobs == [job_a, job_b]  # a/b 留 registry、c 已摘除
        assert run_schedule._PENDING_ROLLBACK_JOBS == [job_a, job_b]  # a/b 登記 pending
    finally:
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


def test_discard_jobs_added_since_systemexit_swallowed_registers_pending():
    # StageB Round3（P3 2c）：cancel 拋 SystemExit(9) 時被吞、登記 pending、不穿透，
    # 後續筆仍處理（直接呼叫無捕捉：若穿透本測即失敗）
    saved_state = _save_reschedule_state()
    real_cancel_job = run_schedule.schedule.cancel_job
    real_jobs = list(run_schedule.schedule.jobs)
    job_a = object()
    job_b = object()
    cancel_calls = []

    def fake_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        if job_obj is job_a:
            raise SystemExit(9)
        for _idx, _registered in enumerate(run_schedule.schedule.jobs):
            if _registered is job_obj:
                del run_schedule.schedule.jobs[_idx]
                break

    try:
        run_schedule.schedule.jobs[:] = [job_a, job_b]
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule.schedule.cancel_job = fake_cancel_job
        run_schedule._discard_jobs_added_since([])  # SystemExit(9) 被吞，不穿透
        assert cancel_calls == [job_a, job_b]  # 後續筆仍處理
        assert run_schedule.schedule.jobs == [job_a]  # a 留 registry、b 已摘除
        assert run_schedule._PENDING_ROLLBACK_JOBS == [job_a]  # a 已登記 pending
    finally:
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)


def test_main_finally_discard_keyboardinterrupt_penetrates_replacing_systemexit():
    # StageB Round3（P3 finally 第二下 KI）：成功註冊後 sleep(1) 拋 KI 走 sys.exit(0)，
    # finally discard 的 cancel_job stub 再拋 KeyboardInterrupt 實例——該實例穿透 main
    # 取代 SystemExit(0)；最內 finally 已先重置警告旗標並釋鎖（fd/token 皆 None），
    # 該 job 登記 pending 且留在 registry。cancel stub 以 harness 計數區分：
    # 同間隔不重排、註冊過程無 cancel 呼叫，僅退出 discard 呼叫一次。
    harness = _MainLoopHarness()
    harness.sleep1_ki_on_call = 1  # 首次 sleep(1) 拋 KI → main 轉 sys.exit(0)
    finally_ki = KeyboardInterrupt()

    def make_finally_ki():
        # 回傳 KI 實例前先弄髒警告旗標：旗標在 discard 拋 KI 當下仍為髒值，
        # 穿透後由最內 finally 重置邊界（非 tick 成功路徑所重置）
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = 'invalid'
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = True
        run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS = 'RuntimeError'
        return finally_ki

    harness.cancel_failures_remaining = 1  # 僅第一次 cancel（退出 discard）失敗
    harness.cancel_failure_factory = make_finally_ki
    caught = None
    caught_systemexit = None
    captured = {}
    records, handler, saved_level = _start_log_capture()
    try:
        with harness:
            try:
                run_schedule.main()
            except KeyboardInterrupt as e:
                caught = e
            except SystemExit as e:
                caught_systemexit = e
            # harness __exit__ 將還原全域，故先就地捕獲退出邊界狀態
            captured['fd'] = run_schedule._RUN_LOCK_FD
            captured['token'] = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
            captured['snapshot_failed'] = run_schedule._RESCHEDULE_SNAPSHOT_FAILED
            captured['warning_reason'] = run_schedule._RESCHEDULE_LAST_WARNING_REASON
            captured['main_error_class'] = run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS
            captured['pending_jobs'] = list(run_schedule._PENDING_ROLLBACK_JOBS)
            captured['jobs'] = list(run_schedule.schedule.jobs)
            captured['cancel_calls'] = list(harness.cancel_calls)
            captured['registered_jobs'] = list(harness.registered_jobs)
    finally:
        _stop_log_capture(handler, saved_level)
    assert caught is finally_ki  # 第二下 KI 實例穿透 main，取代 sleep KI 的 SystemExit(0)
    assert caught_systemexit is None
    assert len(captured['registered_jobs']) == 1  # 成功註冊 1 筆
    registered_job = captured['registered_jobs'][0]
    assert captured['cancel_calls'] == [registered_job]  # 註冊過程無 cancel；僅退出 discard 一次
    assert captured['pending_jobs'] == [registered_job]  # 該 job 登記 pending
    assert captured['pending_jobs'][0] is registered_job
    assert captured['jobs'] == [registered_job]  # cancel 失敗，該 job 留在 registry
    assert captured['fd'] is None
    assert captured['token'] is None
    assert captured['snapshot_failed'] is False  # 警告旗標邊界已重置
    assert captured['warning_reason'] is None
    assert captured['main_error_class'] is None
    assert harness.sleeps == [1]
    assert harness.startup_job_calls == 1
    assert sum('排程已停止（使用者中斷）' in r for r in records) == 1  # sleep KI 先走 sys.exit(0) 路徑


def test_main_startup_keyboardinterrupt_before_snapshot_preserves_existing_jobs():
    # StageB N4：啟動 job() stub 拋 KeyboardInterrupt（main 轉 sys.exit(0)）時尚未取
    # known_jobs 快照 → finally 不摘任何 job：預置 host job 仍在表、cancel 零呼叫、fd 已釋放。
    saved_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_job = run_schedule.job
    real_cancel_job = run_schedule.schedule.cancel_job
    real_jobs = list(run_schedule.schedule.jobs)
    host_job = object()
    cancel_calls = []

    def ki_job():
        raise KeyboardInterrupt

    def counting_cancel_job(job_obj):
        cancel_calls.append(job_obj)
        return real_cancel_job(job_obj)

    try:
        run_schedule.schedule.jobs[:] = [host_job]
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.job = ki_job
        run_schedule.schedule.cancel_job = counting_cancel_job
        try:
            run_schedule.main()
            raise AssertionError('啟動 job 拋 KI 時 main 應轉 SystemExit(0)')
        except SystemExit as e:
            assert e.code == 0
        assert run_schedule.schedule.jobs == [host_job]
        assert cancel_calls == []
        assert run_schedule._RUN_LOCK_FD is None
        assert getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None) is None
    finally:
        run_schedule.job = real_job
        run_schedule.schedule.cancel_job = real_cancel_job
        run_schedule.schedule.jobs[:] = real_jobs
        _restore_reschedule_state(saved_state)
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token


def test_main_exit_resets_reschedule_warning_state_and_next_invocation_rewarns():
    # StageB N5：壞快照（get_config 回 None）tick 警告後 KI 退出 → 退出邊界旗標已重置
    # (_RESCHEDULE_*=(False,None)、_MAIN_*=None)；次 invocation 同壞快照（兩 tick 內抑制
    # 不重複）警告再現恰 1 次（log 計數）。兩 invocation 共用同一 try、期間不重置旗標，
    # 直到最外層 finally 才還原狀態。
    import sanitize_util
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_interval = run_schedule.INTERVAL_MINUTES
    real_run_script = run_schedule.run_script
    real_run_pending = run_schedule.schedule.run_pending
    real_sleep = run_schedule.time.sleep
    real_get_config = sanitize_util.get_config
    real_jobs = list(run_schedule.schedule.jobs)
    sleep_counter = [0]
    snapshot_warning_text = '無法取得 config.py 快照，維持目前排程間隔'

    def bad_get_config():
        return None

    def forcing_run_pending():
        for registered_job in list(run_schedule.schedule.jobs):
            registered_job.next_run = datetime.now() - timedelta(seconds=1)
        return real_run_pending()

    def sleep_stub(_seconds):
        sleep_counter[0] += 1
        if sleep_counter[0] >= 2:
            raise KeyboardInterrupt

    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RESCHEDULE_LAST_WARNING_REASON = None
        run_schedule._RESCHEDULE_SNAPSHOT_FAILED = False
        run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS = None
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.run_script = lambda *a, **k: None
        run_schedule.schedule.run_pending = forcing_run_pending
        run_schedule.time.sleep = sleep_stub
        sanitize_util.get_config = bad_get_config
        for round_index in range(2):
            sleep_counter[0] = 0
            try:
                run_schedule.main()
                raise AssertionError('壞快照 main 應經 sleep KI 以 SystemExit(0) 退出')
            except SystemExit as e:
                assert e.code == 0
            assert run_schedule._RESCHEDULE_SNAPSHOT_FAILED is False
            assert run_schedule._RESCHEDULE_LAST_WARNING_REASON is None
            assert run_schedule._MAIN_RESCHEDULE_LAST_ERROR_CLASS is None
            # 每 invocation 兩壞快照 tick 僅警告 1 次；退出邊界重置後次 invocation 再現 1 次（累計遞增）
            assert sum(snapshot_warning_text in r for r in records) == round_index + 1
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        _stop_log_capture(handler, saved_level)
        sanitize_util.get_config = real_get_config
        run_schedule.INTERVAL_MINUTES = real_interval
        run_schedule.run_script = real_run_script
        run_schedule.schedule.run_pending = real_run_pending
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        if isinstance(acquired_fd, int) and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass


def test_main_exit_reset_keyboardinterrupt_still_releases_lock_and_discards_jobs():
    # Round3 P2：main 退出 finally 內層重置若拋特定 KI 實例，釋鎖仍須執行（release 置最內 finally）。
    # 壞快照 tick（get_config 回 None）令 _maybe_reschedule 不呼叫重置函式、維持已註冊 job；
    # sleep KI 收尾後進入退出 finally：先 discard 本次 job，再由 patched 重置拋特定 KI——斷言
    # caught is 該實例、全域 fd/token 皆 None、probe flock 可重新取得、registry 已空。
    # 正常路徑重置已由 StageB N5 覆蓋，本測僅釘選重置中斷時的釋鎖。
    import sanitize_util
    import state_util
    if state_util.fcntl is None:
        if not os.environ.get('PYTEST_CURRENT_TEST'):
            return
        try:
            import pytest
        except Exception:
            return
        pytest.skip('無 fcntl 時無法驗證 flock 重新取得')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    saved_reschedule_state = _save_reschedule_state()
    prior_lock_fd = run_schedule._RUN_LOCK_FD
    prior_lock_token = getattr(run_schedule, '_RUN_LOCK_OWNER_TOKEN', None)
    real_run_script = run_schedule.run_script
    real_sleep = run_schedule.time.sleep
    real_get_config = sanitize_util.get_config
    real_reset_warning = run_schedule._reset_reschedule_warning_state
    real_jobs = list(run_schedule.schedule.jobs)
    specific_ki = KeyboardInterrupt()
    during_jobs = []
    probe_fd = None

    def bad_get_config():
        return None

    def sleep_ki_stub(_seconds):
        during_jobs[:] = list(run_schedule.schedule.jobs)  # sleep KI 前註冊狀態
        raise KeyboardInterrupt

    def raising_reset():
        raise specific_ki

    try:
        run_schedule.schedule.jobs[:] = []
        run_schedule._PENDING_ROLLBACK_JOBS[:] = []
        run_schedule._RUN_LOCK_FD = None
        run_schedule._RUN_LOCK_OWNER_TOKEN = None
        run_schedule.run_script = lambda *a, **k: None
        run_schedule.time.sleep = sleep_ki_stub
        sanitize_util.get_config = bad_get_config
        run_schedule._reset_reschedule_warning_state = raising_reset
        caught = None
        try:
            run_schedule.main()
        except KeyboardInterrupt as e:
            caught = e
        assert caught is specific_ki
        assert len(during_jobs) == 1  # 成功註冊後才經 sleep KI 退出
        assert run_schedule._RUN_LOCK_FD is None
        assert run_schedule._RUN_LOCK_OWNER_TOKEN is None
        assert run_schedule.schedule.jobs == []  # 本次新增 job 已 discard
        probe_fd = state_util.try_acquire_lock(run_schedule.STATE_PATH)
        assert type(probe_fd) is int  # flock 已釋放，可重新取得
        os.close(probe_fd)
        probe_fd = None
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _restore_reschedule_state(saved_reschedule_state)
        run_schedule._reset_reschedule_warning_state = real_reset_warning
        sanitize_util.get_config = real_get_config
        run_schedule.run_script = real_run_script
        run_schedule.time.sleep = real_sleep
        run_schedule.schedule.jobs[:] = real_jobs
        acquired_fd = run_schedule._RUN_LOCK_FD
        run_schedule._RUN_LOCK_FD = prior_lock_fd
        run_schedule._RUN_LOCK_OWNER_TOKEN = prior_lock_token
        if type(acquired_fd) is int and acquired_fd != prior_lock_fd:
            try:
                os.close(acquired_fd)
            except OSError:
                pass
        if type(probe_fd) is int:
            try:
                os.close(probe_fd)
            except OSError:
                pass


def _set_timeout_test_config(end_date):
    fake_config.START_DATE = '2027-01-01'
    fake_config.END_DATE = end_date
    fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
    fake_config.REQUEST_DELAY_SECONDS = 0
    fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
    fake_config.LINE_USER_ID = ''
    fake_config.TELEGRAM_BOT_TOKEN = ''
    fake_config.TELEGRAM_CHAT_ID = ''
    fake_config.GMAIL_USER = ''
    fake_config.GMAIL_PASSWORD = ''
    fake_config.TO_EMAIL = ''


def test_compute_timeout_accepts_config_snapshot_purely():
    # N2：_compute_job_timeout_seconds 接受快照參數（純推導，不必經 import config）；
    # 純函式傳入 None 仍退回 600（相容既有直接呼叫）；生效逾時路徑 _resolve 遇快照失敗改沿用 last-good
    import types
    snapshot = types.SimpleNamespace(
        START_DATE='2027-01-01', END_DATE='2027-01-10', RESOURCE_TYPES=['Ct', 'EzTravel'],
        REQUEST_DELAY_SECONDS=0, LINE_CHANNEL_ACCESS_TOKEN='', LINE_USER_ID='',
        TELEGRAM_BOT_TOKEN='', TELEGRAM_CHAT_ID='', GMAIL_USER='', GMAIL_PASSWORD='', TO_EMAIL='')
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        assert run_schedule._compute_job_timeout_seconds(snapshot) == 1506  # int(10*2*60.3)+300
        assert run_schedule._compute_job_timeout_seconds(None) == 600
    finally:
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_job_timeout_recomputed_from_snapshot_each_run():
    # N2：每次 job 執行前以 get_config 快照重算並傳入 run_script；第二次以變更後新值執行
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    real_run_script = run_schedule.run_script
    calls = []
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        _set_timeout_test_config('2027-01-02')  # 2 天：max(600, 240+300) = 600
        run_schedule.run_script = lambda *a, **k: calls.append((a, k))
        run_schedule.job()
        _set_timeout_test_config('2027-01-10')  # 10 天：int(10*2*60.3)+300 = 1506
        run_schedule.job()
        assert len(calls) == 2
        assert calls[0][0] == (run_schedule.SCRAPER_PATH, '機票爬蟲任務')
        assert calls[0][1].get('timeout_seconds') == 600
        assert calls[1][1].get('timeout_seconds') == 1506
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        run_schedule.run_script = real_run_script
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_running_job_timeout_not_retroactively_changed():
    # N2：第一輪 job 執行中 config 變更不得追溯改變其逾時（捕獲 subprocess timeout 不變）；
    # 第二輪才使用變更後的新值
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    real_run = run_schedule.subprocess.run
    captured_timeouts = []

    class StubOk:
        returncode = 0
        stdout = 'ok'
        stderr = ''

    def mutating_stub(*a, **k):
        captured_timeouts.append(k.get('timeout'))
        _set_timeout_test_config('2027-01-10')  # 執行中途變更（10 天 → 1506）
        return StubOk()

    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        _set_timeout_test_config('2027-01-02')  # 2 天 → 600
        run_schedule.subprocess.run = mutating_stub
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert captured_timeouts == [600]  # 第一輪捕獲值不受執行中變更影響
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert captured_timeouts == [600, 1506]  # 第二輪使用新快照值
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        run_schedule.subprocess.run = real_run
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_job_timeout_snapshot_failure_reuses_last_good_and_warns():
    # N2：先以長範圍 config（10 天 → 1506，非 600）成功執行一次建立 last-good；
    # 其後快照失敗（None／例外／SystemExit）→ 沿用該非 600 的 last-good 並警告，job 仍執行
    import sanitize_util
    from unittest.mock import patch
    saved = _save_attrs(fake_config, (
        'START_DATE', 'END_DATE', 'RESOURCE_TYPES', 'REQUEST_DELAY_SECONDS',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'))
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    real_run_script = run_schedule.run_script
    calls = []
    records, handler, saved_level = _start_log_capture()
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        _set_timeout_test_config('2027-01-10')  # 10 天：int(10*2*60.3)+300 = 1506（非 600，具鑑別力）
        run_schedule.run_script = lambda *a, **k: calls.append((a, k))
        run_schedule.job()  # 一次成功 job 執行：快照重算並更新 last-good 為 1506
        assert calls[-1][1].get('timeout_seconds') == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        with patch.object(sanitize_util, 'get_config', return_value=None):
            run_schedule.job()
        assert calls[-1][1].get('timeout_seconds') == 1506  # 沿用 last-good，非硬退回 600
        with patch.object(sanitize_util, 'get_config', side_effect=RuntimeError('snapshot boom')):
            run_schedule.job()
        assert calls[-1][1].get('timeout_seconds') == 1506
        with patch.object(sanitize_util, 'get_config', side_effect=SystemExit(1)):
            run_schedule.job()
        assert calls[-1][1].get('timeout_seconds') == 1506
        assert len(calls) == 4  # 每次快照失敗 job 仍執行
    finally:
        _stop_log_capture(handler, saved_level)
        run_schedule.run_script = real_run_script
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good  # 還原保存的 last-good 初值，避免跨測污染
        _restore_attrs(fake_config, saved)
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
    log_text = '\n'.join(records)
    assert '快照' in log_text and '沿用' in log_text and '1506' in log_text


def _timeout_snapshot(start_date, end_date):
    import types
    return types.SimpleNamespace(
        START_DATE=start_date, END_DATE=end_date, RESOURCE_TYPES=['Ct', 'EzTravel'],
        REQUEST_DELAY_SECONDS=0, LINE_CHANNEL_ACCESS_TOKEN='', LINE_USER_ID='',
        TELEGRAM_BOT_TOKEN='', TELEGRAM_CHAT_ID='', GMAIL_USER='', GMAIL_PASSWORD='', TO_EMAIL='')


def test_job_timeout_bad_date_snapshot_does_not_pollute_last_good():
    # F2：成功推導旗標——日期解析失敗的 fallback（600）不可更新 last-good；
    # 合法推導（含合法算出 600）才可更新。先以 10 天快照建立 last-good=1506，
    # 再以 START_DATE='bad-date' 的可載入快照呼叫仍回 1506，其後快照失敗（None）仍 1506
    import sanitize_util
    from unittest.mock import patch
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    records, handler, saved_level = _start_log_capture()
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        good_snapshot = _timeout_snapshot('2027-01-01', '2027-01-10')  # 10 天 → 1506
        legit_600_snapshot = _timeout_snapshot('2027-01-01', '2027-01-02')  # 2 天 → 合法算出 600
        bad_date_snapshot = _timeout_snapshot('bad-date', '2027-01-10')
        # internal helper：成功推導 ok=True（含合法 600）、fallback ok=False；對外 wrapper 相容不變
        assert run_schedule._compute_job_timeout_seconds_with_status(good_snapshot) == (1506, True)
        assert run_schedule._compute_job_timeout_seconds_with_status(legit_600_snapshot) == (600, True)
        assert run_schedule._compute_job_timeout_seconds_with_status(bad_date_snapshot) == (600, False)
        assert run_schedule._compute_job_timeout_seconds_with_status(None) == (600, False)
        assert run_schedule._compute_job_timeout_seconds(bad_date_snapshot) == 600
        assert run_schedule._compute_job_timeout_seconds(None) == 600
        with patch.object(sanitize_util, 'get_config', return_value=good_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        with patch.object(sanitize_util, 'get_config', return_value=bad_date_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506  # 沿用 last-good，不被 fallback 600 污染
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        with patch.object(sanitize_util, 'get_config', return_value=None):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        # 合法算出 600 為成功推導，可更新 last-good 至 600
        with patch.object(sanitize_util, 'get_config', return_value=legit_600_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 600
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 600
    finally:
        _stop_log_capture(handler, saved_level)
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
    log_text = '\n'.join(records)  # outside finally 的 records 已停止擷取但內容保留
    assert '快照' in log_text and '沿用' in log_text


def test_job_timeout_hostile_snapshot_does_not_pollute_last_good():
    # F2：屬性存取拋例外的 hostile 快照同樣視為推導失敗（ok=False），不污染 last-good
    import sanitize_util
    from unittest.mock import patch

    class _HostileTimeoutConfig:
        @property
        def START_DATE(self):
            raise RuntimeError('hostile START_DATE')

    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    records, handler, saved_level = _start_log_capture()
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        good_snapshot = _timeout_snapshot('2027-01-01', '2027-01-10')
        hostile_snapshot = _HostileTimeoutConfig()
        assert run_schedule._compute_job_timeout_seconds_with_status(hostile_snapshot) == (600, False)
        assert run_schedule._compute_job_timeout_seconds(hostile_snapshot) == 600
        with patch.object(sanitize_util, 'get_config', return_value=good_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        with patch.object(sanitize_util, 'get_config', return_value=hostile_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        with patch.object(sanitize_util, 'get_config', return_value=None):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
    finally:
        _stop_log_capture(handler, saved_level)
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
    log_text = '\n'.join(records)
    assert '快照' in log_text and '沿用' in log_text


def test_job_timeout_reverse_range_snapshot_does_not_pollute_last_good():
    # Stage 3 A：反向日期範圍（end < start）視為推導失敗 (600, False) 不污染 last-good；
    # 同日合法 (600, True) 可更新 last-good 至 600（沿用 bad-date 測 snapshot/save-restore 模式）
    import sanitize_util
    from unittest.mock import patch
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS  # 保存 last-good 初值，finally 精確還原
    records, handler, saved_level = _start_log_capture()
    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        good_snapshot = _timeout_snapshot('2027-01-01', '2027-01-10')  # 10 天 → 1506
        reverse_snapshot = _timeout_snapshot('2027-01-10', '2027-01-01')  # end < start 反向
        same_day_snapshot = _timeout_snapshot('2027-01-01', '2027-01-01')  # 同日 → 1 天 → 600 地板合法
        assert run_schedule._compute_job_timeout_seconds_with_status(good_snapshot) == (1506, True)
        assert run_schedule._compute_job_timeout_seconds_with_status(reverse_snapshot) == (600, False)
        assert run_schedule._compute_job_timeout_seconds(reverse_snapshot) == 600  # 對外包裝仍回 600
        assert run_schedule._compute_job_timeout_seconds_with_status(same_day_snapshot) == (600, True)
        # override（長區間允許）不改變反向語意：守衛先於 override/cap，反向仍失敗
        os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = '1'
        assert run_schedule._compute_job_timeout_seconds_with_status(reverse_snapshot) == (600, False)
        assert run_schedule._compute_job_timeout_seconds_with_status(same_day_snapshot) == (600, True)
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        with patch.object(sanitize_util, 'get_config', return_value=good_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        records_before_reverse = len(records)
        with patch.object(sanitize_util, 'get_config', return_value=reverse_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506  # 沿用 last-good，不被 fallback 600 污染
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        reverse_log_text = '\n'.join(records[records_before_reverse:])
        assert '無法依 config.py 快照推導' in reverse_log_text
        assert '無法取得 config.py 快照' not in reverse_log_text
        records_before_none = len(records)
        with patch.object(sanitize_util, 'get_config', return_value=None):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        none_log_text = '\n'.join(records[records_before_none:])
        assert '無法取得 config.py 快照' in none_log_text
        assert '無法依 config.py 快照推導' not in none_log_text
        # 同日合法推導可更新 last-good 至 600
        with patch.object(sanitize_util, 'get_config', return_value=same_day_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 600
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 600
    finally:
        _stop_log_capture(handler, saved_level)
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
    log_text = '\n'.join(records)
    assert '無法依 config.py 快照推導' in log_text  # 反向走推導失敗第二分支
    assert '無法取得 config.py 快照' in log_text  # get_config 回 None 走快照失敗第一分支


def _run_resolve_logger_failure_case(logger_failure):
    # Stage 3 B 單案例本體（RuntimeError／SystemExit 參數化共用）：先建立 last-good=1506，
    # 再以 logger.warning 拋錯驗 _resolve 兩分支仍回 last-good，並以 job()+stub subprocess.run
    # 驗 job 實際執行 1 次、timeout==last-good 且未走系統錯誤通知；KeyboardInterrupt 仍向上拋
    import sanitize_util
    from unittest.mock import patch
    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    attempts = []
    captured_timeouts = []
    system_errors = []
    records, handler, saved_level = _start_log_capture()

    class StubOk:
        returncode = 0
        stdout = 'ok'
        stderr = ''

    def stub_run(*a, **k):
        captured_timeouts.append(k.get('timeout'))
        return StubOk()

    def raising_warning(message, *_a, **_k):
        attempts.append(str(message))
        if logger_failure == 'systemexit':
            raise SystemExit(9)
        raise RuntimeError('logger.warning failed')

    def raising_ki_warning(message, *_a, **_k):
        attempts.append(str(message))
        raise KeyboardInterrupt

    def record_system_error(job_name, exc):
        system_errors.append((job_name, exc))

    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        good_snapshot = _timeout_snapshot('2027-01-01', '2027-01-10')  # 10 天 → 1506
        bad_date_snapshot = _timeout_snapshot('bad-date', '2027-01-10')
        with patch.object(sanitize_util, 'get_config', return_value=good_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        # (i) get_config 回 None + logger.warning 拋錯：警告經 _safe_warn 吞掉，仍回 last-good
        with patch.object(sanitize_util, 'get_config', return_value=None), \
                patch.object(run_schedule.logger, 'warning', raising_warning):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        # (ii) bad-date 快照 + logger.warning 拋錯：走推導失敗第二分支，仍回 last-good
        with patch.object(sanitize_util, 'get_config', return_value=bad_date_snapshot), \
                patch.object(run_schedule.logger, 'warning', raising_warning):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        assert len(attempts) == 2
        assert '無法取得 config.py 快照' in attempts[0]
        assert '無法依 config.py 快照推導' not in attempts[0]
        assert '無法依 config.py 快照推導' in attempts[1]
        assert '無法取得 config.py 快照' not in attempts[1]
        # job() 端到端：logger 故障不阻斷本次 job，實際執行 1 次且 timeout==last-good，
        # 未走系統錯誤通知（stub 回 rc0；patch 記錄 _log_and_notify_system_error 應為空）
        run_schedule.subprocess.run = stub_run
        with patch.object(sanitize_util, 'get_config', return_value=None), \
                patch.object(run_schedule.logger, 'warning', raising_warning), \
                patch.object(run_schedule, '_log_and_notify_system_error', record_system_error):
            run_schedule.job()
        assert captured_timeouts == [1506]
        assert system_errors == []
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        assert len(attempts) == 3
        assert '無法取得 config.py 快照' in attempts[2]
        assert '無法依 config.py 快照推導' not in attempts[2]
        # logger.warning 拋 KeyboardInterrupt 不在 _safe_warn 吞例外範圍，仍向上拋
        with patch.object(sanitize_util, 'get_config', return_value=None), \
                patch.object(run_schedule.logger, 'warning', raising_ki_warning):
            try:
                run_schedule._resolve_job_timeout_seconds()
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('logger.warning 拋 KeyboardInterrupt 應向上拋，不得被吞')
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        # 第二分支（推導失敗）同理：logger.warning 拋 KeyboardInterrupt 仍向上拋
        with patch.object(sanitize_util, 'get_config', return_value=bad_date_snapshot), \
                patch.object(run_schedule.logger, 'warning', raising_ki_warning):
            try:
                run_schedule._resolve_job_timeout_seconds()
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('第二分支 logger.warning 拋 KeyboardInterrupt 應向上拋，不得被吞')
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
    finally:
        _stop_log_capture(handler, saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
    # （原「發生系統錯誤」log_text 空轉斷言已刪：該字眼唯一出處為被 recorder patch 的
    # _log_and_notify_system_error 本體，不可能出現在 records；未走系統錯誤路徑
    # 已由上方 captured_timeouts==[1506] 與 system_errors==[] 斷言證明。）


@pytest.mark.parametrize('logger_failure', [
    pytest.param('runtimeerror', id='logger-runtimeerror'),
    pytest.param('systemexit', id='logger-systemexit'),
])
def test_resolve_job_timeout_survives_logger_warning_failure(logger_failure):
    # Stage 3 B：pytest 下 parametrize 拆 RuntimeError／SystemExit 兩節點（同一斷言本體）；
    # 直接執行路徑由 run_all 展開 parametrize 案例逐一呼叫（見 run_all），與 pytest 兩節點對齊
    _run_resolve_logger_failure_case(logger_failure)


def _run_job_timeout_subprocess_case(branch):
    # Stage 3 C 單案例本體：每分支先建立 last-good=1506（_resolve 成功路徑），
    # 再經真實 job()+stub subprocess.run（rc0）執行 1 次，斷言 timeout 末值正確
    # （失敗分支=last-good 1506、合法分支=600）、呼叫次數正確、未走系統錯誤通知，
    # 並依分支核對警告文字分流；logger 故障分支改核對 _safe_warn 嘗試的警告訊息。
    # 每分支獨立呼叫並於 finally 還原 last-good，避免跨測／跨分支污染。
    import sanitize_util
    from contextlib import ExitStack
    from unittest.mock import patch

    class _HostileTimeoutConfig:
        @property
        def START_DATE(self):
            raise RuntimeError('hostile START_DATE')

    class StubOk:
        returncode = 0
        stdout = 'ok'
        stderr = ''

    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    captured_timeouts = []
    attempts = []
    system_errors = []
    records, handler, saved_level = _start_log_capture()

    def stub_run(*a, **k):
        captured_timeouts.append(k.get('timeout'))
        return StubOk()

    def raising_warning(message, *_a, **_k):
        attempts.append(str(message))
        if branch == 'logger-systemexit':
            raise SystemExit(9)
        raise RuntimeError('logger.warning failed')

    def record_system_error(job_name, exc):
        system_errors.append((job_name, exc))

    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        good_snapshot = _timeout_snapshot('2027-01-01', '2027-01-10')  # 10 天 → 1506
        with patch.object(sanitize_util, 'get_config', return_value=good_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        run_schedule.subprocess.run = stub_run
        with ExitStack() as stack:
            if branch in ('none', 'logger-runtimeerror', 'logger-systemexit'):
                stack.enter_context(patch.object(sanitize_util, 'get_config', return_value=None))
            elif branch == 'runtimeerror':
                stack.enter_context(patch.object(
                    sanitize_util, 'get_config', side_effect=RuntimeError('snapshot boom')))
            elif branch == 'systemexit':
                stack.enter_context(patch.object(
                    sanitize_util, 'get_config', side_effect=SystemExit(1)))
            elif branch == 'bad-date':
                stack.enter_context(patch.object(
                    sanitize_util, 'get_config',
                    return_value=_timeout_snapshot('bad-date', '2027-01-10')))
            elif branch == 'hostile':
                stack.enter_context(patch.object(
                    sanitize_util, 'get_config', return_value=_HostileTimeoutConfig()))
            elif branch == 'reverse':
                stack.enter_context(patch.object(
                    sanitize_util, 'get_config',
                    return_value=_timeout_snapshot('2027-01-10', '2027-01-01')))
            elif branch == 'legit-600':
                stack.enter_context(patch.object(
                    sanitize_util, 'get_config',
                    return_value=_timeout_snapshot('2027-01-01', '2027-01-02')))
            else:
                raise AssertionError(f'未知的 Stage 3 C 分支：{branch}')
            if branch in ('logger-runtimeerror', 'logger-systemexit'):
                stack.enter_context(patch.object(
                    run_schedule.logger, 'warning', raising_warning))
            stack.enter_context(patch.object(
                run_schedule, '_log_and_notify_system_error', record_system_error))
            run_schedule.job()
        expected_timeout = 600 if branch == 'legit-600' else 1506
        assert captured_timeouts == [expected_timeout]  # 呼叫次數恰 1 次、序列末值正確
        assert captured_timeouts[-1] == expected_timeout
        assert system_errors == []
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == expected_timeout
        log_text = '\n'.join(records)
        if branch in ('logger-runtimeerror', 'logger-systemexit'):
            assert len(attempts) == 1  # 警告被拋錯吞掉前確實嘗試發出且走第一分支
            assert '無法取得 config.py 快照' in attempts[0]
            assert '無法依 config.py 快照推導' not in attempts[0]
        elif branch in ('none', 'runtimeerror', 'systemexit'):
            assert '無法取得 config.py 快照' in log_text
            assert '無法依 config.py 快照推導' not in log_text
        elif branch in ('bad-date', 'hostile', 'reverse'):
            assert '無法依 config.py 快照推導' in log_text
            assert '無法取得 config.py 快照' not in log_text
        elif branch == 'legit-600':
            assert '無法取得 config.py 快照' not in log_text
            assert '無法依 config.py 快照推導' not in log_text
    finally:
        _stop_log_capture(handler, saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


@pytest.mark.parametrize('branch', [
    pytest.param('none', id='get-config-none'),
    pytest.param('runtimeerror', id='get-config-runtimeerror'),
    pytest.param('systemexit', id='get-config-systemexit'),
    pytest.param('bad-date', id='bad-date'),
    pytest.param('hostile', id='hostile-start-date'),
    pytest.param('reverse', id='reverse-date'),
    pytest.param('legit-600', id='legit-600'),
    pytest.param('logger-runtimeerror', id='logger-runtimeerror'),
    pytest.param('logger-systemexit', id='logger-systemexit'),
])
def test_job_timeout_subprocess_e2e_branches(branch):
    # Stage 3 C：pytest 下 parametrize 拆 9 分支節點（同一斷言本體）；
    # 直接執行路徑由 run_all 展開 parametrize 案例逐一呼叫（見 run_all），與 pytest 節點對齊。
    # 既有 3950 測已覆蓋快照失敗到 run_script(timeout_seconds=) 參數層，本測補到
    # subprocess.run(timeout=) 層，不改寫既有測。
    _run_job_timeout_subprocess_case(branch)


def test_job_timeout_hostile_systemexit_snapshot_via_job_keeps_last_good():
    # Final Polish T6（P3-4）：START_DATE property 拋 SystemExit 的 hostile 快照經真實 job() +
    # stub subprocess.run → timeout==1506（last-good）、未走系統錯誤通知、last-good 不變。
    import sanitize_util
    from unittest.mock import patch

    class _HostileSystemExitConfig:
        @property
        def START_DATE(self):
            raise SystemExit(9)

    class StubOk:
        returncode = 0
        stdout = 'ok'
        stderr = ''

    had_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    had_short_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_short_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    captured_timeouts = []
    system_errors = []

    def stub_run(*a, **k):
        captured_timeouts.append(k.get('timeout'))
        return StubOk()

    def record_system_error(job_name, exc):
        system_errors.append((job_name, exc))

    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)  # N3 地板隔離：預設地板 0.3，避免本機 override 靜默改期望
        good_snapshot = _timeout_snapshot('2027-01-01', '2027-01-10')  # 10 天 → 1506
        with patch.object(sanitize_util, 'get_config', return_value=good_snapshot):
            assert run_schedule._resolve_job_timeout_seconds() == 1506
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
        run_schedule.subprocess.run = stub_run
        with patch.object(sanitize_util, 'get_config', return_value=_HostileSystemExitConfig()), \
                patch.object(run_schedule, '_log_and_notify_system_error', record_system_error):
            run_schedule.job()
        assert captured_timeouts == [1506]
        assert system_errors == []
        assert run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS == 1506
    finally:
        run_schedule.subprocess.run = real_run
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        if had_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        if had_short_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_short_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)


def test_merged_floor_snapshot_interval_floor5_and_override():
    # PR #29×#30 合併迴歸①：熱路徑 _interval_from_snapshot 經 validator 套 N3 地板——
    # 無 override 時 raw 1→5、raw 0→5；EZTRAVEL_ALLOW_SHORT_INTERVAL 精確 '1' 時地板 1（1→1、0→1）。
    # env save/restore 嚴格，避免本機環境靜默改期望。
    import types
    had_env = 'EZTRAVEL_ALLOW_SHORT_INTERVAL' in os.environ
    old_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_INTERVAL')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_INTERVAL', None)
        assert run_schedule._interval_from_snapshot(
            types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=1)) == 5
        assert run_schedule._interval_from_snapshot(
            types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=0)) == 5
        os.environ['EZTRAVEL_ALLOW_SHORT_INTERVAL'] = '1'
        assert run_schedule._interval_from_snapshot(
            types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=1)) == 1
        assert run_schedule._interval_from_snapshot(
            types.SimpleNamespace(SCHEDULE_INTERVAL_MINUTES=0)) == 1
    finally:
        if had_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_INTERVAL'] = old_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_INTERVAL', None)


def test_merged_floor_snapshot_timeout_delay_floor03_and_override():
    # PR #29×#30 合併迴歸②：快照逾時推導經 _normalize_request_delay_seconds 套延遲地板——
    # delay raw 0 無 override 時以 0.3 推導（10 天、2 來源 → int(10*2*60.3)+300 = 1506）；
    # EZTRAVEL_ALLOW_SHORT_DELAY 精確 '1' 時以 0 推導（→ 1500）。env save/restore 嚴格。
    had_delay_env = 'EZTRAVEL_ALLOW_SHORT_DELAY' in os.environ
    old_delay_env = os.environ.get('EZTRAVEL_ALLOW_SHORT_DELAY')
    had_long_env = 'EZTRAVEL_ALLOW_LONG_RANGE' in os.environ
    old_long_env = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    try:
        os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        snapshot = _timeout_snapshot('2027-01-01', '2027-01-10')  # REQUEST_DELAY_SECONDS=0
        assert run_schedule._compute_job_timeout_seconds_with_status(snapshot) == (1506, True)
        assert run_schedule._compute_job_timeout_seconds(snapshot) == 1506
        os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = '1'
        assert run_schedule._compute_job_timeout_seconds_with_status(snapshot) == (1500, True)
        assert run_schedule._compute_job_timeout_seconds(snapshot) == 1500
    finally:
        if had_delay_env:
            os.environ['EZTRAVEL_ALLOW_SHORT_DELAY'] = old_delay_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_SHORT_DELAY', None)
        if had_long_env:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = old_long_env
        else:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)

def test_notify_failure_load_alert_ts_failure_aborts_without_send_or_cooldown():
    # P3-3：冷卻檢查的 load_alert_ts 拋 Exception/SystemExit（逸出其內部處理，
    # 如敵意 patch）→ 整體中止發送：零 POST、不寫冷卻、只記類別名（不含例外原文機密）
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    real_load = run_schedule.load_alert_ts
    post_calls = []

    def counting_post(*a, **k):
        post_calls.append((a, k))
        return _Resp(200, {'ok': True})

    records, handler, saved_level = _start_log_capture()
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        for exc_type in (RuntimeError, SystemExit):
            marker = f'SECRET_MARKER_LOAD_{exc_type.__name__}_DO_NOT_LOG'

            def boom_load(*a, _exc_type=exc_type, _marker=marker, **k):
                raise _exc_type(_marker)

            post_calls.clear()
            records.clear()
            run_schedule.load_alert_ts = boom_load
            try:
                result = run_schedule.notify_failure('機票爬蟲任務', 'detail-load-boom')
            finally:
                run_schedule.load_alert_ts = real_load
            assert result is None
            assert post_calls == [], post_calls
            assert run_schedule.load_alert_ts() == 0.0
            log_text = '\n'.join(records)
            assert '發送失敗通知時發生錯誤' in log_text, records
            assert exc_type.__name__ not in log_text, records
            assert marker not in log_text, records
    finally:
        run_schedule.load_alert_ts = real_load
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_time_failure_aborts_without_send_or_cooldown():
    # P3-3：冷卻檢查左運算元 time.time() 拋 Exception/SystemExit → 整體中止發送：
    # 零 POST、不寫冷卻、只記類別名。狀態檔缺席時 load 回 0.0，time 失敗確定性觸發。
    import types
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    real_time_module = run_schedule.time
    post_calls = []

    def counting_post(*a, **k):
        post_calls.append((a, k))
        return _Resp(200, {'ok': True})

    records, handler, saved_level = _start_log_capture()
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        for exc_type in (RuntimeError, SystemExit):
            marker = f'SECRET_MARKER_TIME_{exc_type.__name__}_DO_NOT_LOG'

            def boom_time(_exc_type=exc_type, _marker=marker):
                raise _exc_type(_marker)

            post_calls.clear()
            records.clear()
            _reset_state()
            run_schedule.time = types.SimpleNamespace(time=boom_time, sleep=lambda s: None)
            try:
                result = run_schedule.notify_failure('機票爬蟲任務', 'detail-time-boom')
            finally:
                run_schedule.time = real_time_module
            assert result is None
            assert post_calls == [], post_calls
            assert run_schedule.load_alert_ts() == 0.0
            log_text = '\n'.join(records)
            assert '發送失敗通知時發生錯誤' in log_text, records
            assert exc_type.__name__ not in log_text, records
            assert marker not in log_text, records
    finally:
        run_schedule.time = real_time_module
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_cooldown_check_interrupts_propagate():
    # P3-3：冷卻檢查遇 KeyboardInterrupt/GeneratorExit → 原樣向上拋（同一實例），
    # 不被 no-throw 邊界吞沒、零 POST、不寫冷卻
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    real_load = run_schedule.load_alert_ts
    post_calls = []

    def counting_post(*a, **k):
        post_calls.append((a, k))
        return _Resp(200, {'ok': True})

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        for exc_type in (KeyboardInterrupt, GeneratorExit):
            exc = exc_type(f'interrupt-{exc_type.__name__}')

            def boom_load(*a, _exc=exc, **k):
                raise _exc

            post_calls.clear()
            run_schedule.load_alert_ts = boom_load
            try:
                try:
                    run_schedule.notify_failure('機票爬蟲任務', 'detail-interrupt')
                except exc_type as caught:
                    assert caught is exc
                else:
                    raise AssertionError(f'{exc_type.__name__} 應向上拋出')
            finally:
                run_schedule.load_alert_ts = real_load
            assert post_calls == [], post_calls
            assert run_schedule.load_alert_ts() == 0.0
    finally:
        run_schedule.load_alert_ts = real_load
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_sanitize_failure_aborts_without_send_or_cooldown():
    # P3-3：detail 脫敏 sanitize_truncated 拋 Exception/SystemExit → 整體中止發送：
    # 未脫敏 detail 絕不送出（零 POST）、不寫冷卻、只記類別名（不含例外原文機密）
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    real_sanitize = run_schedule.sanitize_truncated
    post_calls = []

    def counting_post(*a, **k):
        post_calls.append((a, k))
        return _Resp(200, {'ok': True})

    records, handler, saved_level = _start_log_capture()
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        for exc_type in (RuntimeError, SystemExit):
            marker = f'SECRET_MARKER_SANITIZE_{exc_type.__name__}_DO_NOT_LOG'

            def boom_sanitize(*a, _exc_type=exc_type, _marker=marker, **k):
                raise _exc_type(_marker)

            post_calls.clear()
            records.clear()
            run_schedule.sanitize_truncated = boom_sanitize
            try:
                result = run_schedule.notify_failure(
                    '機票爬蟲任務', 'raw-detail-must-never-be-sent-on-sanitize-failure')
            finally:
                run_schedule.sanitize_truncated = real_sanitize
            assert result is None
            assert post_calls == [], post_calls
            assert run_schedule.load_alert_ts() == 0.0
            log_text = '\n'.join(records)
            assert '發送失敗通知時發生錯誤' in log_text, records
            assert exc_type.__name__ not in log_text, records
            assert marker not in log_text, records
    finally:
        run_schedule.sanitize_truncated = real_sanitize
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_genuine_config_loss_still_logs_unavailable_message():
    # P3-4a 對照組：真正的 config 遺失（非權限阻斷，_perm_blocked 為 False）→
    # 首查「通知設定無法使用」與「無法讀取 config.py」仍須記錄，且無 chmod 警告；
    # 零 POST、不寫冷卻
    _reset_state()
    _absent = object()
    saved_config_module = sys.modules.get('config', _absent)
    real_post = requests.post
    post_calls = []

    def bomb_post(*a, **k):
        post_calls.append((a, k))
        raise AssertionError('requests.post 不應被呼叫')

    records, handler, saved_level = _start_log_capture()
    try:
        sys.modules['config'] = None
        requests.post = bomb_post
        result = run_schedule.notify_failure('機票爬蟲任務', 'detail-genuine-config-loss')
        assert result is None
        assert post_calls == [], post_calls
        log_text = '\n'.join(records)
        assert 'channel=config' in log_text, records
        assert '通知設定無法使用' not in log_text, records
        assert '無法讀取 config.py' in log_text, records
        assert 'chmod 600' not in log_text, records
        assert run_schedule.load_alert_ts() == 0.0
    finally:
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        if saved_config_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_config_module
        _reset_state()


def test_notify_failure_handler_class_name_not_logged():
    # 例外類別名與原文都不進 scheduler log；失敗不發送、不寫冷卻。
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    real_load = run_schedule.load_alert_ts
    post_calls = []

    def counting_post(*a, **k):
        post_calls.append((a, k))
        return _Resp(200, {'ok': True})

    Bad = type('Bad\n\x1b[31mFORGED_LOG_LINE', (RuntimeError,), {})

    def boom_load(*a, **k):
        raise Bad('SECRET_MARKER_HANDLER_INJECTION_DO_NOT_LOG')

    records, handler, saved_level = _start_log_capture()
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        run_schedule.load_alert_ts = boom_load
        try:
            result = run_schedule.notify_failure('機票爬蟲任務', 'detail-handler-injection')
        finally:
            run_schedule.load_alert_ts = real_load
        assert result is None
        assert post_calls == [], post_calls
        assert run_schedule.load_alert_ts() == 0.0
        error_records = [r for r in records if '發送失敗通知時發生錯誤' in r]
        assert len(error_records) == 1, records
        assert error_records[0] == '發送失敗通知時發生錯誤', error_records
        assert 'FORGED_LOG_LINE' not in '\n'.join(records), records
        assert 'SECRET_MARKER_HANDLER_INJECTION_DO_NOT_LOG' not in '\n'.join(records), records
    finally:
        run_schedule.load_alert_ts = real_load
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_handler_exotic_class_name_format_systemexit_fallback():
    # Phase 4b FIX 1：類別 __name__ 為 str 子類、__format__ 拋 SystemExit（舊 f-string
    # 會直接逸出 notify_failure）；__str__ 同樣拋 SystemExit 使 one_line 轉型逸出至
    # BaseException fallback → 記 '***'、不拋出、不發送、不寫冷卻
    _reset_state()
    saved = _save_attrs(fake_config, ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    real_post = requests.post
    real_sanitize = run_schedule.sanitize_truncated
    post_calls = []

    def counting_post(*a, **k):
        post_calls.append((a, k))
        return _Resp(200, {'ok': True})

    class _EvilName(str):
        def __format__(self, spec=''):
            raise SystemExit('boom-format')

        def __str__(self):
            raise SystemExit('boom-str')

    class _EvilErr(RuntimeError):
        pass

    _EvilErr.__name__ = _EvilName('EvilName')

    def boom_sanitize(*a, **k):
        raise _EvilErr('SECRET_MARKER_EXOTIC_DO_NOT_LOG')

    records, handler, saved_level = _start_log_capture()
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        requests.post = counting_post
        run_schedule.sanitize_truncated = boom_sanitize
        try:
            result = run_schedule.notify_failure('機票爬蟲任務', 'detail-exotic-class-name')
        finally:
            run_schedule.sanitize_truncated = real_sanitize
        assert result is None
        assert post_calls == [], post_calls
        assert run_schedule.load_alert_ts() == 0.0
        error_records = [r for r in records if '發送失敗通知時發生錯誤' in r]
        assert len(error_records) == 1, records
        assert error_records[0] == '發送失敗通知時發生錯誤', error_records
        assert 'EvilName' not in '\n'.join(records), records
        assert 'SECRET_MARKER_EXOTIC_DO_NOT_LOG' not in '\n'.join(records), records
    finally:
        run_schedule.sanitize_truncated = real_sanitize
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        _reset_state()


def test_notify_failure_warn_emit_failure_falls_back_to_generic_message():
    # Phase 4b FIX 2：權限阻斷警告發出失敗（logger.warning 拋 RuntimeError）時，
    # 任一旗標皆未設定 → adapter 通用「通知設定無法使用」作為後備訊號浮現，
    # 不逸出、零 POST、不寫冷卻
    import shutil
    import types
    from unittest.mock import patch
    _reset_state()
    saved = _save_attrs(fake_config, (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = requests.post
    real_warning = run_schedule.logger.warning
    post_calls = []

    def counting_post(*a, **k):
        post_calls.append((a, k))
        return _Resp(200, {'ok': True})

    def boom_warning(*a, **k):
        raise RuntimeError('warn-boom-secret')

    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'config.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('X = 1\n')
    os.chmod(path, 0o644)
    fake_spec = types.SimpleNamespace(origin=path)
    import sanitize_util
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    records, handler, saved_level = _start_log_capture()
    try:
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = sys.modules.get('config')
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_AAAAAAAAAAAAAAAA1111'
        fake_config.LINE_USER_ID = 'U' + '0' * 32
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        fake_config.TELEGRAM_CHAT_ID = '123456789'
        requests.post = counting_post
        run_schedule.logger.warning = boom_warning
        try:
            with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
                result = run_schedule.notify_failure('機票爬蟲任務', 'detail-warn-emit-fails')
        finally:
            run_schedule.logger.warning = real_warning
        assert result is None
        assert post_calls == [], post_calls
        assert run_schedule.load_alert_ts() == 0.0
        log_text = '\n'.join(records)
        assert 'channel=config' in log_text, records
        assert 'warn-boom-secret' not in log_text, records
    finally:
        run_schedule.logger.__dict__.pop('warning', None)
        _stop_log_capture(handler, saved_level)
        requests.post = real_post
        _restore_attrs(fake_config, saved)
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        _reset_state()
        shutil.rmtree(tmp, ignore_errors=True)


def test_notify_failure_gate_first_warn_emit_failure_falls_back_to_generic_message():
    # Phase 4c：權限在 provider 與 gate 之間才失效（首呼 unblocked、之後 blocked）
    # 且警告發出失敗（logger.warning 拋 RuntimeError）：gate 的 _warn_blocked 拋出
    # 使 LINE 管道失敗，下個 provider 重試 _warn_blocked 再拋出 → _call_provider
    # 吞下，中途通用「通知設定已失效」浮現（_perm_blocked 維持 False）；準確的
    # chmod 警告因發出恆失敗而缺席。零 POST、不寫冷卻、不逸出
    import sanitize_util
    import types
    from unittest.mock import patch
    _reset_state()
    cfg = types.SimpleNamespace(
        LINE_CHANNEL_ACCESS_TOKEN='REAL_LINE_TOKEN_ABC_12345678901234567890',
        LINE_USER_ID='U' + '1' * 32,
        TELEGRAM_BOT_TOKEN='123456789:AAFakeTokenForTests_0123456789',
        TELEGRAM_CHAT_ID='123456789',
    )
    perm_warning = '警告：config.py 權限過於寬鬆（0o644），含機密設定，請執行 chmod 600 config.py 僅供擁有者讀寫'
    perm_calls = {'n': 0}

    def fake_perm(*_a, **_k):
        perm_calls['n'] += 1
        if perm_calls['n'] == 1:
            return (False, None)
        return (True, perm_warning)

    post_calls = []

    def fake_post(url, *a, **k):
        post_calls.append(url)
        return _Resp(200, {'ok': True})

    def boom_warning(*a, **k):
        raise RuntimeError('warn-boom-secret')

    real_warning = run_schedule.logger.warning
    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.logger.warning = boom_warning
        try:
            with patch.object(sanitize_util, 'get_config', return_value=cfg), \
                 patch.object(sanitize_util, 'config_permission_blocked', side_effect=fake_perm), \
                 patch.object(requests, 'post', side_effect=fake_post):
                result = run_schedule.notify_failure('機票爬蟲任務', 'detail-gate-first-warn-emit-fails')
        finally:
            run_schedule.logger.warning = real_warning
        assert result is None
        assert post_calls == [], post_calls
        assert run_schedule.load_alert_ts() == 0.0
        log_text = '\n'.join(records)
        assert 'channel=config' in log_text, records
        assert 'chmod 600' not in log_text, records
        assert 'warn-boom-secret' not in log_text, records
    finally:
        run_schedule.logger.__dict__.pop('warning', None)
        _stop_log_capture(handler, saved_level)
        _reset_state()


def test_stop_reason_constants_parity_and_no_scraper_import():
    import ast
    import shutil
    import scraper
    for name in (
        'STOP_REASON_PREFIX',
        'STOP_REASON_DAILY_BUDGET_EXHAUSTED',
        'STOP_REASON_LEDGER_READ_FAILED',
        'STOP_REASON_LEDGER_RECORD_FAILED',
        'STOP_REASON_RATE_LIMIT_COOLDOWN',
        'STOP_REASON_RATE_LIMITED_STOP',
        'STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE',
        'STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED',
        'STOP_REASON_PARTIAL_ALERT_DELIVERED',
    ):
        assert getattr(run_schedule, name) == getattr(scraper, name), name
    assert run_schedule.STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED == 'cooldown_state_persist_failed'
    assert run_schedule.STOP_REASON_PARTIAL_ALERT_DELIVERED == 'partial_failure_alert_delivered'
    assert scraper.STOP_REASON_PARTIAL_ALERT_DELIVERED == 'partial_failure_alert_delivered'

    rs_path = os.path.join(ROOT, 'run_schedule.py')
    with open(rs_path, 'r', encoding='utf-8') as f:
        tree = ast.parse(f.read(), filename=rs_path)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split('.')[0])
    assert 'scraper' not in imported and 'request_ledger' not in imported, imported

    tmp = tempfile.mkdtemp()
    try:
        env = {
            **os.environ,
            'SCHEDULER_LOG_PATH': os.path.join(tmp, 's.log'),
            'SCHEDULER_STATE_PATH': os.path.join(tmp, '.s.json'),
            'PYTHONPATH': child_root(),
        }
        proc = subprocess.run(
            [
                sys.executable, '-c',
                "import sys, run_schedule; "
                "assert 'scraper' not in sys.modules; "
                "assert 'request_ledger' not in sys.modules",
            ],
            cwd=tmp,
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
        )
        assert proc.returncode == 0, proc.stderr
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_run_script_rc7_daily_budget_exhausted_info_no_notify_no_cooldown():
    import logging
    _reset_state()
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    calls = []
    stdout_secret = 'FAKE_STDOUT_SECRET_BUDGET_123456'
    stderr_secret = 'FAKE_STDERR_SECRET_BUDGET_123456'

    class Stub:
        returncode = 7
        stdout = f'out line\nGMAIL_PASSWORD={stdout_secret}\nout tail'
        stderr = (
            f'err line\nGMAIL_PASSWORD={stderr_secret}\n'
            f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_DAILY_BUDGET_EXHAUSTED}\n'
        )

    level_records = []

    class LevelCapture(logging.Handler):
        def emit(self, record):
            level_records.append((record.levelno, record.getMessage()))

    handler = LevelCapture(level=logging.INFO)
    saved_level = run_schedule.logger.level
    run_schedule.logger.setLevel(logging.INFO)
    run_schedule.logger.addHandler(handler)
    try:
        run_schedule.save_alert_ts(12345.0)
        run_schedule.notify_failure = lambda *a, **k: calls.append((a, k))
        run_schedule.subprocess.run = lambda *a, **k: Stub()
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert calls == [], calls
        assert run_schedule.load_alert_ts() == 12345.0
        assert all(lvl < logging.ERROR for lvl, _ in level_records), level_records
        msgs = [m for _, m in level_records]
        log_text = '\n'.join(msgs)
        assert '今日請求預算已達上限' in log_text, msgs
        assert '標準輸出（最後 20 行）:' in msgs
        assert '錯誤訊息（最後 20 行）:' in msgs
        assert stdout_secret not in log_text and stderr_secret not in log_text
        assert '***' in log_text
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        run_schedule.logger.removeHandler(handler)
        run_schedule.logger.setLevel(saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify
        _reset_state()


def test_run_script_rc7_other_reasons_and_empty_stderr_notify_failure():
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    calls = []
    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.notify_failure = lambda *a, **k: calls.append((a, k))
        stderr_cases = (
            f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_LEDGER_READ_FAILED}\n',
            f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_LEDGER_RECORD_FAILED}\n',
            f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_RATE_LIMIT_COOLDOWN}\n',
            f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_RATE_LIMITED_STOP}\n',
            f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE}\n',
            '',
        )
        for stderr_val in stderr_cases:
            calls.clear()
            records.clear()

            class Stub:
                returncode = 7
                stdout = 'out\n'
                stderr = stderr_val

            run_schedule.subprocess.run = lambda *a, _s=Stub, **k: _s()
            run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
            assert len(calls) == 1, f'stderr={stderr_val!r}, calls={calls}'
            assert 'exit code=7' in calls[0][0][1]
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _stop_log_capture(handler, saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify


def test_run_script_rc7_spoofed_earlier_marker_last_wins():
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    calls = []
    records, handler, saved_level = _start_log_capture()
    try:
        run_schedule.notify_failure = lambda *a, **k: calls.append((a, k))

        class SpoofedStub:
            returncode = 7
            stdout = ''
            stderr = (
                f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_DAILY_BUDGET_EXHAUSTED}\n'
                'some noise\n'
                f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_LEDGER_RECORD_FAILED}\n'
            )

        run_schedule.subprocess.run = lambda *a, **k: SpoofedStub()
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert len(calls) == 1, calls

        # 非法後綴（含空白/標點）不視為有效 token
        assert run_schedule._extract_stop_reason(
            f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_DAILY_BUDGET_EXHAUSTED} \n'
        ) is None
        calls.clear()

        class TrailingSpaceStub:
            returncode = 7
            stdout = ''
            stderr = f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_DAILY_BUDGET_EXHAUSTED} \n'

        run_schedule.subprocess.run = lambda *a, **k: TrailingSpaceStub()
        run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert len(calls) == 1, calls
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _stop_log_capture(handler, saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify


def test_run_script_rc7_partial_failure_alert_delivered_info_no_notify():
    import logging
    _reset_state()
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    calls = []
    records, handler, saved_level = _start_log_capture()
    level_records = []

    class LevelCapture(logging.Handler):
        def emit(self, record):
            level_records.append((record.levelno, record.getMessage()))

    level_handler = LevelCapture(level=logging.INFO)
    run_schedule.logger.addHandler(level_handler)
    try:
        run_schedule.save_alert_ts(12345.0)
        run_schedule.notify_failure = lambda *a, **k: calls.append((a, k))
        fake_result = subprocess.CompletedProcess(
            args=[sys.executable, run_schedule.SCRAPER_PATH],
            returncode=7,
            stdout=(
                'out line\n'
                'GMAIL_PASSWORD=RC7_STDOUT_CREDENTIAL_SENTINEL_7d5f\n'
                'out tail\n'
            ),
            stderr=(
                'err line\n'
                'TELEGRAM_BOT_TOKEN=RC7_STDERR_CREDENTIAL_SENTINEL_91a2\n'
                f'{run_schedule.STOP_REASON_PREFIX}{run_schedule.STOP_REASON_PARTIAL_ALERT_DELIVERED}\n'
            ),
        )
        run_schedule.subprocess.run = lambda *a, **k: fake_result
        result = run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert result is None
        assert calls == [], calls
        assert run_schedule.load_alert_ts() == 12345.0
        log_text = '\n'.join(records)
        assert 'RC7_STDOUT_CREDENTIAL_SENTINEL_7d5f' not in log_text, records
        assert 'RC7_STDERR_CREDENTIAL_SENTINEL_91a2' not in log_text, records
        assert 'GMAIL_PASSWORD=***' in log_text, records
        assert 'TELEGRAM_BOT_TOKEN=***' in log_text, records
        assert '子程序已送達部分失敗告警，排程器不重複通知' in log_text, records
        partial_levels = [
            lvl for lvl, msg in level_records
            if '子程序已送達部分失敗告警，排程器不重複通知' in msg
        ]
        assert partial_levels == [logging.INFO], level_records
        assert '標準輸出（最後 20 行）:' in records
        assert '錯誤訊息（最後 20 行）:' in records
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        run_schedule.logger.removeHandler(level_handler)
        _stop_log_capture(handler, saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify
        _reset_state()


def test_run_script_notify_failure_raises_on_failure_is_swallowed():
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    records, handler, saved_level = _start_log_capture()
    calls = []
    try:
        def _raising_notify(job_name, detail):
            calls.append((job_name, detail))
            raise RuntimeError('fake-notify-boom-secret')

        run_schedule.notify_failure = _raising_notify
        fake_result = subprocess.CompletedProcess(
            args=[sys.executable, run_schedule.SCRAPER_PATH],
            returncode=1,
            stdout='out line\n',
            stderr='err line\n',
        )
        run_schedule.subprocess.run = lambda *a, **k: fake_result
        result = run_schedule.run_script(run_schedule.SCRAPER_PATH, '任務')
        assert result is None
        assert len(calls) == 1, calls
        assert calls[0][0] == '任務', calls
        assert 'exit code=1' in calls[0][1], calls
        assert 'out line' in calls[0][1], calls
        assert 'err line' in calls[0][1], calls
        log_text = '\n'.join(records)
        assert '通知失敗: RuntimeError' in log_text, records
        assert '發生系統錯誤' not in log_text, records
        assert 'fake-notify-boom-secret' not in log_text, records
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _stop_log_capture(handler, saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify


def test_run_script_notify_failure_raises_on_timeout_is_swallowed():
    saved_last_good = run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS
    real_run = run_schedule.subprocess.run
    real_notify = run_schedule.notify_failure
    records, handler, saved_level = _start_log_capture()
    calls = []
    try:
        def _raising_notify(job_name, detail):
            calls.append((job_name, detail))
            raise RuntimeError('fake-notify-boom-secret')

        def _raising_run(*a, **k):
            raise subprocess.TimeoutExpired(cmd=run_schedule.SCRAPER_PATH, timeout=123)

        run_schedule.notify_failure = _raising_notify
        run_schedule.subprocess.run = _raising_run
        result = run_schedule.run_script(
            run_schedule.SCRAPER_PATH, '任務', timeout_seconds=123)
        assert result is None
        assert calls == [('任務', '執行逾時（超過 123 秒）已強制終止')], calls
        log_text = '\n'.join(records)
        assert '執行逾時（超過 123 秒）' in log_text, records
        assert '通知失敗: RuntimeError' in log_text, records
        assert '發生系統錯誤' not in log_text, records
        assert 'fake-notify-boom-secret' not in log_text, records
    finally:
        run_schedule._LAST_GOOD_JOB_TIMEOUT_SECONDS = saved_last_good
        _stop_log_capture(handler, saved_level)
        run_schedule.subprocess.run = real_run
        run_schedule.notify_failure = real_notify


def run_all():
    # 直接執行路徑：一般 test_* 零參數呼叫；parametrize 測試展開其案例逐一呼叫
    # （真實 pytest 讀 pytestmark、無 pytest 時的 stub 讀 _direct_cases），與 pytest 兩節點對齊
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    failed = 0
    total = 0
    for t in tests:
        param_arg_tuples = getattr(t, '_direct_cases', None)
        if param_arg_tuples is None:
            for mark in getattr(t, 'pytestmark', []):
                if mark.name == 'parametrize':
                    param_arg_tuples = [ps.values for ps in mark.args[1]]
                    break
        if param_arg_tuples is None:
            param_arg_tuples = [()]
        for args in param_arg_tuples:
            total += 1
            _post_snapshot = requests.post
            try:
                t(*args)
                print(f'PASS {t.__name__}')
            except AssertionError as e:
                failed += 1
                print(f'FAIL {t.__name__}: {e}')
            except SystemExit as e:
                failed += 1
                print(f'FAIL {t.__name__}: SystemExit: {e!r}')
            except Exception as e:
                failed += 1
                print(f'ERROR {t.__name__}: {e.__class__.__name__}: {e}')
            finally:
                requests.post = _post_snapshot
    print(f'{total - failed}/{total} passed')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    run_all()
