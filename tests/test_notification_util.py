# -*- coding: utf-8 -*-
"""notification_util 共用通知 adapter 的離線單元測試（不打網路、不需真實 config.py）。

用法：
    python3 tests/test_notification_util.py     # 直接執行
    python3 -m pytest tests/test_notification_util.py
"""
import sys
import os
import io
import re
import json
import types
import tempfile
import subprocess
import contextlib
import urllib.parse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

_TMPDIR = tempfile.mkdtemp()
os.environ.setdefault('SCHEDULER_LOG_PATH', os.path.join(_TMPDIR, 'schedule_log.log'))
os.environ.setdefault('SCHEDULER_STATE_PATH', os.path.join(_TMPDIR, '.scheduler_state.json'))

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
if 'config' not in sys.modules:
    import conftest  # noqa: F401,E402
fake_config = sys.modules['config']

import requests  # noqa: E402
import notification_util  # noqa: E402

LINE_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
LINE_USER = 'U' + '0' * 32
TG_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
TG_CHAT = '123456789'
GMAIL_USER = 'sender@gmail.com'
GMAIL_PASSWORD = 'fake_app_password_value_123456'
TO_EMAIL = 'receiver12345@example.com'

_MISSING = object()


def _cfg(**over):
    base = {
        'LINE_CHANNEL_ACCESS_TOKEN': '',
        'LINE_USER_ID': '',
        'GMAIL_USER': '',
        'GMAIL_PASSWORD': '',
        'TO_EMAIL': '',
        'TELEGRAM_BOT_TOKEN': '',
        'TELEGRAM_CHAT_ID': '',
    }
    base.update(over)
    return types.SimpleNamespace(**base)


def _valid_cfg(**over):
    base = {
        'LINE_CHANNEL_ACCESS_TOKEN': LINE_TOKEN,
        'LINE_USER_ID': LINE_USER,
        'GMAIL_USER': GMAIL_USER,
        'GMAIL_PASSWORD': GMAIL_PASSWORD,
        'TO_EMAIL': TO_EMAIL,
        'TELEGRAM_BOT_TOKEN': TG_TOKEN,
        'TELEGRAM_CHAT_ID': TG_CHAT,
    }
    base.update(over)
    return _cfg(**base)


class _Resp:
    def __init__(self, status_code=200, body=None, text=''):
        self.status_code = status_code
        self._body = {'ok': True} if body is None else body
        self.text = text or json.dumps(self._body, ensure_ascii=False)

    def json(self):
        return self._body


class _FakeSMTP:
    instances = []

    def __init__(self, *a, **k):
        self.args = a
        self.kwargs = k
        self.sent_messages = []
        self.sent_to_addrs = []
        self.starttls_kwargs = None
        self.login_args = None
        self.quit_called = False
        self.close_called = False
        _FakeSMTP.instances.append(self)

    def quit(self):
        self.quit_called = True
        return None

    def close(self):
        self.close_called = True
        return None

    def starttls(self, *a, **k):
        self.starttls_kwargs = k
        return None

    def login(self, *a, **k):
        self.login_args = a
        return None

    def send_message(self, msg, to_addrs=None, *a, **k):
        self.sent_messages.append(msg)
        self.sent_to_addrs.append(to_addrs)
        return {}


@contextlib.contextmanager
def _patched(post=None, smtp_cls=None):
    real_post = requests.post
    real_smtplib = notification_util.smtplib
    _FakeSMTP.instances.clear()
    if post is not None:
        requests.post = post
    if smtp_cls is not None:
        notification_util.smtplib = types.SimpleNamespace(SMTP=smtp_cls)
    try:
        yield
    finally:
        requests.post = real_post
        notification_util.smtplib = real_smtplib


def _bomb_post_factory(calls):
    def bomb(*a, **k):
        calls.append((a, k))
        raise AssertionError('不應呼叫 requests.post')
    return bomb


def test_all_disabled_any_sent_false():
    cfg = _cfg()
    post_calls = []
    smtp_calls = []

    class BombSMTP:
        def __init__(self, *a, **k):
            smtp_calls.append((a, k))
            raise AssertionError('不應呼叫 SMTP')

    with _patched(post=_bomb_post_factory(post_calls), smtp_cls=BombSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.line == 'disabled'
    assert result.email == 'disabled'
    assert result.telegram == 'disabled'
    assert result.any_sent is False
    assert result.config_unavailable is False
    assert result.stopped_early is False
    assert post_calls == [] and smtp_calls == []
    # 兩欄位皆空時 Telegram 不再靜默：比照 LINE/Email 發出 info 訊息並回 disabled
    assert any(level == 'info' and 'Telegram 通知未設定' in msg for level, msg in result.messages)


def test_structured_event_sink_distinguishes_disabled_channels_and_preserves_message_sink():
    events = []
    messages = []
    result = notification_util.send_notification(
        lambda: _cfg(), '測試訊息',
        message_sink=lambda level, message: messages.append((level, message)),
        event_sink=lambda level, event: events.append((level, event)),
    )

    assert (result.line, result.email, result.telegram) == ('disabled',) * 3
    assert events == [
        ('info', {'channel': 'line', 'outcome': 'disabled', 'reason': 'not_configured'}),
        ('info', {'channel': 'email', 'outcome': 'disabled', 'reason': 'not_configured'}),
        ('info', {'channel': 'telegram', 'outcome': 'disabled', 'reason': 'not_configured'}),
    ]
    assert messages == result.messages
    assert all(len(item) == 2 for item in messages)


def test_structured_event_sink_failure_does_not_change_notification_result():
    def bad_event_sink(_level, _event):
        raise RuntimeError('event sink failure')

    result = notification_util.send_notification(
        lambda: _cfg(), '測試訊息', event_sink=bad_event_sink)

    assert (result.line, result.email, result.telegram) == ('disabled',) * 3
    assert result.any_sent is False


def test_send_gate_block_does_not_emit_persistable_gate_reason():
    cfg = _valid_cfg()
    events = []

    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', send_gate=lambda: False,
            event_sink=lambda level, event: events.append((level, event)),
        )

    assert result.stopped_early is True
    assert result.any_sent is False
    assert result.line == 'disabled'
    assert events == []


def test_structured_event_sink_reports_line_transport_failure_without_diagnostics():
    canary = 'TRANSPORT_DIAGNOSTIC_CANARY'
    cfg = _valid_cfg(GMAIL_USER='', GMAIL_PASSWORD='', TO_EMAIL='',
                     TELEGRAM_BOT_TOKEN='', TELEGRAM_CHAT_ID='')
    events = []

    def fail_transport(*_args, **_kwargs):
        raise RuntimeError(canary)

    with _patched(post=fail_transport):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息',
            event_sink=lambda level, event: events.append((level, event)),
        )

    assert result.line == 'failed'
    assert events[0] == (
        'error',
        {'channel': 'line', 'outcome': 'failed', 'reason': 'transport_error'},
    )
    serialized = repr(events)
    assert canary not in serialized
    assert 'RuntimeError' not in serialized
    assert 'other' not in serialized


def test_sent_matrix_all_channels_and_defaults():
    cfg = _valid_cfg()
    captured = []
    events = []

    def fake_post(url, *a, **k):
        captured.append((url, k))
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息',
            event_sink=lambda level, event: events.append((level, event)),
        )
    assert (result.line, result.email, result.telegram) == ('sent', 'sent', 'sent')
    assert events == [
        ('info', {'channel': 'line', 'outcome': 'sent'}),
        ('info', {'channel': 'email', 'outcome': 'sent'}),
        ('info', {'channel': 'telegram', 'outcome': 'sent'}),
    ]
    assert result.any_sent is True
    assert len(captured) == 2
    assert all(k.get('allow_redirects') is False for _, k in captured)
    assert all(k.get('timeout') == 10 for _, k in captured)
    assert 'api.line.me' in captured[0][0]
    assert 'api.telegram.org' in captured[1][0]
    assert len(_FakeSMTP.instances) == 1
    inst = _FakeSMTP.instances[0]
    assert inst.args == ('smtp.gmail.com', 587)
    assert inst.kwargs.get('timeout') == 30
    assert inst.starttls_kwargs is not None and 'context' in inst.starttls_kwargs
    assert inst.login_args == (GMAIL_USER, GMAIL_PASSWORD)
    assert len(inst.sent_messages) == 1
    msg = inst.sent_messages[0]
    assert msg['Subject'] == '【便宜機票通知】易遊網爬蟲結果'
    assert msg['From'] == GMAIL_USER and msg['To'] == TO_EMAIL


def test_failed_channels_isolated_and_error_types_class_only():
    cfg = _valid_cfg()
    secret = GMAIL_PASSWORD

    class RaisingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            raise RuntimeError(f'smtp boom {secret}')

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            return _Resp(500, {}, 'server error')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=RaisingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.line == 'failed'
    assert result.email == 'failed'
    assert result.telegram == 'sent'
    assert result.any_sent is True
    assert result.error_types.get('email') == 'RuntimeError'
    joined = '\n'.join(m for _, m in result.messages)
    assert 'RuntimeError' in joined
    assert secret not in joined

    # 縱深防護：provider cfg 與 sanitize_util 的 fake config 來源刻意不一致時
    # （哨兵不在 sanitize 來源中），HTTP body 回顯 provider cfg 哨兵仍須精確遮蔽。
    sentinel = '246813579:SENTINELXYZ123'
    assert sentinel not in (fake_config.LINE_CHANNEL_ACCESS_TOKEN, fake_config.TELEGRAM_BOT_TOKEN)
    sentinel_cfg = _valid_cfg(
        LINE_CHANNEL_ACCESS_TOKEN=sentinel,
        TELEGRAM_BOT_TOKEN=sentinel,
        GMAIL_USER='',
        GMAIL_PASSWORD='',
        TO_EMAIL='',
    )

    def fake_post_echo(url, *a, **k):
        body_text = f'upstream echo {sentinel} rejected'
        if 'api.line.me' in url:
            return _Resp(500, {}, body_text)
        return _Resp(400, {'ok': False, 'description': body_text})

    with _patched(post=fake_post_echo, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: sentinel_cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    assert result.telegram == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert sentinel not in joined

    # 例外類別名含換行（惡意 type() 名稱）：存入 error_types／
    # provider_error_types 前即以 one_line 壓單行（與訊息路徑一致），
    # 結果物件與 to_dict() 副本皆不得殘留換行。三管道與 provider
    # （Exception／SystemExit 兩條 append 路徑）各驗一輪。
    BadNameError = type('Bad\nInjected', (RuntimeError,), {})
    BadExit = type('Bad\nExit', (SystemExit,), {})

    class BadNameSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            raise BadNameError('smtp bad-name boom')

    def fake_post_bad_name(url, *a, **k):
        raise BadNameError('post bad-name boom')

    with _patched(post=fake_post_bad_name, smtp_cls=BadNameSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.error_types == {'line': 'Bad Injected', 'email': 'Bad Injected',
                                  'telegram': 'Bad Injected'}, result.error_types
    assert all('\n' not in v for v in result.to_dict()['error_types'].values())

    def bad_provider():
        raise BadNameError('provider boom')

    result = notification_util.send_notification(bad_provider, '測試訊息')
    assert result.provider_error_types == ['Bad Injected']
    assert result.to_dict()['provider_error_types'] == ['Bad Injected']

    def bad_exit_provider():
        raise BadExit()

    result = notification_util.send_notification(bad_exit_provider, '測試訊息')
    assert result.provider_error_types == ['Bad Exit']
    assert all('\n' not in v for v in result.to_dict()['provider_error_types'])


def test_placeholder_channels_disabled():
    cfg = _valid_cfg(
        LINE_CHANNEL_ACCESS_TOKEN='YOUR_LINE_TOKEN',
        LINE_USER_ID='YOUR_LINE_USER_ID',
        GMAIL_USER='YOUR_EMAIL@gmail.com',
        GMAIL_PASSWORD='YOUR_GMAIL_PASSWORD',
        TO_EMAIL='RECEIVER_EMAIL@gmail.com',
        TELEGRAM_BOT_TOKEN='YOUR_TELEGRAM_BOT_TOKEN',
        TELEGRAM_CHAT_ID='YOUR_TELEGRAM_CHAT_ID',
    )
    post_calls = []
    with _patched(post=_bomb_post_factory(post_calls), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert (result.line, result.email, result.telegram) == ('disabled', 'disabled', 'disabled')
    assert result.any_sent is False
    assert post_calls == [] and _FakeSMTP.instances == []


def test_bad_type_value_isolated_per_channel():
    class BadStr:
        def __str__(self):
            raise RuntimeError('config str boom')

    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=BadStr())

    def fake_post(url, *a, **k):
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')  # 不得拋出
    assert result.line == 'failed'
    assert result.email == 'sent'
    assert result.telegram == 'sent'
    assert result.any_sent is True
    assert result.error_types.get('line') == 'RuntimeError'
    joined = '\n'.join(m for _, m in result.messages)
    assert '設定值轉型失敗' in joined and 'RuntimeError' in joined


def test_http_import_failure_isolated_email_still_sent():
    cfg = _valid_cfg()
    post_calls = []
    saved = sys.modules.get('requests', _MISSING)
    sys.modules['requests'] = None  # 模擬 HTTP 套件缺失／損壞
    try:
        with _patched(post=_bomb_post_factory(post_calls), smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(lambda: cfg, '測試訊息')  # 不得拋出
    finally:
        if saved is _MISSING:
            sys.modules.pop('requests', None)
        else:
            sys.modules['requests'] = saved
    assert result.email == 'sent'
    assert result.line == 'failed'
    assert result.telegram == 'failed'
    # sys.modules['requests'] = None 在不同 Python 版本可能是 ImportError
    # 或其子類 ModuleNotFoundError；兩者皆屬匯入失敗家族。
    assert result.error_types.get('line') in ('ImportError', 'ModuleNotFoundError')
    assert result.error_types.get('telegram') in ('ImportError', 'ModuleNotFoundError')
    assert len(_FakeSMTP.instances) == 1
    assert post_calls == []


def test_import_without_requests_has_no_side_effect_imports():
    code = (
        "import sys; sys.modules['requests'] = None; import notification_util; "
        "leaked = [m for m in ('config', 'scraper', 'run_schedule') if m in sys.modules]; "
        "assert not leaked, 'unexpected imports: %s' % leaked"
    )
    proc = subprocess.run(
        [sys.executable, '-c', code], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_provider_none_initial_no_attempts():
    calls = []
    provider_calls = []

    def provider():
        provider_calls.append(1)
        return None

    with _patched(post=_bomb_post_factory(calls), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(provider, '測試訊息')
    assert (result.line, result.email, result.telegram) == ('disabled', 'disabled', 'disabled')
    assert result.any_sent is False
    assert result.config_unavailable is True
    assert len(provider_calls) == 1
    assert calls == [] and _FakeSMTP.instances == []


def test_provider_raises_treated_as_unavailable():
    def provider():
        raise RuntimeError('provider boom')

    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(provider, '測試訊息')  # 不得拋出
    assert result.config_unavailable is True
    assert result.any_sent is False
    assert result.provider_error_types == ['RuntimeError']
    joined = '\n'.join(m for _, m in result.messages)
    assert 'provider boom' not in joined, '只記錄類別名，不得記錄例外訊息原文'


def test_provider_system_exit_treated_as_unavailable():
    provider_calls = []
    post_calls = []

    def provider():
        provider_calls.append(1)
        raise SystemExit(1)

    with _patched(post=_bomb_post_factory(post_calls), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(provider, '測試訊息')  # 不得拋出
    assert result.config_unavailable is True
    assert result.any_sent is False
    assert result.provider_error_types == ['SystemExit']
    assert len(provider_calls) == 1
    assert post_calls == [] and _FakeSMTP.instances == []


def test_provider_system_exit_midway_keeps_line_result():
    cfg = _valid_cfg()
    seq = [cfg]
    captured = []

    def provider():
        if seq:
            return seq.pop(0)
        raise SystemExit(1)

    def fake_post(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(provider, '測試訊息')  # 不得拋出
    assert result.line == 'sent'
    assert result.email == 'disabled'
    assert result.telegram == 'disabled'
    assert result.stopped_early is True
    assert result.config_unavailable is False
    assert result.provider_error_types == ['SystemExit']
    assert len(captured) == 1 and 'api.line.me' in captured[0]
    assert _FakeSMTP.instances == []


def test_provider_keyboard_interrupt_propagates():
    def provider():
        raise KeyboardInterrupt()

    try:
        notification_util.send_notification(provider, '測試訊息')
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError('KeyboardInterrupt 必須向外傳播，不得被 provider 邊界吞掉')


def test_provider_generator_exit_propagates():
    def provider():
        raise GeneratorExit()

    try:
        notification_util.send_notification(provider, '測試訊息')
    except GeneratorExit:
        pass
    else:
        raise AssertionError('GeneratorExit 必須向外傳播，不得被 provider 邊界吞掉')


def test_provider_generator_exit_midway_after_line_propagates():
    # 第二次 provider 呼叫才拋 GeneratorExit：LINE 已送達，後續管道不得再嘗試（無 SMTP）。
    cfg = _valid_cfg()
    seq = [cfg]
    post_calls = []

    def provider():
        if seq:
            return seq.pop(0)
        raise GeneratorExit()

    def fake_post(url, *a, **k):
        post_calls.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        try:
            notification_util.send_notification(provider, '測試訊息')
        except GeneratorExit:
            pass
        else:
            raise AssertionError('GeneratorExit 必須向外傳播')

    assert len(post_calls) == 1 and 'api.line.me' in post_calls[0]
    assert _FakeSMTP.instances == []


def test_provider_exception_class_name_newline_flattened():
    # 惡意改寫的例外類別名含換行：provider detail 訊息必須壓成單行（log 注入防護）。
    cfg = _valid_cfg()
    seq = [cfg]
    evil_cls = type('Evil\nInjected', (RuntimeError,), {})

    def provider():
        if seq:
            return seq.pop(0)
        raise evil_cls()

    with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(provider, '測試訊息')

    for level, message in result.messages:
        assert '\r' not in message and '\n' not in message, (level, message)
    joined = '\n'.join(m for _, m in result.messages)
    assert 'Evil Injected' in joined


def test_provider_none_midway_stops_remaining_channels():
    cfg = _valid_cfg()
    seq = [cfg, None]
    captured = []

    def fake_post(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: seq.pop(0) if seq else None, '測試訊息')
    assert result.line == 'sent'
    assert result.email == 'disabled'
    assert result.telegram == 'disabled'
    assert result.any_sent is True
    assert result.stopped_early is True
    assert result.config_unavailable is False
    assert len(captured) == 1 and 'api.line.me' in captured[0]
    assert _FakeSMTP.instances == []

    # 第二道再查（Email 送出後）回 None → Telegram 不得送
    cfg2 = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN='', LINE_USER_ID='')
    seq2 = [cfg2, cfg2, None]
    post_calls2 = []

    with _patched(post=_bomb_post_factory(post_calls2), smtp_cls=_FakeSMTP):
        result2 = notification_util.send_notification(lambda: seq2.pop(0) if seq2 else None, '測試訊息')
    assert result2.line == 'disabled'
    assert result2.email == 'sent'
    assert result2.telegram == 'disabled'
    assert result2.any_sent is True
    assert result2.stopped_early is True
    assert len(_FakeSMTP.instances) == 1
    assert post_calls2 == []

    # provider 中途拋例外（序列 [cfg, raise]）→ LINE 結果保留、stopped_early、後續不送
    cfg3 = _valid_cfg()
    seq3 = [cfg3]
    captured3 = []

    def fake_post3(url, *a, **k):
        captured3.append(url)
        return _Resp(200, {'ok': True})

    def raising_provider():
        if seq3:
            return seq3.pop(0)
        raise RuntimeError('provider midway boom')

    with _patched(post=fake_post3, smtp_cls=_FakeSMTP):
        result3 = notification_util.send_notification(raising_provider, '測試訊息')
    assert result3.line == 'sent'
    assert result3.email == 'disabled'
    assert result3.telegram == 'disabled'
    assert result3.any_sent is True
    assert result3.stopped_early is True
    assert result3.config_unavailable is False
    assert len(captured3) == 1 and 'api.line.me' in captured3[0]
    assert _FakeSMTP.instances == []


def test_custom_subject_used_for_email():
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, 'body-marker', subject='【自訂主旨】測試')
    assert result.email == 'sent'
    assert _FakeSMTP.instances[0].sent_messages[0]['Subject'] == '【自訂主旨】測試'


def test_email_quit_failure_after_accept_still_sent():
    # send_message 已回傳（無拒收）→ quit 失敗只警告類別名，管道仍為 sent
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)

    class QuitRaisingSMTP(_FakeSMTP):
        def quit(self):
            super().quit()
            raise RuntimeError('quit boom must not leak')

    with _patched(post=_bomb_post_factory([]), smtp_cls=QuitRaisingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert result.any_sent is True
    joined = '\n'.join(m for _, m in result.messages)
    assert 'RuntimeError' in joined
    assert 'quit boom' not in joined, '清理例外只記類別名'
    cleanup = [(level, m) for level, m in result.messages if '關閉失敗' in m]
    assert cleanup, result.messages
    assert all(level == 'warning' for level, _ in cleanup), cleanup  # 清理失敗只是 warning
    assert not any(level == 'error' and '關閉失敗' in m for level, m in result.messages), result.messages
    assert len(_FakeSMTP.instances) == 1
    assert _FakeSMTP.instances[0].quit_called is True
    assert _FakeSMTP.instances[0].close_called is True  # quit 失敗後仍嘗試 close


def test_email_refused_recipient_failed_with_warning():
    # 單一收件人被 SMTP 拒收（refused dict 非空）→ 不得宣稱 sent
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)

    class RefusingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {TO_EMAIL: (550, b'rejected')}

    with _patched(post=_bomb_post_factory([]), smtp_cls=RefusingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    assert result.any_sent is False
    joined = '\n'.join(m for _, m in result.messages)
    assert '拒收' in joined
    assert 'sent successfully' not in joined
    assert len(_FakeSMTP.instances) == 1
    assert _FakeSMTP.instances[0].quit_called is True


def test_email_quit_keyboard_interrupt_closes_socket_and_propagates():
    # quit 期間 Ctrl-C：先 close() 再重拋，不得洩漏連線
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)

    class QuitInterruptSMTP(_FakeSMTP):
        def quit(self):
            super().quit()
            raise KeyboardInterrupt()

    with _patched(post=_bomb_post_factory([]), smtp_cls=QuitInterruptSMTP):
        try:
            notification_util.send_notification(lambda: cfg, '測試訊息')
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('quit 的 KeyboardInterrupt 必須向外傳播')
    assert _FakeSMTP.instances[0].quit_called is True
    assert _FakeSMTP.instances[0].close_called is True


def test_email_refused_then_quit_and_close_raise_all_warnings():
    # 拒收（accepted=False）後 quit 與 close 都失敗：Email failed、清理訊息全為 warning、
    # close 仍被嘗試，且例外訊息原文不得外洩。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)

    class RefusedQuitCloseRaisingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {TO_EMAIL: (550, b'rejected')}

        def quit(self):
            super().quit()
            raise RuntimeError('quit boom must not leak')

        def close(self):
            self.close_called = True
            raise RuntimeError('close boom must not leak')

    with _patched(post=_bomb_post_factory([]), smtp_cls=RefusedQuitCloseRaisingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    cleanup = [(level, m) for level, m in result.messages if '關閉失敗' in m]
    assert cleanup, result.messages
    assert all(level == 'warning' for level, _ in cleanup), cleanup
    inst = _FakeSMTP.instances[0]
    assert inst.quit_called is True and inst.close_called is True
    joined = '\n'.join(m for _, m in result.messages)
    assert 'quit boom' not in joined and 'close boom' not in joined


def test_email_quit_keyboard_interrupt_with_close_raising_still_propagates():
    # quit 的 KeyboardInterrupt 優先於 close 的例外：close 已被嘗試，KI 仍向外傳播。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)

    class QuitInterruptCloseRaisingSMTP(_FakeSMTP):
        def quit(self):
            super().quit()
            raise KeyboardInterrupt()

        def close(self):
            self.close_called = True
            raise RuntimeError('close boom must not mask interrupt')

    with _patched(post=_bomb_post_factory([]), smtp_cls=QuitInterruptCloseRaisingSMTP):
        try:
            notification_util.send_notification(lambda: cfg, '測試訊息')
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('quit 的 KeyboardInterrupt 必須向外傳播')
    inst = _FakeSMTP.instances[0]
    assert inst.quit_called is True and inst.close_called is True


def test_email_quit_failure_before_accept_is_warning_with_class_only():
    # 尚未接受（拒收）時 quit 失敗：走 not-accepted 分支，warning 且只含類別名。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)

    class RefusedQuitRaisingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {TO_EMAIL: (550, b'rejected')}

        def quit(self):
            super().quit()
            raise RuntimeError('quit secret must not leak')

    with _patched(post=_bomb_post_factory([]), smtp_cls=RefusedQuitRaisingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    cleanup = [(level, m) for level, m in result.messages if '關閉失敗' in m]
    assert cleanup, result.messages
    assert all(level == 'warning' for level, _ in cleanup), cleanup
    assert any('SMTP 連線關閉失敗（RuntimeError）' in m for _, m in cleanup), cleanup
    assert all('quit secret' not in m for _, m in result.messages)


def test_email_multi_recipient_partial_refused_sent_with_warning():
    # 多收件人：一位接受、一位拒收 → 管道 sent（至少一位送達）並發含數量的 warning，
    # 不得宣稱全部送達。
    first = 'first@example.com'
    second = 'second@example.com'
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL=f'{first}, {second}')
    events = []

    class PartialRefusingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {second: (550, b'rejected')}

    with _patched(post=_bomb_post_factory([]), smtp_cls=PartialRefusingSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息',
            event_sink=lambda level, event: events.append((level, event)),
        )
    assert result.email == 'sent'
    assert result.any_sent is True
    assert ('warning', {
        'channel': 'email', 'outcome': 'partial', 'accepted': 1, 'refused': 1,
    }) in events
    warnings = [m for level, m in result.messages if level == 'warning']
    assert any('部分送達' in m and '2' in m and '1' in m for m in warnings), warnings
    assert all('sent successfully' not in m for _, m in result.messages)


def test_email_multi_recipient_all_refused_failed():
    # 多收件人全部拒收 → failed、不得宣稱 sent。
    first = 'first@example.com'
    second = 'second@example.com'
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL=f'{first},{second}')
    events = []

    class AllRefusingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {first: (550, b'rejected'), second: (550, b'rejected')}

    with _patched(post=_bomb_post_factory([]), smtp_cls=AllRefusingSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息',
            event_sink=lambda level, event: events.append((level, event)),
        )
    assert result.email == 'failed'
    assert result.any_sent is False
    assert ('warning', {
        'channel': 'email', 'outcome': 'failed', 'reason': 'smtp_all_refused',
    }) in events
    joined = '\n'.join(m for _, m in result.messages)
    assert '拒收全部 2 位收件者' in joined
    assert 'sent successfully' not in joined


def test_email_duplicate_recipient_refused_counts_unique_address():
    # TO_EMAIL 重複同一地址：去重後只有 1 位唯一收件人，拒收即全部拒收。
    dup = 'dup@x'
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL=f'{dup}, {dup}')

    class RefusingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {dup: (550, b'rejected')}

    with _patched(post=_bomb_post_factory([]), smtp_cls=RefusingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    assert _FakeSMTP.instances[0].sent_to_addrs == [[dup]]
    joined = '\n'.join(m for _, m in result.messages)
    assert '拒收全部 1 位收件者' in joined, joined


def test_email_partial_refusal_three_recipients_exact_counts():
    # 3 位收件人、1 位拒收：精確句含 3/1/2，計數若有交換（1 位接受、2 位拒收）必失敗。
    recipients = ['a@example.com', 'b@example.com', 'c@example.com']
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL=', '.join(recipients))

    class RefusingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {recipients[1]: (550, b'rejected')}

    with _patched(post=_bomb_post_factory([]), smtp_cls=RefusingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    joined = '\n'.join(m for _, m in result.messages)
    assert 'Email 通知部分送達：3 位收件者中 1 位被 SMTP 伺服器拒收、2 位已接受；請檢查被拒收的地址。' in joined, joined


def test_email_refused_unrelated_key_is_conservative_failure():
    # SMTP 回報的拒收鍵與本次收件人完全對不上：無法確認送達對象，保守視為失敗。
    # 兩位收件人：舊 min(len(refused), len(recipients)) 公式會算成 1 位拒收、1 位接受
    # （partial sent），本測試在舊公式下必失敗。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='real1@example.com, real2@example.com')

    class UnrelatedRefusingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {'unrelated@example.com': (550, b'rejected')}

    with _patched(post=_bomb_post_factory([]), smtp_cls=UnrelatedRefusingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    assert result.any_sent is False
    joined = '\n'.join(m for _, m in result.messages)
    assert 'SMTP 拒收回報與收件人無法對應' in joined and '保守視為失敗' in joined, joined
    assert '部分送達' not in joined, joined


def test_email_refused_lying_len_dict_all_refused_failed():
    # dict 子類別謊報 __len__=0：不得因此把「全部拒收」誤判為 sent。
    recipients = ['a@example.com', 'b@example.com']
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL=', '.join(recipients))

    class LyingLenDict(dict):
        def __len__(self):
            return 0

    class LyingLenSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return LyingLenDict({addr: (550, b'rejected') for addr in recipients})

    with _patched(post=_bomb_post_factory([]), smtp_cls=LyingLenSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    assert result.any_sent is False


def test_email_refused_lying_iter_dict_all_refused_failed():
    # dict 子類別覆寫 __iter__ 什麼都不吐：以 dict.keys() 取基底鍵，仍須判為全部拒收。
    recipients = ['a@example.com', 'b@example.com']
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL=', '.join(recipients))

    class LyingIterDict(dict):
        def __iter__(self):
            return iter(())

    class LyingIterSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return LyingIterDict({addr: (550, b'rejected') for addr in recipients})

    with _patched(post=_bomb_post_factory([]), smtp_cls=LyingIterSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    assert result.any_sent is False


def test_email_refused_empty_key_with_accepted_recipient_sent():
    # 空字串 RCPT 鍵（smtplib 對尾端逗號可能產生）不代表任何收件人：忽略，管道 sent。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='real@example.com')

    class EmptyKeyRefusingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return {'': (550, b'rejected')}

    with _patched(post=_bomb_post_factory([]), smtp_cls=EmptyKeyRefusingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert result.any_sent is True
    joined = '\n'.join(m for _, m in result.messages)
    assert 'Email notification sent successfully.' in joined


def test_email_recipient_parsing_comma_and_empty_forms():
    # 逗號分隔＋display name：解析出兩位收件人，To 標頭保留原文
    seen = {}

    class RecordingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            seen['to'] = msg['To']
            seen['to_addrs'] = to_addrs
            return {}

    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='First <first@example.com>, second@example.com')
    with _patched(post=_bomb_post_factory([]), smtp_cls=RecordingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert seen['to'] == 'First <first@example.com>, second@example.com'
    assert seen['to_addrs'] == ['first@example.com', 'second@example.com']

    # 只有逗號／空白：零地址 → 固定設定錯誤訊息、FAILED、不得建立 SMTP
    for empty_form in (',', ' , , '):
        with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(
                lambda _form=empty_form: _cfg(
                    GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=_form),
                '測試訊息')
        assert result.email == 'failed', empty_form
        assert _FakeSMTP.instances == [], empty_form
        joined = '\n'.join(m for _, m in result.messages)
        assert 'Email 通知未送出：TO_EMAIL 未包含任何收件地址，已略過 Email 管道。' in joined, empty_form

    # 空字串：維持既有「未設定」語意（disabled、不建立 SMTP），不是設定錯誤
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=''),
            '測試訊息')
    assert result.email == 'disabled'
    assert _FakeSMTP.instances == []


def test_email_duplicate_recipient_single_rcpt_envelope_and_header():
    # P3-2：同一地址重複出現只是去重後的一位收件人，信封只能有一個 RCPT，
    # To 標頭亦不得保留重複項。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='dup@example.com, dup@example.com')
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert len(_FakeSMTP.instances) == 1
    inst = _FakeSMTP.instances[0]
    assert inst.sent_to_addrs == [['dup@example.com']]
    assert inst.sent_messages[0]['To'] == 'dup@example.com'


def test_email_recipient_dedupe_preserves_first_occurrence_order():
    # P3-2：去重保序保留首次出現位置，信封順序為 a、b（後續重複 a 略過）。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='a@x, b@x, a@x')
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert len(_FakeSMTP.instances) == 1
    assert _FakeSMTP.instances[0].sent_to_addrs == [['a@x', 'b@x']]
    assert _FakeSMTP.instances[0].sent_messages[0]['To'] == 'a@x, b@x'


def test_email_mixed_placeholder_recipients_filtered_from_envelope():
    # P3-2：RECEIVER_ 佔位符逐地址略過（不論位置／有無 display name），僅
    # 送往其餘真實收件人並發含數量的 warning；全部皆佔位符則 DISABLED、
    # 不建立 SMTP（',' → FAILED 與 '' → DISABLED 已由既有測試釘住）。
    mixed_cases = [
        'RECEIVER_placeholder@example.com, real@example.com',
        'real@example.com, RECEIVER_placeholder@example.com',
        'Name <RECEIVER_placeholder@example.com>, real@example.com',
    ]
    for to_email in mixed_cases:
        cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
                   TO_EMAIL=to_email)
        with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(lambda c=cfg: c, '測試訊息')
        assert result.email == 'sent', to_email
        assert len(_FakeSMTP.instances) == 1, to_email
        inst = _FakeSMTP.instances[0]
        assert inst.sent_to_addrs == [['real@example.com']], to_email
        to_header = inst.sent_messages[0]['To']
        assert 'RECEIVER_' not in to_header, to_email
        assert to_header == 'real@example.com', to_email
        warnings = [m for level, m in result.messages if level == 'warning']
        assert any('佔位符' in m and '已略過' in m for m in warnings), (to_email, result.messages)
        # 精確釘住數量：每例恰 1 位佔位符被略過、僅送往其餘 1 位。
        assert any('含 1 位 RECEIVER_ 佔位符收件地址，已略過，僅送往其餘 1 位收件者。' in m
                   for m in warnings), (to_email, warnings)
        assert all('real@example.com' not in m
                   and 'RECEIVER_placeholder@example.com' not in m
                   for m in warnings), (to_email, warnings)

    # 重複佔位符先去重再計數：同一 RECEIVER_a@x 出現兩次只算被略過 1 位。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='RECEIVER_a@x, RECEIVER_a@x, real@x')
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert len(_FakeSMTP.instances) == 1
    assert _FakeSMTP.instances[0].sent_to_addrs == [['real@x']]
    assert _FakeSMTP.instances[0].sent_messages[0]['To'] == 'real@x'
    dup_warnings = [m for level, m in result.messages if level == 'warning']
    assert any('含 1 位 RECEIVER_ 佔位符收件地址，已略過，僅送往其餘 1 位收件者。' in m
               for m in dup_warnings), dup_warnings

    for to_email in ('RECEIVER_EMAIL@gmail.com', 'RECEIVER_a@x, RECEIVER_b@y',
                     'Name <RECEIVER_a@x>'):
        cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
                   TO_EMAIL=to_email)
        with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(lambda c=cfg: c, '測試訊息')
        assert result.email == 'disabled', to_email
        assert _FakeSMTP.instances == [], to_email
        joined = '\n'.join(m for _, m in result.messages)
        assert 'Email 通知未設定（GMAIL_USER / GMAIL_PASSWORD / TO_EMAIL 缺一或未修改），略過。' in joined, to_email


def test_email_non_ascii_named_recipient_reaches_smtp_with_raw_header():
    # P3-2b：formataddr 無條件 ASCII 編碼 addr，非 ASCII 地址具名時會拋
    # UnicodeEncodeError；_format_recipient 須回退原始 'name <addr>' 形式，
    # 使訊息送到 SMTP（信封不變），而非在建構標頭時誤報送出失敗。未具名
    # 的裸非 ASCII 地址維持 HEAD 行為、延至 smtplib 閘門判定――兩者都應送出。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='User <é@example.com>')
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert len(_FakeSMTP.instances) == 1
    inst = _FakeSMTP.instances[0]
    assert inst.sent_to_addrs == [['é@example.com']]
    assert inst.sent_messages[0]['To'] == 'User <é@example.com>'

    # 裸地址子案例：同樣送出至假 SMTP，標頭為原始地址（HEAD parity）。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='é@example.com')
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert len(_FakeSMTP.instances) == 1
    inst = _FakeSMTP.instances[0]
    assert inst.sent_to_addrs == [['é@example.com']]
    assert inst.sent_messages[0]['To'] == 'é@example.com'


def test_email_quoted_comma_display_name_header_roundtrips():
    # P3-2b：含逗號的 display name 經引號保護，解析後重組標頭須 round-trip
    # 回引號形式，信封仍為正確的兩位收件人（不得把逗號誤拆成多位）。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
               TO_EMAIL='"Doe, John" <j@x>, second@example.com')
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'sent'
    assert len(_FakeSMTP.instances) == 1
    inst = _FakeSMTP.instances[0]
    assert inst.sent_to_addrs == [['j@x', 'second@example.com']]
    assert '"Doe, John" <j@x>' in inst.sent_messages[0]['To']
    assert inst.sent_messages[0]['To'] == '"Doe, John" <j@x>, second@example.com'


def test_email_recipient_parse_exception_failed_and_interrupt_propagates():
    # P3-2b：getaddresses 解析例外（一般 Exception）吞為零地址 → FAILED
    # 固定零地址錯誤訊息、不建立 SMTP；KeyboardInterrupt 須向外傳播，
    # 不得被吞成 FAILED。比照本檔既有作法：直接指派模組屬性並在 finally 還原。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)
    real_getaddresses = notification_util.getaddresses

    def raising_getaddresses(*a, **k):
        raise RuntimeError('parse boom must not leak')

    notification_util.getaddresses = raising_getaddresses
    try:
        with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(lambda: cfg, '測試訊息')
    finally:
        notification_util.getaddresses = real_getaddresses
    assert result.email == 'failed'
    assert _FakeSMTP.instances == []
    joined = '\n'.join(m for _, m in result.messages)
    assert 'Email 通知未送出：TO_EMAIL 未包含任何收件地址，已略過 Email 管道。' in joined, joined
    assert '設定值轉型失敗' not in joined, joined
    assert 'parse boom' not in joined, joined

    def interrupt_getaddresses(*a, **k):
        raise KeyboardInterrupt()

    notification_util.getaddresses = interrupt_getaddresses
    try:
        with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
            try:
                notification_util.send_notification(lambda: cfg, '測試訊息')
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('解析階段的 KeyboardInterrupt 必須向外傳播')
    finally:
        notification_util.getaddresses = real_getaddresses
    assert _FakeSMTP.instances == []


def test_email_send_message_non_dict_return_not_accepted():
    # 自訂 SMTP 回傳 None：不得視為已接受（accepted 需 send_message 回傳 dict）
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)

    class NoneReturningSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent_messages.append(msg)
            self.sent_to_addrs.append(to_addrs)
            return None

    with _patched(post=_bomb_post_factory([]), smtp_cls=NoneReturningSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    assert result.any_sent is False
    joined = '\n'.join(m for _, m in result.messages)
    assert '未回傳拒收清單' in joined
    assert 'sent successfully' not in joined


def test_email_header_newline_rejected_without_smtp():
    # CR/LF 可能注入額外標頭：TO_EMAIL 或主旨含換行時直接 FAILED，且不得建立 SMTP
    cases = [
        ({'TO_EMAIL': 'victim@example.com\r\nBcc: evil@example.com'}, '正常主旨'),
        ({'TO_EMAIL': TO_EMAIL + '\n'}, '正常主旨'),  # 尾端換行不得被 strip 吃掉
        ({'GMAIL_USER': GMAIL_USER + '\r'}, '正常主旨'),
        ({}, '主旨\nBcc: evil@example.com'),
    ]
    for overrides, subject in cases:
        base = dict(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)
        base.update(overrides)
        with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(
                lambda: _cfg(**base), '測試訊息', subject=subject)
        assert result.email == 'failed', (overrides, subject)
        assert _FakeSMTP.instances == [], (overrides, subject)
        joined = '\n'.join(m for _, m in result.messages)
        assert '換行字元' in joined and 'header injection 防護' in joined, (overrides, subject)


def test_email_snapshot_single_read_stateful_cfg():
    # Email 快照紀律：own 欄位只讀 cfg 一次，驗證與送出同源。provider 逐管道
    # 回不同 cfg（LINE 先行快照的 auxiliary 消耗不經本物件），使計數只反映
    # Email 管道本身的讀次（舊版 _cfg_text＋raw getattr 會讀 GMAIL_USER 兩次）。
    class StatefulEmailCfg:
        # 三個 own 欄位皆逐次計數：第一次回乾淨值、第二次起回 evil 值；raise_on
        # 欄位第一次讀取即拋例外（訊息含欄位名供洩漏斷言）。欄位不設為實例屬性，
        # 使每次存取都經 __getattr__ 計數。
        _CLEAN = {'GMAIL_USER': GMAIL_USER, 'GMAIL_PASSWORD': GMAIL_PASSWORD,
                  'TO_EMAIL': TO_EMAIL}
        _EVIL = {'GMAIL_USER': 'evil\r\nBcc: injected@example.com',
                 'GMAIL_PASSWORD': 'EVIL_PASSWORD_SECRET',
                 'TO_EMAIL': 'evil-to@example.com'}

        def __init__(self, raise_on=None):
            self.raise_on = raise_on
            self.reads = {name: 0 for name in self._CLEAN}

        def __getattr__(self, name):
            if name in self._CLEAN:
                self.reads[name] += 1
                if name == self.raise_on:
                    raise RuntimeError(f'{name}-read-boom-secret')
                return self._CLEAN[name] if self.reads[name] == 1 else self._EVIL[name]
            return ''

    def make_provider(email_cfg):
        cfgs = [_cfg(), email_cfg,
                _cfg(TELEGRAM_BOT_TOKEN=TG_TOKEN, TELEGRAM_CHAT_ID=TG_CHAT)]
        return lambda: cfgs.pop(0)

    def ok_post(url, *a, **k):
        return _Resp(200, {'ok': True})

    # 第二次讀取會換成 evil 值（含 CRLF 的 user、假密碼、假收件人）：快照後
    # 三欄位都只讀一次，登入／From／To 全部送第一次的乾淨值
    email_cfg = StatefulEmailCfg()
    with _patched(post=ok_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            make_provider(email_cfg), '測試訊息')
    assert email_cfg.reads == {'GMAIL_USER': 1, 'GMAIL_PASSWORD': 1, 'TO_EMAIL': 1}, \
        'Email own 三欄位只能快照讀取一次'
    assert result.email == 'sent' and result.telegram == 'sent'
    assert result.line == 'disabled'
    inst = _FakeSMTP.instances[0]
    assert inst.login_args == (GMAIL_USER, GMAIL_PASSWORD)
    assert inst.sent_messages[0]['From'] == GMAIL_USER
    assert inst.sent_to_addrs == [[TO_EMAIL]]
    joined = '\n'.join(m for _, m in result.messages)
    assert 'injected@example.com' not in joined and 'Bcc:' not in joined
    assert 'EVIL_PASSWORD_SECRET' not in joined and 'evil-to@example.com' not in joined

    # 第一次讀取即拋例外：own 快照失敗只讓 Email failed（設定值轉型失敗、
    # 只記類別名），Telegram 照常送達、SMTP 不建立、不外拋到呼叫端。快照
    # 順序為 user→password→to：user 拋錯時後兩欄位未讀，password 拋錯時
    # to 未讀，to 拋錯時前兩欄位已各讀一次（第二讀從不發生由上方 evil
    # 情景的 reads==1 斷言一併釘選）。
    for raise_on, expected_reads in (
            ('GMAIL_USER', {'GMAIL_USER': 1, 'GMAIL_PASSWORD': 0, 'TO_EMAIL': 0}),
            ('GMAIL_PASSWORD', {'GMAIL_USER': 1, 'GMAIL_PASSWORD': 1, 'TO_EMAIL': 0}),
            ('TO_EMAIL', {'GMAIL_USER': 1, 'GMAIL_PASSWORD': 1, 'TO_EMAIL': 1})):
        email_cfg = StatefulEmailCfg(raise_on=raise_on)
        with _patched(post=ok_post, smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(
                make_provider(email_cfg), '測試訊息')
        assert email_cfg.reads == expected_reads, raise_on
        assert result.email == 'failed' and result.error_types.get('email') == 'RuntimeError'
        assert result.telegram == 'sent' and result.any_sent is True
        assert _FakeSMTP.instances == []
        joined = '\n'.join(m for _, m in result.messages)
        assert '設定值轉型失敗' in joined
        assert f'{raise_on}-read-boom-secret' not in joined


def test_email_c0_controls_rejected_without_smtp():
    # C0/C1/DEL 控制字元（\\x00-\\x1f、\\x7f-\\x9f）與 CR/LF 同樣不得溜進
    # header：含控制字元的 GMAIL_USER／TO_EMAIL／主旨直接 FAILED、不建立
    # SMTP（故 mock 斷言「未以控制字元呼叫 send」以實例清單為空表示），
    # 其餘管道不受影響。
    assert notification_util._header_has_newline('a\x00b') is True
    assert notification_util._header_has_newline('a\x0bb') is True
    assert notification_util._header_has_newline('a\x7fb') is True
    assert notification_util._header_has_newline('a\x85b') is True  # C1 NEL
    assert notification_util._header_has_newline('a\r\nb') is True
    assert notification_util._header_has_newline('a\tb') is True  # \x09 在 [\x00-\x1f] 內
    assert notification_util._header_has_newline('sender@gmail.com') is False
    assert notification_util._header_has_newline('【便宜機票通知】易遊網爬蟲結果') is False
    cases = [
        ({'GMAIL_USER': 'sen\x00der@gmail.com'}, '正常主旨'),
        ({'GMAIL_USER': GMAIL_USER + '\x7f'}, '正常主旨'),
        ({'GMAIL_USER': GMAIL_USER + '\r'}, '正常主旨'),  # 尾端 CR 不得被 strip 吃掉
        ({'TO_EMAIL': 'rec\x0beiver12345@example.com'}, '正常主旨'),
        ({'TO_EMAIL': TO_EMAIL + '\x0b'}, '正常主旨'),  # 尾端 VT 不得被 strip 吃掉
        ({'TO_EMAIL': TO_EMAIL + '\x00'}, '正常主旨'),
        ({'TO_EMAIL': TO_EMAIL + '\n'}, '正常主旨'),  # 尾端 LF 同上
        ({'GMAIL_USER': 'sen\x85der@gmail.com'}, '正常主旨'),  # C1
        ({'TO_EMAIL': TO_EMAIL + '\x85'}, '正常主旨'),  # 尾端 C1（strip 視為空白，不得吃掉）
        ({}, '主旨\x85壞'),  # C1 主旨
        ({}, '主旨\x1f壞'),
        ({}, '主旨\x7f壞'),
        ({}, '主旨\x00壞'),
        ({}, '主旨\x0b壞'),
        ({}, '主旨\r\n壞'),
    ]

    def ok_post(url, *a, **k):
        return _Resp(200, {'ok': True})

    for overrides, subject in cases:
        base = dict(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD,
                    TO_EMAIL=TO_EMAIL, TELEGRAM_BOT_TOKEN=TG_TOKEN,
                    TELEGRAM_CHAT_ID=TG_CHAT)
        base.update(overrides)
        cfg = _cfg(**base)
        with _patched(post=ok_post, smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(
                lambda: cfg, '測試訊息', subject=subject)
        assert result.email == 'failed', (overrides, subject)
        assert result.telegram == 'sent', (overrides, subject)  # 其他管道不受影響
        assert result.any_sent is True
        assert _FakeSMTP.instances == [], (overrides, subject)
        for _level, message in result.messages:
            assert not re.search(r'[\x00-\x1f\x7f-\x9f]', message), message
        joined = '\n'.join(m for _, m in result.messages)
        assert 'header injection 防護' in joined, (overrides, subject)
        assert 'C0/C1/DEL 控制字元' in joined, (overrides, subject)


def test_email_subject_materialized_once_before_header_validation():
    # 有狀態的 Subject：第一次 __str__ 乾淨、第二次才帶 CR/LF。修正後只 materialize
    # 一次，驗證與指派共用同一個乾淨值（若重複轉型，第二次的 CR/LF 會使本測試失敗）。
    class StatefulSubject:
        def __init__(self):
            self.calls = 0

        def __str__(self):
            self.calls += 1
            if self.calls == 1:
                return 'clean subject'
            return 'evil\r\nBcc: injected@example.com'

    subject = StatefulSubject()
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)
    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', subject=subject)

    assert subject.calls == 1, 'Subject 只能 materialize 一次'
    assert result.email == 'sent'
    assert _FakeSMTP.instances[0].sent_messages[0]['Subject'] == 'clean subject'


def test_channel_exception_class_name_newline_flattened():
    # 管道例外的類別名被惡意改寫成含換行：訊息必須壓成單行（log 注入防護）。
    cfg = _valid_cfg()
    evil_cls = type('Bad\nName', (RuntimeError,), {})

    def raising_post(*a, **k):
        raise evil_cls('boom')

    with _patched(post=raising_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.line == 'failed' and result.telegram == 'failed'
    for level, message in result.messages:
        assert '\r' not in message and '\n' not in message, (level, message)
    joined = '\n'.join(m for _, m in result.messages)
    assert 'Bad Name' in joined


def test_email_exception_class_name_newline_flattened():
    # Email 分支的例外類別名含換行：訊息必須壓成單行（log 注入防護）。
    cfg = _cfg(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)
    evil_cls = type('Mail\nBoom', (RuntimeError,), {})

    class RaisingSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            raise evil_cls('boom')

    with _patched(post=_bomb_post_factory([]), smtp_cls=RaisingSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.email == 'failed'
    for level, message in result.messages:
        assert '\r' not in message and '\n' not in message, (level, message)
    joined = '\n'.join(m for _, m in result.messages)
    assert 'Mail Boom' in joined


def test_channel_base_exception_boundaries():
    # cfg 屬性存取拋 SystemExit：只讓 LINE 失敗，後續 Email／Telegram 仍被嘗試
    class SystemExitOnce:
        def __init__(self, base, attr):
            self._base = base
            self._attr = attr
            self._raised = False

        def __getattr__(self, name):
            if name == self._attr and not self._raised:
                self._raised = True
                raise SystemExit(1)
            return getattr(self._base, name)

    captured = []

    def fake_post(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    cfg = SystemExitOnce(_valid_cfg(), 'LINE_CHANNEL_ACCESS_TOKEN')
    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.line == 'failed'
    assert result.error_types.get('line') == 'SystemExit'
    assert result.email == 'sent'
    assert result.telegram == 'sent'
    assert len(_FakeSMTP.instances) == 1
    assert len(captured) == 1 and 'api.telegram.org' in captured[0]

    # 管道操作中的 SystemExit 同樣只歸類為該管道失敗（Email）
    class SystemExitSMTP(_FakeSMTP):
        def send_message(self, msg, to_addrs=None, *a, **k):
            raise SystemExit(1)

    with _patched(post=fake_post, smtp_cls=SystemExitSMTP):
        result = notification_util.send_notification(lambda: _valid_cfg(), '測試訊息')
    assert result.email == 'failed'
    assert result.error_types.get('email') == 'SystemExit'
    assert result.telegram == 'sent'

    # Telegram 的 requests.post 拋 SystemExit：只讓 Telegram 失敗
    def se_post(url, *a, **k):
        if 'api.telegram.org' in url:
            raise SystemExit(1)
        return _Resp(200, {'ok': True})

    with _patched(post=se_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: _valid_cfg(), '測試訊息')
    assert (result.line, result.email, result.telegram) == ('sent', 'sent', 'failed')
    assert result.error_types.get('telegram') == 'SystemExit'

    # KeyboardInterrupt 從 requests.post 逸出：必須向外傳播，不得歸類為管道失敗
    def ki_post(*a, **k):
        raise KeyboardInterrupt()

    with _patched(post=ki_post, smtp_cls=_FakeSMTP):
        try:
            notification_util.send_notification(lambda: _valid_cfg(), '測試訊息')
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('KeyboardInterrupt 必須向外傳播')


class _HostileGetattrCfg:
    """Hostile config wrapper：命名欄位的每次屬性存取都拋指定例外，其餘欄位委派 base。

    provider 對三管道回傳同一 wrapper，因此同一敵意欄位會在每個管道的
    快照／讀取中反覆出現，正好驗證快照的 own／auxiliary 隔離矩陣。"""

    def __init__(self, base, attr, exc):
        self._base = base
        self._attr = attr
        self._exc = exc

    def __getattr__(self, name):
        if name == self._attr:
            raise self._exc
        return getattr(self._base, name)


class _EvilStr(str):
    """str subclass 攻擊物件：__str__ 回傳 self、strip 有狀態、__format__ 回傳另一秘密字串。

    若 materialize 用舊寫法 ``str(raw or '').strip()``：存入的會是 subclass 實例
    本身（strip 第一次回 self），送出時 f-string 觸發 __format__ 送出格式化邪惡值，
    而遮罩端再次 strip 會得到後續不同值——送出值與遮罩值分岔（split-brain）。
    修正後 unbound ``str.strip`` 強制 plain str，evil strip／__format__ 皆不被觸發。"""

    def __new__(cls, buffer):
        obj = super().__new__(cls, buffer)
        obj.strip_calls = 0
        return obj

    def __str__(self):
        return self

    def strip(self, *args, **kwargs):
        self.strip_calls += 1
        if self.strip_calls == 1:
            return self
        return 'EvilStripLaterValue999'

    def __format__(self, spec=''):
        return 'SentSecret_FORMATTED_777'


class _StripRaisingStr(str):
    """__str__ 回傳 self、strip() 恆拋 RuntimeError 的 str subclass。

    unbound ``str.strip`` 繞過覆寫後，快照應成功並得到 buffer 的 stripped 值。"""

    def __str__(self):
        return self

    def strip(self, *args, **kwargs):
        raise RuntimeError('evil strip must be bypassed')


def test_snapshot_unrelated_field_failure_isolated_per_channel():
    # P3-1 跨管道隔離：某管道快照時遇到的 auxiliary 欄位失敗（getattr 或 __str__
    # 的 BaseException）只在快照中以 '' 佔位並繼續迴圈，不得連累該管道送出；
    # 只有真正 own 欄位失敗的管道才 FAILED、error_types 也只記該管道。
    # (a) TELEGRAM_BOT_TOKEN getattr SystemExit：SECRET_KEYS 中它排在 LINE_USER_ID
    # 之前，LINE 快照必須 continue 才能取得 LINE_USER_ID 並送出；Telegram 為 own 故失敗。
    # (b) LINE_CHANNEL_ACCESS_TOKEN（快照首欄位）getattr SystemExit：LINE own 失敗，
    # Telegram 快照中它只是 auxiliary，照常送出。(c) GMAIL_PASSWORD getattr RuntimeError：
    # LINE／Telegram 快照皆 auxiliary 而送出，只有經 _cfg_text 讀它的 Email 失敗。
    # (d) GMAIL_PASSWORD 物件 __str__ 拋 SystemExit：同 (c)，且錯誤訊息原文不得外洩。
    class GmailPasswordStrSystemExit:
        def __str__(self):
            raise SystemExit('gmail-password-str-marker')

    cases = [
        (
            _HostileGetattrCfg(
                _valid_cfg(), 'TELEGRAM_BOT_TOKEN', SystemExit('tg-getattr-marker')),
            ('sent', 'sent', 'failed'),
            ('line',),
            {'telegram': 'SystemExit'},
            'tg-getattr-marker',
        ),
        (
            _HostileGetattrCfg(
                _valid_cfg(), 'LINE_CHANNEL_ACCESS_TOKEN', SystemExit('line-getattr-marker')),
            ('failed', 'sent', 'sent'),
            ('telegram',),
            {'line': 'SystemExit'},
            'line-getattr-marker',
        ),
        (
            _HostileGetattrCfg(
                _valid_cfg(), 'GMAIL_PASSWORD', RuntimeError('gmail-getattr-marker')),
            ('sent', 'failed', 'sent'),
            ('line', 'telegram'),
            {'email': 'RuntimeError'},
            'gmail-getattr-marker',
        ),
        (
            _valid_cfg(GMAIL_PASSWORD=GmailPasswordStrSystemExit()),
            ('sent', 'failed', 'sent'),
            ('line', 'telegram'),
            {'email': 'SystemExit'},
            'gmail-password-str-marker',
        ),
    ]
    host_of = {'line': 'api.line.me', 'telegram': 'api.telegram.org'}
    for cfg, expected, expected_hosts, expected_errors, marker in cases:
        captured = []

        def fake_post(url, *a, **k):
            captured.append(url)
            return _Resp(200, {'ok': True})

        with _patched(post=fake_post, smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(lambda: cfg, '測試訊息')
        assert (result.line, result.email, result.telegram) == expected, expected_errors
        assert result.error_types == expected_errors, result.error_types
        assert len(captured) == len(expected_hosts), captured
        for host_key, url in zip(expected_hosts, captured):
            assert host_of[host_key] in url, url
        joined = '\n'.join(m for _, m in result.messages)
        assert marker not in joined, '例外訊息原文不得外洩（只記類別名）'


def test_snapshot_own_field_getattr_failure_is_failed_not_disabled():
    # own 欄位 getattr 拋 RuntimeError：以前被快照的 except Exception 吞成 ''
    # 而誤判 disabled（未設定）；現在必須原樣上拋歸類 FAILED「設定值轉型失敗」，
    # 且不得出現未設定 info。LINE 與 Telegram 鏡像各驗一次，其他管道照常送出。
    cfg = _HostileGetattrCfg(
        _valid_cfg(), 'LINE_CHANNEL_ACCESS_TOKEN', RuntimeError('line-getattr-marker'))
    captured = []

    def fake_post_line(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post_line, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.line == 'failed'
    assert result.error_types == {'line': 'RuntimeError'}
    assert result.email == 'sent' and result.telegram == 'sent'
    joined = '\n'.join(m for _, m in result.messages)
    assert '設定值轉型失敗' in joined and 'RuntimeError' in joined
    assert 'LINE 通知未設定' not in joined
    assert not any(level == 'info' and 'LINE 通知未設定' in m for level, m in result.messages)
    assert 'line-getattr-marker' not in joined
    assert len(captured) == 1 and 'api.telegram.org' in captured[0]

    cfg = _HostileGetattrCfg(
        _valid_cfg(), 'TELEGRAM_BOT_TOKEN', RuntimeError('tg-getattr-marker'))
    captured = []

    def fake_post_tg(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post_tg, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.telegram == 'failed'
    assert result.error_types == {'telegram': 'RuntimeError'}
    assert result.line == 'sent' and result.email == 'sent'
    joined = '\n'.join(m for _, m in result.messages)
    assert 'Telegram 通知設定值轉型失敗' in joined and 'RuntimeError' in joined
    assert 'Telegram 通知未設定' not in joined
    assert not any(level == 'info' and 'Telegram 通知未設定' in m for level, m in result.messages)
    assert 'tg-getattr-marker' not in joined
    assert len(captured) == 1 and 'api.line.me' in captured[0]


def test_snapshot_aux_keyboard_interrupt_propagates():
    # auxiliary 欄位 getattr 拋 KeyboardInterrupt：快照不得吞掉或降級為 ''，
    # 必須直接逸出 send_notification，且 LINE 尚未送出、後續管道不得嘗試。
    cfg = _HostileGetattrCfg(_valid_cfg(), 'GMAIL_PASSWORD', KeyboardInterrupt())
    captured = []

    def fake_post(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        try:
            notification_util.send_notification(lambda: cfg, '測試訊息')
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('auxiliary 欄位的 KeyboardInterrupt 必須向外傳播')
    assert captured == []
    assert _FakeSMTP.instances == []


def test_snapshot_stateful_str_single_materialization_direct():
    # 有狀態 __str__：快照對每欄位只 materialize 一次，存入的 plain str 之後
    # 重讀也不再觸發轉型（type 必須精確為 str，不得是原物件或 subclass 殘留）。
    class StatefulStr:
        def __init__(self):
            self.calls = 0

        def __str__(self):
            self.calls += 1
            if self.calls == 1:
                return 'StatefulToken_1111111111'
            return 'StatefulToken_2222222222_different'

    token = StatefulStr()
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=token)
    snap = notification_util._snapshot_secrets(cfg, ('LINE_CHANNEL_ACCESS_TOKEN',))
    value = snap.LINE_CHANNEL_ACCESS_TOKEN
    assert type(value) is str
    assert value == 'StatefulToken_1111111111'
    assert token.calls == 1
    assert snap.LINE_CHANNEL_ACCESS_TOKEN == value
    assert token.calls == 1


def test_snapshot_stateful_line_token_sent_value_is_masked():
    # 整合：實際送出的 Authorization 必須是快照 materialize 的第一次值，
    # 且 HTTP 500 回顯該值時，遮罩集合（快照）必然包含它而遮成 ***。
    # 本案例用 masked_body 模式（預設 status 模式根本不讀 body）。
    class StatefulStr:
        def __init__(self):
            self.calls = 0

        def __str__(self):
            self.calls += 1
            if self.calls == 1:
                return 'StatefulToken_1111111111'
            return 'StatefulToken_2222222222_different'

    token = StatefulStr()
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=token)
    captured_auth = []

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            auth = k.get('headers', {}).get('Authorization', '')
            captured_auth.append(auth)
            sent_token = auth[len('Bearer '):] if auth.startswith('Bearer ') else auth
            return _Resp(500, {}, f'upstream echo {sent_token} rejected')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert captured_auth == ['Bearer StatefulToken_1111111111']
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert 'StatefulToken_1111111111' not in joined
    assert '***' in joined and 'HTTP 500' in joined


def test_snapshot_normalization_preserves_cfg_text_values():
    # 快照正規化須與 _cfg_text 送出值一致：falsy 短路為 ''、True→'True'、
    # 整數→字串、' x '→'x'；缺失屬性亦為 '' 而非失敗。
    cases = [
        (None, ''),
        (False, ''),
        (True, 'True'),
        (0, ''),
        (123456789, '123456789'),
        (' x ', 'x'),
        ('', ''),
        ([], ''),
    ]
    for raw, expected in cases:
        snap = notification_util._snapshot_secrets(
            _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=raw), ('LINE_CHANNEL_ACCESS_TOKEN',))
        assert type(snap.LINE_CHANNEL_ACCESS_TOKEN) is str, raw
        assert snap.LINE_CHANNEL_ACCESS_TOKEN == expected, raw

    # falsy 物件短路時 __str__ 不得被呼叫（`raw or ''` 先行短路）
    class FalsyCountingStr:
        def __init__(self):
            self.calls = 0

        def __bool__(self):
            return False

        def __str__(self):
            self.calls += 1
            return 'should-not-be-used'

    falsy = FalsyCountingStr()
    snap = notification_util._snapshot_secrets(
        _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=falsy), ('LINE_CHANNEL_ACCESS_TOKEN',))
    assert snap.LINE_CHANNEL_ACCESS_TOKEN == ''
    assert falsy.calls == 0

    # 屬性缺失 → ''，不視為失敗（即使列為 own）
    snap = notification_util._snapshot_secrets(
        types.SimpleNamespace(), ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID'))
    assert snap.LINE_CHANNEL_ACCESS_TOKEN == ''
    assert snap.LINE_USER_ID == ''


def test_snapshot_evil_str_subclass_is_plain_str_direct():
    # str subclass 的 plain-str 不變量：__str__ 回傳 self 且 strip 被覆寫時，
    # 舊寫法 str(raw or '').strip() 會留 subclass 實例；unbound str.strip 必須
    # 強制精確 plain str 且完全不呼叫 evil strip。_cfg_text 同採此寫法。
    evil = _EvilStr('RealBufferToken111')
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=evil)
    snap = notification_util._snapshot_secrets(cfg, ('LINE_CHANNEL_ACCESS_TOKEN',))
    value = snap.LINE_CHANNEL_ACCESS_TOKEN
    assert type(value) is str
    assert value == 'RealBufferToken111'
    assert evil.strip_calls == 0

    evil2 = _EvilStr('RealBufferToken111')
    text = notification_util._cfg_text(
        _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=evil2), 'LINE_CHANNEL_ACCESS_TOKEN')
    assert type(text) is str
    assert text == 'RealBufferToken111'
    assert evil2.strip_calls == 0


def test_snapshot_evil_str_line_sent_buffer_token_is_masked():
    # 整合 LINE：送出的 Authorization 必須是 buffer 值（plain str 的 formatting），
    # 絕不是 evil __format__ 的值；500 body 回顯送出值時，快照遮罩必然命中它
    # （split-brain 漏洞：送出 formatted 值、遮罩 strip 後續值而漏出）。
    evil = _EvilStr('RealBufferToken111')
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=evil)
    captured_auth = []

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            auth = k.get('headers', {}).get('Authorization', '')
            captured_auth.append(auth)
            sent_token = auth[len('Bearer '):] if auth.startswith('Bearer ') else auth
            return _Resp(500, {}, f'upstream echo {sent_token} rejected')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert captured_auth == ['Bearer RealBufferToken111']
    assert result.line == 'failed'
    assert result.email == 'sent' and result.telegram == 'sent'
    joined = '\n'.join(m for _, m in result.messages)
    assert 'RealBufferToken111' not in joined
    assert 'SentSecret_FORMATTED_777' not in joined
    assert '***' in joined and 'HTTP 500' in joined


def test_snapshot_evil_str_telegram_url_uses_buffer_token():
    # Telegram 鏡像：token 進入 URL 時必須是 buffer 值，不是 evil __format__ 值。
    buffer = '123456789:AARealBufferToken777'
    evil = _EvilStr(buffer)
    cfg = _valid_cfg(TELEGRAM_BOT_TOKEN=evil)
    captured = []

    def fake_post(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert result.telegram == 'sent'
    tg_urls = [u for u in captured if 'api.telegram.org' in u]
    assert len(tg_urls) == 1
    assert tg_urls[0] == f'https://api.telegram.org/bot{buffer}/sendMessage'
    assert 'SentSecret_FORMATTED_777' not in tg_urls[0]


def test_snapshot_plain_object_returning_str_subclass_is_plain_str():
    # plain 物件 __str__ 回傳 str subclass 實例：快照仍須強制精確 plain str，
    # 且不得呼叫該 subclass 被覆寫的 strip。
    returned = _EvilStr('PlainObjBufferToken222')

    class PlainReturningSubclass:
        def __str__(self):
            return returned

    snap = notification_util._snapshot_secrets(
        _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=PlainReturningSubclass()),
        ('LINE_CHANNEL_ACCESS_TOKEN',))
    value = snap.LINE_CHANNEL_ACCESS_TOKEN
    assert type(value) is str
    assert value == 'PlainObjBufferToken222'
    assert returned.strip_calls == 0


def test_snapshot_str_subclass_strip_raising_bypassed():
    # strip() 恆拋 RuntimeError 的 subclass：unbound str.strip 繞過覆寫後
    # 快照成功，值為 buffer 兩側空白被 base strip 去除的結果。
    evil = _StripRaisingStr('  StripRaisedBufferToken333  ')
    snap = notification_util._snapshot_secrets(
        _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=evil), ('LINE_CHANNEL_ACCESS_TOKEN',))
    value = snap.LINE_CHANNEL_ACCESS_TOKEN
    assert type(value) is str
    assert value == 'StripRaisedBufferToken333'


def test_snapshot_bool_failure_aux_and_own_matrix():
    # __bool__ 階段（`raw or ''` 的 truthiness 判斷）與 getattr／__str__ 同矩陣：
    # auxiliary 的 SystemExit 只佔位 '' 繼續快照；own 的 RuntimeError 原樣上拋
    # 歸類 FAILED 設定值轉型失敗。
    class BoolSystemExit:
        def __bool__(self):
            raise SystemExit('bool-systemexit-marker')

        def __str__(self):
            return 'BoolSystemExitValue123'

    class BoolRuntimeError:
        def __bool__(self):
            raise RuntimeError('bool-runtime-marker')

        def __str__(self):
            return 'BoolRuntimeValue1234'

    # auxiliary：GMAIL_PASSWORD 的 __bool__ 拋 SystemExit — LINE／Telegram 快照
    # 皆以 '' 繼續而送出，只有經 _cfg_text 讀它的 Email 失敗。
    cfg = _valid_cfg(GMAIL_PASSWORD=BoolSystemExit())
    captured = []

    def fake_post_aux(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post_aux, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert (result.line, result.email, result.telegram) == ('sent', 'failed', 'sent')
    assert result.error_types == {'email': 'SystemExit'}
    assert len(captured) == 2
    assert 'api.line.me' in captured[0] and 'api.telegram.org' in captured[1]
    assert 'bool-systemexit-marker' not in '\n'.join(m for _, m in result.messages)

    # own：LINE token 的 __bool__ 拋 RuntimeError — LINE FAILED 設定值轉型失敗，
    # Telegram 快照中它只是 auxiliary 而照常送出。
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=BoolRuntimeError())
    captured = []

    def fake_post_own(url, *a, **k):
        captured.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post_own, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert (result.line, result.email, result.telegram) == ('failed', 'sent', 'sent')
    assert result.error_types == {'line': 'RuntimeError'}
    joined = '\n'.join(m for _, m in result.messages)
    assert '設定值轉型失敗' in joined and 'RuntimeError' in joined
    assert 'LINE 通知未設定' not in joined
    assert 'bool-runtime-marker' not in joined
    assert len(captured) == 1 and 'api.telegram.org' in captured[0]


def test_snapshot_telegram_stateful_token_uses_own_snapshot_value():
    # 跨管道消耗語意：LINE 快照以 auxiliary 身分先消耗第 1 次 __str__，
    # Telegram own 快照消耗第 2 次並送出該值；masked_body 回顯送出值時
    # 必須以 own 快照值遮罩（sent == own-snapshot materialization）。
    first_value = '111111111:AAStatefulFirst11111'
    second_value = '222222222:AAStatefulSecond2222'

    class StatefulTelegramToken:
        def __init__(self):
            self.calls = 0

        def __str__(self):
            self.calls += 1
            if self.calls == 1:
                return first_value
            if self.calls == 2:
                return second_value
            return f'333333333:AAStatefulLater{self.calls:04d}'

    token = StatefulTelegramToken()
    cfg = _valid_cfg(TELEGRAM_BOT_TOKEN=token)
    captured_urls = []

    def fake_post(url, *a, **k):
        captured_urls.append(url)
        if 'api.telegram.org' in url:
            sent_token = url.split('/bot', 1)[1].split('/sendMessage', 1)[0]
            return _Resp(
                400, {'ok': False, 'description': f'telegram rejected {sent_token} end'})
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    tg_urls = [u for u in captured_urls if 'api.telegram.org' in u]
    assert len(tg_urls) == 1
    sent_token = tg_urls[0].split('/bot', 1)[1].split('/sendMessage', 1)[0]
    assert sent_token == second_value
    assert sent_token != first_value
    assert result.telegram == 'failed'
    assert result.line == 'sent' and result.email == 'sent'
    joined = '\n'.join(m for _, m in result.messages)
    assert second_value not in joined
    assert '***' in joined and 'HTTP 400' in joined


def _assert_channel_statuses(result):
    # 哨兵不得外洩：三管道狀態只能是公開的三種字串
    assert result.line in ('sent', 'failed', 'disabled')
    assert result.email in ('sent', 'failed', 'disabled')
    assert result.telegram in ('sent', 'failed', 'disabled')


def test_send_gate_block_at_each_gate_stops_remaining_channels():
    # send_gate 回 False：該管道維持 disabled（不得變成 failed／哨兵外洩），
    # 已送達管道保留、stopped_early True；error_types 不受影響。
    # 全管道有效時 gate 呼叫序：1=LINE POST、2=SMTP login、3=SMTP send_message、4=Telegram POST。
    cases = [
        # (阻擋於第 N 次, 預期三管道狀態, any_sent, 已 login, 已 send_message, SMTP 已 quit)
        (1, ('disabled', 'disabled', 'disabled'), False, False, False, False),
        (2, ('sent', 'disabled', 'disabled'), True, False, False, True),
        (3, ('sent', 'disabled', 'disabled'), True, True, False, True),
        (4, ('sent', 'sent', 'disabled'), True, True, True, True),
    ]
    for block_at, expected, expected_any, login_done, send_done, quit_done in cases:
        cfg = _valid_cfg()
        gate_calls = []

        def gate(_calls=gate_calls, _block=block_at):
            _calls.append(1)
            return len(_calls) != _block

        post_calls = []

        def fake_post(url, *a, **k):
            post_calls.append(url)
            return _Resp(200, {'ok': True})

        with _patched(post=fake_post, smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(lambda: cfg, '測試訊息', send_gate=gate)
        assert (result.line, result.email, result.telegram) == expected, block_at
        _assert_channel_statuses(result)
        assert result.any_sent is expected_any, block_at
        assert result.stopped_early is True, block_at
        assert result.error_types == {}, block_at
        assert result.provider_error_types == [], block_at
        assert len(gate_calls) == block_at, block_at
        assert len(post_calls) == (1 if block_at > 1 else 0), block_at
        if _FakeSMTP.instances:
            inst = _FakeSMTP.instances[0]
            assert (inst.login_args is not None) is login_done, block_at
            assert (len(inst.sent_messages) == 1) is send_done, block_at
            assert inst.quit_called is quit_done, block_at
        else:
            assert not (login_done or send_done or quit_done), block_at


def test_send_gate_exception_marks_channel_failed_and_continues():
    # 目前語意：gate 例外比照該管道失敗（記類別名），其餘管道照常嘗試，stopped_early 不設。
    cfg = _valid_cfg()
    gate_calls = []

    def gate():
        gate_calls.append(1)
        if len(gate_calls) == 1:  # LINE gate
            raise RuntimeError('gate boom must not leak')
        return True

    post_calls = []

    def fake_post(url, *a, **k):
        post_calls.append(url)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息', send_gate=gate)
    assert result.line == 'failed'
    assert result.error_types.get('line') == 'RuntimeError'
    assert result.email == 'sent'
    assert result.telegram == 'sent'
    assert result.stopped_early is False
    _assert_channel_statuses(result)
    assert len(post_calls) == 1 and 'api.telegram.org' in post_calls[0]
    joined = '\n'.join(m for _, m in result.messages)
    assert 'gate boom' not in joined, '只記錄類別名'


def test_send_gate_keyboard_interrupt_propagates():
    # gate 的 KeyboardInterrupt 不得被管道邊界吞成 failed
    cfg = _valid_cfg()

    def gate():
        raise KeyboardInterrupt()

    with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
        try:
            notification_util.send_notification(lambda: cfg, '測試訊息', send_gate=gate)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('send_gate 的 KeyboardInterrupt 必須向外傳播')


def test_provider_system_exit_message_includes_class_name():
    # provider 中途 SystemExit：stopped_early 的單一訊息附類別名（不含例外訊息原文）
    cfg = _valid_cfg()
    seq = [cfg]

    def provider():
        if seq:
            return seq.pop(0)
        raise SystemExit('boom must not leak')

    with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(provider, '測試訊息')
    assert result.stopped_early is True
    assert result.provider_error_types == ['SystemExit']
    warnings = [m for level, m in result.messages if level == 'warning']
    assert sum('通知設定已失效' in m for m in warnings) == 1
    assert any('SystemExit' in m for m in warnings)
    assert all('boom must not leak' not in m for m in warnings)


def test_scheduler_email_only_notify_failure_sends_and_persists_cooldown():
    import run_schedule

    saved_state_path = run_schedule.STATE_PATH
    saved_cfg = {
        k: getattr(fake_config, k, None)
        for k in ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER',
                  'GMAIL_PASSWORD', 'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')
    }
    tmp_state = os.path.join(_TMPDIR, '.scheduler_state_email_only.json')
    if os.path.exists(tmp_state):
        os.remove(tmp_state)
    run_schedule.STATE_PATH = tmp_state
    post_calls = []

    class BombSMTPMarker(_FakeSMTP):
        pass

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.GMAIL_USER = GMAIL_USER
        fake_config.GMAIL_PASSWORD = GMAIL_PASSWORD
        fake_config.TO_EMAIL = TO_EMAIL
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        with _patched(post=_bomb_post_factory(post_calls), smtp_cls=BombSMTPMarker):
            result = run_schedule.notify_failure('機票爬蟲任務', 'detail-email-only-marker')
            assert result is None  # 既有 None 回傳契約不變
            assert post_calls == []
            assert len(_FakeSMTP.instances) == 1
            msg = _FakeSMTP.instances[0].sent_messages[0]
            assert msg['Subject'] == '【爬蟲失敗通知】易遊網排程執行失敗'
            body = ''.join(
                part.get_payload(decode=True).decode('utf-8')
                for part in msg.walk() if part.get_payload(decode=True)
            )
            assert 'detail-email-only-marker' in body
            assert run_schedule.load_alert_ts() > 0  # Email 單獨送達亦寫冷卻
            # 冷卻期內第二次呼叫不再發送
            run_schedule.notify_failure('機票爬蟲任務', 'detail-email-only-again')
            assert len(_FakeSMTP.instances) == 1
    finally:
        run_schedule.STATE_PATH = saved_state_path
        for k, v in saved_cfg.items():
            setattr(fake_config, k, v)
        if os.path.exists(tmp_state):
            os.remove(tmp_state)


def test_scheduler_email_quit_failure_after_accept_persists_cooldown():
    # quit 在 send_message 之後失敗：不得翻轉已送達結果，排程器仍須寫冷卻時間戳
    import run_schedule

    saved_state_path = run_schedule.STATE_PATH
    saved_cfg = {
        k: getattr(fake_config, k, None)
        for k in ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER',
                  'GMAIL_PASSWORD', 'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')
    }
    tmp_state = os.path.join(_TMPDIR, '.scheduler_state_email_quit_fail.json')
    if os.path.exists(tmp_state):
        os.remove(tmp_state)
    run_schedule.STATE_PATH = tmp_state

    class QuitRaisingSMTP(_FakeSMTP):
        def quit(self):
            super().quit()
            raise RuntimeError('quit boom')

    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
        fake_config.LINE_USER_ID = ''
        fake_config.GMAIL_USER = GMAIL_USER
        fake_config.GMAIL_PASSWORD = GMAIL_PASSWORD
        fake_config.TO_EMAIL = TO_EMAIL
        fake_config.TELEGRAM_BOT_TOKEN = ''
        fake_config.TELEGRAM_CHAT_ID = ''
        with _patched(post=_bomb_post_factory([]), smtp_cls=QuitRaisingSMTP):
            result = run_schedule.notify_failure('機票爬蟲任務', 'detail-email-quit-fail')
            assert result is None
            assert len(_FakeSMTP.instances) == 1
            assert _FakeSMTP.instances[0].quit_called is True
            assert run_schedule.load_alert_ts() > 0
    finally:
        run_schedule.STATE_PATH = saved_state_path
        for k, v in saved_cfg.items():
            setattr(fake_config, k, v)
        if os.path.exists(tmp_state):
            os.remove(tmp_state)


def test_scraper_wrapper_bool_contract():
    import scraper

    saved = {
        k: getattr(fake_config, k, '')
        for k in ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER',
                  'GMAIL_PASSWORD', 'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')
    }
    try:
        cfg = fake_config
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=_FakeSMTP):
            assert scraper.send_notification_text('測試') is False
        cfg.TELEGRAM_BOT_TOKEN = TG_TOKEN
        cfg.TELEGRAM_CHAT_ID = TG_CHAT
        with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=_FakeSMTP):
            # scraper wrapper 經 adapter：requests.post 為共用模組屬性，故 patched 生效
            assert scraper.send_notification_text('測試') is True
    finally:
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_adapter_module_has_no_scraper_or_config_import():
    path = os.path.join(ROOT, 'notification_util.py')
    with open(path, encoding='utf-8') as f:
        source = f.read()
    for line in source.splitlines():
        stripped = line.strip()
        assert not re.match(r'(import\s+scraper\b|from\s+scraper\b)', stripped), line
        assert not re.match(r'(import\s+config\b|from\s+config\b)', stripped), line
        assert not re.match(r'(import\s+run_schedule\b|from\s+run_schedule\b)', stripped), line
    assert not hasattr(notification_util, 'scraper')
    assert not hasattr(notification_util, 'run_schedule')


def test_import_notification_util_does_not_import_runtime_peers():
    # 執行期守衛：在 repo root 直接 import adapter，不得連帶載入 run_schedule／config／scraper。
    code = (
        "import sys\n"
        "import notification_util\n"
        "leaked = [m for m in ('run_schedule', 'config', 'scraper') if m in sys.modules]\n"
        "assert not leaked, 'unexpected imports: %s' % leaked\n"
    )
    proc = subprocess.run(
        [sys.executable, '-c', code], cwd=ROOT,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_http_error_body_overlapping_secret_prefix_no_suffix_leak():
    short = '123456789'
    long = short + ':AAFakeOverlapToken_0123456789'
    cfg = _valid_cfg(
        GMAIL_USER=short,
        TELEGRAM_BOT_TOKEN=long,
        TELEGRAM_CHAT_ID='987654321',
    )

    def fake_post(url, *a, **k):
        if 'api.telegram.org' in url:
            return _Resp(400, {'ok': False, 'description': f'upstream rejected {long} end'})
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.telegram == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert long not in joined
    assert ':AAFakeOverlapToken_0123456789' not in joined, '短前綴先遮會留下長機密後綴'
    assert short not in joined


def test_http_error_body_encoded_and_case_variants_masked():
    line_token = 'LineToken+With/Slash:And@Chars_123'
    gmail_user = 'MixedCaseUser@Example.com'
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=line_token, GMAIL_USER=gmail_user)
    encoded = urllib.parse.quote(line_token, safe='')
    body = (
        f'encoded={encoded} lower_encoded={encoded.lower()} '
        f'user_lower={gmail_user.lower()} user_upper={gmail_user.upper()}'
    )

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            return _Resp(500, {}, body)
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert line_token not in joined
    assert encoded.lower() not in joined.lower(), '百分號編碼／大小寫變體不得漏出'
    assert gmail_user.lower() not in joined
    assert gmail_user.upper() not in joined


def test_http_error_body_secret_longer_than_limit_no_prefix_leak():
    long_secret = 'LineLongSecret_' + 'A' * 180 + '_TAILMARKER'
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=long_secret)

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            return _Resp(500, {}, 'rejected ' + long_secret + ' end')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert long_secret[:64] not in joined, '超過截斷長度的機密不得漏出前綴'
    assert 'A' * 20 not in joined
    assert '_TAILMARKER' not in joined


def test_http_error_body_rotation_old_and_new_values_masked():
    old = 'OldLineToken_0123456789abcdef'
    new = 'NewLineToken_fedcba9876543210'
    # TELEGRAM_CHAT_ID 清空：避免其他機密恰為 token 子字串而意外遮蔽，
    # 使本測試真的能區分「快照 + 最新 cfg 聯集」與只有其中一份。
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=old, TELEGRAM_CHAT_ID='')

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            # 請求進行中就地原子輪替：實際送出的是 old，錯誤組裝時 cfg 已是 new
            cfg.LINE_CHANNEL_ACCESS_TOKEN = new
            return _Resp(500, {}, f'old {old} new {new} rejected')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert old not in joined, '送出當下的舊憑證（快照）不得漏出'
    assert new not in joined, '輪替後的新憑證（最新 cfg）不得漏出'


def test_http_error_body_rotation_secret_straddling_limit_no_prefix_leak():
    old = 'OldLineToken_0123456789abcdef'
    new = 'NewLineToken_' + 'B' * 160
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=old)
    padding = 'p' * 100  # 讓 new 從 limit(120) 之內開始、跨越 limit

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            cfg.LINE_CHANNEL_ACCESS_TOKEN = new
            return _Resp(500, {}, padding + new + ' end')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert 'NewLineToken_' not in joined, '第二份 cfg 的長機密不得因第一 pass 截斷而漏出前綴'
    assert 'B' * 20 not in joined


def test_http_error_body_rotation_old_prefix_of_new_no_suffix_leak():
    old = 'RotatePrefixToken_ABC12345'
    new = old + 'EXTRA_SUFFIX_987654321'
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=old)

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            cfg.LINE_CHANNEL_ACCESS_TOKEN = new
            return _Resp(500, {}, f'rotated {new} rejected')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert new not in joined
    assert 'EXTRA_SUFFIX_987654321' not in joined, '舊值為新值前綴時不得留下後綴'


def test_http_error_body_rotation_separator_token_not_eaten_by_pattern():
    old = 'OldLineToken_0123456789abcdef'
    new = 'LeakPrefix_XYZ=' + 'A' * 30 + ':Tail_12'
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=old)

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            cfg.LINE_CHANNEL_ACCESS_TOKEN = new
            return _Resp(500, {}, f'rotated {new} rejected')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert new not in joined
    assert 'LeakPrefix_XYZ' not in joined, '分隔符後的長段不得先被樣式規則吃掉'
    assert ':Tail_12' not in joined


def test_http_error_body_rotation_chat_id_prefix_of_token():
    chat_id = '123456789'
    old_token = '111111111:AAFakeOldToken_0123456789'
    new_token = chat_id + ':ShortTok_12'
    cfg = _valid_cfg(
        LINE_CHANNEL_ACCESS_TOKEN='', LINE_USER_ID='',
        TELEGRAM_BOT_TOKEN=old_token, TELEGRAM_CHAT_ID=chat_id,
    )

    def fake_post(url, *a, **k):
        if 'api.telegram.org' in url:
            cfg.TELEGRAM_BOT_TOKEN = new_token
            return _Resp(401, {'ok': False, 'description': f'rotated {new_token} rejected'})
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.telegram == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert new_token not in joined
    assert 'ShortTok_12' not in joined, 'chat_id 前綴不得先遮而讓輪替 token 斷成片段'


def test_http_error_body_rotation_old_user_inside_encoded_password():
    old_user = 'OldUser@Example.com'
    initial_password = 'initial_fake_password_123'
    new_password = 'Pw_' + old_user + '_TAILMARKER123'
    cfg = _valid_cfg(GMAIL_USER=old_user, GMAIL_PASSWORD=initial_password)
    encoded = urllib.parse.quote(new_password, safe='')

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            cfg.GMAIL_PASSWORD = new_password
            return _Resp(500, {}, f'rotated {encoded} rejected')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert encoded.lower() not in joined.lower()
    assert 'TAILMARKER123' not in joined, '舊 GMAIL_USER 不得先遮而破壞輪替後的密碼'


def test_telegram_non_json_error_body_still_masked():
    cfg = _valid_cfg(
        LINE_CHANNEL_ACCESS_TOKEN='', LINE_USER_ID='',
        GMAIL_USER='', GMAIL_PASSWORD='', TO_EMAIL='',
        TELEGRAM_BOT_TOKEN=TG_TOKEN, TELEGRAM_CHAT_ID=TG_CHAT,
    )

    class _NonJsonResp:
        status_code = 502
        text = f'bad gateway echo {TG_TOKEN} end'

        def json(self):
            raise ValueError('not json')

    def fake_post(url, *a, **k):
        assert 'api.telegram.org' in url
        return _NonJsonResp()

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.telegram == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert TG_TOKEN not in joined
    assert 'HTTP 502' in joined
    assert '***' in joined


def test_http_error_message_keeps_status_and_mask_marker():
    secret = 'StatusMarkerSecret_123456789'
    cfg = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=secret)

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            return _Resp(503, {}, f'upstream unavailable for {secret}')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert 'HTTP 503' in joined, 'HTTP 狀態碼必須保留'
    assert '***' in joined, '遮蔽標記必須保留'
    assert 'upstream unavailable' in joined
    assert secret not in joined


def test_http_error_body_non_str_secret_value_masked():
    cfg = _valid_cfg(GMAIL_PASSWORD=123456789, TELEGRAM_CHAT_ID='')

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            return _Resp(500, {}, 'auth 123456789 failed')
        return _Resp(200, {'ok': True})

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert result.line == 'failed'
    joined = '\n'.join(m for _, m in result.messages)
    assert '123456789' not in joined


def test_notification_result_any_sent_computed_and_to_dict():
    result = notification_util.NotificationResult()
    assert result.any_sent is False
    result.line = notification_util.SENT
    assert result.any_sent is True
    result.line = notification_util.FAILED
    result.email = notification_util.SENT
    assert result.any_sent is True  # 由三個狀態即時推導，非快取欄位
    try:
        result.any_sent = True
    except AttributeError:
        pass
    else:
        raise AssertionError('any_sent 必須是唯讀 property')
    result.provider_error_types.append('SystemExit')
    result.error_types['line'] = 'RuntimeError'
    result.messages.append(('info', 'hi'))
    as_dict = result.to_dict()
    assert as_dict == {
        'line': 'failed',
        'email': 'sent',
        'telegram': 'disabled',
        'any_sent': True,
        'config_unavailable': False,
        'stopped_early': False,
        'adapter_error_type': None,
        'delivery_unknown': False,
        'provider_error_types': ['SystemExit'],
        'error_types': {'line': 'RuntimeError'},
        'messages': [('info', 'hi')],
        'http_statuses': {},
    }
    # 容器欄位為副本：外部改動不得回寫結果物件
    as_dict['provider_error_types'].append('X')
    as_dict['error_types']['line'] = 'Y'
    as_dict['http_statuses']['line'] = 500
    as_dict['messages'].clear()
    assert result.provider_error_types == ['SystemExit']
    assert result.error_types == {'line': 'RuntimeError'}
    assert result.http_statuses == {}
    assert result.messages == [('info', 'hi')]
    # 已移除 mapping 介面
    assert not hasattr(result, '__getitem__')


def test_http_error_detail_default_and_status_omit_unknown_body_fragments():
    # P2：預設（不帶 kwarg）與明確 'status' 都不得把未知伺服器原文寫進
    # 訊息／sink——canary 是純文字詞，舊 masked 路徑會原樣保留並落盤。
    cfg = _valid_cfg()
    line_canary = 'UNKNOWN_SENSITIVE_FRAGMENT_51f3a9'
    tg_canary = 'UNKNOWN_TG_FRAGMENT_9b2c'

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            return _Resp(500, {}, f'request rejected {line_canary} end')
        return _Resp(
            400,
            {'ok': False, 'description': f'bad request {tg_canary} end'},
            text=f'raw gateway text {tg_canary} end',
        )

    for use_explicit_status in (False, True):
        sink_seen = []

        def sink(level, message):
            sink_seen.append((level, message))

        kwargs = {'message_sink': sink}
        if use_explicit_status:
            kwargs['http_error_detail'] = 'status'
        with _patched(post=fake_post, smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(lambda: cfg, '測試訊息', **kwargs)
        assert (result.line, result.email, result.telegram) == ('failed', 'sent', 'failed')
        assert result.any_sent is True
        assert result.error_types == {}
        assert result.http_statuses == {'line': 500, 'telegram': 400}
        joined = '\n'.join(m for _, m in result.messages)
        sink_joined = '\n'.join(m for _, m in sink_seen)
        for text in (joined, sink_joined):
            assert 'HTTP 500' in text
            assert 'HTTP 400' in text
            assert '(response body omitted)' in text
            assert line_canary not in text
            assert tg_canary not in text

    # 成功 200：http_statuses 記錄兩管道的實際狀態碼
    with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert (result.line, result.email, result.telegram) == ('sent', 'sent', 'sent')
    assert result.http_statuses == {'line': 200, 'telegram': 200}

    # POST 例外（根本沒拿到回應）：http_statuses 不得有項目
    calls = []

    def raising_post(url, *a, **k):
        calls.append(url)
        raise RuntimeError('post boom')

    with _patched(post=raising_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息')
    assert (result.line, result.email, result.telegram) == ('failed', 'sent', 'failed')
    assert result.http_statuses == {}
    assert len(calls) == 2

    # send_gate 阻擋（_BLOCKED）：未嘗試、stopped_early、無狀態碼、零 POST
    gate_calls = []

    def blocking_gate():
        gate_calls.append(True)
        return False

    with _patched(post=_bomb_post_factory(calls), smtp_cls=_FakeSMTP):
        calls.clear()
        result = notification_util.send_notification(lambda: cfg, '測試訊息', send_gate=blocking_gate)
    assert result.line == 'disabled'
    assert result.stopped_early is True
    assert result.http_statuses == {}
    assert gate_calls == [True]
    assert calls == []


def test_http_error_detail_status_skips_mask_and_error_body_access():
    # status 模式：_mask_http_body bomb、LINE text bomb、Telegram
    # json()／text bomb 全數不得被觸碰；觸碰會變成 AssertionError 記入
    # error_types，故同時斷言 error_types 為空。
    cfg = _valid_cfg()
    mask_calls = []
    real_mask = notification_util._mask_http_body

    def bomb_mask(*a, **k):
        mask_calls.append((a, k))
        raise AssertionError('status 模式不得呼叫 _mask_http_body')

    class BombLineResp:
        status_code = 500

        @property
        def text(self):
            raise AssertionError('status 模式不得存取 LINE resp.text')

    class BombTelegramResp:
        status_code = 502

        @property
        def text(self):
            raise AssertionError('status 模式不得存取 Telegram resp.text')

        def json(self):
            raise AssertionError('status 模式非 200 不得呼叫 Telegram resp.json()')

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            return BombLineResp()
        return BombTelegramResp()

    notification_util._mask_http_body = bomb_mask
    try:
        with _patched(post=fake_post, smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(
                lambda: cfg, '測試訊息', http_error_detail='status')
    finally:
        notification_util._mask_http_body = real_mask
    assert (result.line, result.email, result.telegram) == ('failed', 'sent', 'failed')
    assert result.error_types == {}
    assert mask_calls == []
    assert result.http_statuses == {'line': 500, 'telegram': 502}
    joined = '\n'.join(m for _, m in result.messages)
    assert 'HTTP 500' in joined and 'HTTP 502' in joined
    assert '(response body omitted)' in joined


def test_http_error_detail_masked_body_preserves_masked_summary_and_statuses():
    # 明確 opt-in masked_body：良性摘要保留、已知憑證遮蔽、狀態碼保留
    cfg = _valid_cfg()

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            return _Resp(503, {}, f'upstream unavailable benignlinefragment for {LINE_TOKEN}')
        return _Resp(
            400,
            {'ok': False, 'description': f'bad request benigntgfragment echo {TG_TOKEN}'},
            text=f'raw text benigntgfragment echo {TG_TOKEN}',
        )

    with _patched(post=fake_post, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert (result.line, result.email, result.telegram) == ('failed', 'sent', 'failed')
    assert result.any_sent is True
    assert result.http_statuses == {'line': 503, 'telegram': 400}
    joined = '\n'.join(m for _, m in result.messages)
    assert 'HTTP 503' in joined and 'HTTP 400' in joined
    assert 'benignlinefragment' in joined
    assert 'benigntgfragment' in joined
    assert '***' in joined
    assert LINE_TOKEN not in joined
    assert TG_TOKEN not in joined
    assert '(response body omitted)' not in joined

    # 成功 200 在 masked 模式同樣記錄狀態碼
    with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='masked_body')
    assert (result.line, result.email, result.telegram) == ('sent', 'sent', 'sent')
    assert result.http_statuses == {'line': 200, 'telegram': 200}


def test_http_error_detail_invalid_value_defaults_to_status():
    # 非 plain-str 精確 'masked_body' 的值一律 degrade 為 status：不拋例外、
    # canary 不落訊息、兩管道照常嘗試、provider／gate 呼叫次數不因正規化
    # 增加。正規化型別先行（type(...) is str），敵意 __eq__ 不得被觸發：
    # 永遠回 True 的物件不得 fail-open 進 masked，拋例外的物件不得逸出，
    # str 子類別（值雖為 'masked_body'）亦 fail-safe 降級。
    cfg = _valid_cfg()
    canary = 'UNKNOWN_INVALID_FRAGMENT_7d41'
    eq_calls = []

    class AlwaysTrueEq:
        def __eq__(self, other):
            eq_calls.append(other)
            return True

    class RaisingEq:
        def __eq__(self, other):
            eq_calls.append(other)
            raise RuntimeError('eq boom')

    class StrMaskedBody(str):
        pass

    for invalid in ('verbose', 'MASKED_BODY', None, True,
                    AlwaysTrueEq(), RaisingEq(), StrMaskedBody('masked_body')):
        post_calls = []
        provider_calls = []
        gate_calls = []

        def fake_post(url, *a, **k):
            post_calls.append(url)
            if 'api.line.me' in url:
                return _Resp(500, {}, f'rejected {canary} end')
            return _Resp(400, {'ok': False, 'description': f'bad {canary} end'})

        def provider():
            provider_calls.append(True)
            return cfg

        def gate():
            gate_calls.append(True)
            return True

        with _patched(post=fake_post, smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(
                provider, '測試訊息', send_gate=gate, http_error_detail=invalid)
        assert (result.line, result.email, result.telegram) == ('failed', 'sent', 'failed'), invalid
        assert result.any_sent is True
        assert result.error_types == {}
        assert result.http_statuses == {'line': 500, 'telegram': 400}
        assert len(post_calls) == 2, invalid  # 兩管道都嘗試了
        assert len(provider_calls) == 3, invalid  # 正規化不額外呼叫 provider
        assert len(gate_calls) == 4, invalid  # LINE＋Email(login/send)＋Telegram，gate 次數不變
        joined = '\n'.join(m for _, m in result.messages)
        assert canary not in joined
        assert 'HTTP 500' in joined and 'HTTP 400' in joined
        assert '(response body omitted)' in joined
    # 敵意 __eq__ 全程不得被觸發（型別先行短路）
    assert eq_calls == [], eq_calls


def test_http_error_status_code_must_be_plain_int():
    # 狀態碼非 plain int（字串／惡意 __format__ 物件）一律拒絕：該管道
    # failed 且 error_types 只記 TypeError 類別名，原始值不得被格式化進
    # 訊息／sink，http_statuses 不得有該管道項目（bool 亦同，見下方）。
    cfg = _valid_cfg()
    canary = 'UNKNOWN_STATUS_FRAGMENT_2a77'

    class EvilFormatStatus:
        def __format__(self, spec=''):
            return f'500 {canary}\nINJECTED_LINE'

        def __str__(self):
            return f'500 {canary} INJECTED_LINE'

        __repr__ = __str__

    _omit_detail = object()

    def run_case(line_status, tg_status, http_error_detail='masked_body'):
        sink_seen = []

        def fake_post(url, *a, **k):
            if 'api.line.me' in url:
                resp = _Resp(200, {'ok': True})
                resp.status_code = line_status
                resp.text = f'line body {canary}'
                return resp
            resp = _Resp(200, {'ok': True})
            resp.status_code = tg_status
            resp.text = f'tg body {canary}'
            return resp

        detail_kwargs = {} if http_error_detail is _omit_detail else {'http_error_detail': http_error_detail}
        with _patched(post=fake_post, smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(
                lambda: cfg, '測試訊息',
                message_sink=lambda level, msg: sink_seen.append((level, msg)),
                **detail_kwargs)
            return result, sink_seen

    # LINE 字串狀態碼 → TypeError；Telegram 正常 200 照常 sent 並記錄
    result, sink_seen = run_case('500', 200)
    assert result.line == 'failed'
    assert result.error_types.get('line') == 'TypeError'
    assert 'line' not in result.http_statuses
    assert result.http_statuses.get('telegram') == 200
    joined = '\n'.join(m for _, m in result.messages)
    sink_joined = '\n'.join(m for _, m in sink_seen)
    assert canary not in joined and canary not in sink_joined
    assert '500' not in joined

    # LINE 惡意 __format__ 狀態碼 → 同上，canary／注入行不得出現
    result, sink_seen = run_case(EvilFormatStatus(), 200)
    assert result.line == 'failed'
    assert result.error_types.get('line') == 'TypeError'
    assert 'line' not in result.http_statuses
    joined = '\n'.join(m for _, m in result.messages)
    sink_joined = '\n'.join(m for _, m in sink_seen)
    assert canary not in joined and canary not in sink_joined
    assert 'INJECTED_LINE' not in joined and 'INJECTED_LINE' not in sink_joined

    # Telegram 鏡像（惡意 __format__）：LINE 正常、TG failed TypeError
    result, sink_seen = run_case(200, EvilFormatStatus())
    assert result.telegram == 'failed'
    assert result.error_types.get('telegram') == 'TypeError'
    assert 'telegram' not in result.http_statuses
    assert result.http_statuses.get('line') == 200
    joined = '\n'.join(m for _, m in result.messages)
    sink_joined = '\n'.join(m for _, m in sink_seen)
    assert canary not in joined and canary not in sink_joined
    assert 'INJECTED_LINE' not in joined and 'INJECTED_LINE' not in sink_joined

    # bool 狀態碼亦拒絕（type(True) is bool，不是 int）
    result, sink_seen = run_case(True, 200)
    assert result.line == 'failed'
    assert result.error_types.get('line') == 'TypeError'
    assert 'line' not in result.http_statuses

    # STATUS-mode（預設呼叫、不傳 masked_body）鏡像：plain-int 閘門同樣適用
    # LINE 字串狀態碼 → failed TypeError、無 http_statuses 項目、無洩漏
    result, sink_seen = run_case('500', 200, _omit_detail)
    assert result.line == 'failed'
    assert result.error_types.get('line') == 'TypeError'
    assert 'line' not in result.http_statuses
    assert result.http_statuses.get('telegram') == 200
    joined = '\n'.join(m for _, m in result.messages)
    sink_joined = '\n'.join(m for _, m in sink_seen)
    assert canary not in joined and canary not in sink_joined
    assert '500' not in joined

    # Telegram bool 狀態碼 → failed TypeError、無 http_statuses 項目、無洩漏
    result, sink_seen = run_case(200, True, _omit_detail)
    assert result.telegram == 'failed'
    assert result.error_types.get('telegram') == 'TypeError'
    assert 'telegram' not in result.http_statuses
    assert result.http_statuses.get('line') == 200
    joined = '\n'.join(m for _, m in result.messages)
    sink_joined = '\n'.join(m for _, m in sink_seen)
    assert canary not in joined and canary not in sink_joined


def test_telegram_status_mode_200_ok_false_and_non_dict_still_failed():
    # CRITICAL：status 模式下 Telegram 200 仍須呼叫 json() 判斷 ok；
    # ok:false／非 dict／ValueError 一律 failed（不得因省略 body 而誤判
    # sent），且回應內文 canary 不得進訊息。
    cfg = _valid_cfg(
        LINE_CHANNEL_ACCESS_TOKEN='', LINE_USER_ID='',
        GMAIL_USER='', GMAIL_PASSWORD='', TO_EMAIL='',
    )
    canary = 'UNKNOWN_TG200_FRAGMENT_c31b'

    class CountingResp:
        def __init__(self, body, text=''):
            self.status_code = 200
            self._body = body
            self.text = text
            self.json_calls = 0

        def json(self):
            self.json_calls += 1
            return self._body

    # 200 + ok:false → failed、json 有呼叫、canary 不落訊息、狀態碼 200
    resp = CountingResp(
        {'ok': False, 'description': f'bad {canary}'}, text=f'raw {canary}')
    with _patched(post=lambda *a, **k: resp, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='status')
    assert result.telegram == 'failed'
    assert result.error_types == {}
    assert result.http_statuses == {'telegram': 200}
    assert resp.json_calls >= 1
    joined = '\n'.join(m for _, m in result.messages)
    assert canary not in joined
    assert 'HTTP 200' in joined and '(response body omitted)' in joined

    # 非布林值不得讓 CLI 誤記為已送達。
    for detail in ('status', 'masked_body'):
        for ok in ('false', 'true', 1, [True]):
            resp = CountingResp({'ok': ok})
            with _patched(post=lambda *a, **k: resp, smtp_cls=_FakeSMTP):
                result = notification_util.send_notification(
                    lambda: cfg, '測試訊息', http_error_detail=detail)
            assert result.telegram == 'failed'
            assert result.any_sent is False
            assert result.http_statuses == {'telegram': 200}

    # 200 + 非 dict body → failed
    resp = CountingResp(['not', 'a', 'dict'], text=f'raw {canary}')
    with _patched(post=lambda *a, **k: resp, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='status')
    assert result.telegram == 'failed'
    assert result.http_statuses == {'telegram': 200}
    assert resp.json_calls >= 1
    assert canary not in '\n'.join(m for _, m in result.messages)

    # 200 + json() 拋 ValueError → failed 且不外拋（比照 body={}）
    class ValueErrorResp:
        status_code = 200
        text = f'not json {canary}'

        def __init__(self):
            self.json_calls = 0

        def json(self):
            self.json_calls += 1
            raise ValueError('not json')

    resp = ValueErrorResp()
    with _patched(post=lambda *a, **k: resp, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='status')
    assert result.telegram == 'failed'
    assert result.error_types == {}
    assert result.http_statuses == {'telegram': 200}
    assert resp.json_calls >= 1
    assert canary not in '\n'.join(m for _, m in result.messages)

    # 200 + ok:true → sent（status 模式的成功路徑不受省略 body 影響）
    resp = CountingResp({'ok': True})
    with _patched(post=lambda *a, **k: resp, smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='status')
    assert result.telegram == 'sent'
    assert result.http_statuses == {'telegram': 200}
    assert resp.json_calls >= 1

    # 200 + json() 拋 RuntimeError → 維持既有行為：傳到管道邊界記類別名
    class RuntimeErrorResp:
        status_code = 200
        text = 'boom'

        def json(self):
            raise RuntimeError('json boom')

    with _patched(post=lambda *a, **k: RuntimeErrorResp(), smtp_cls=_FakeSMTP):
        result = notification_util.send_notification(
            lambda: cfg, '測試訊息', http_error_detail='status')
    assert result.telegram == 'failed'
    assert result.error_types.get('telegram') == 'RuntimeError'
    assert result.http_statuses == {'telegram': 200}


def test_channel_configured_matrix_and_bad_str():
    class BadStr:
        def __str__(self):
            raise RuntimeError('str boom')

    empty = _cfg()
    for channel in ('line', 'email', 'telegram'):
        assert notification_util.channel_configured(empty, channel) is False
    assert notification_util.channel_configured(empty, 'unknown') is False
    assert notification_util.channel_configured(None, 'line') is False

    valid = _valid_cfg()
    for channel in ('line', 'email', 'telegram'):
        assert notification_util.channel_configured(valid, channel) is True

    class BadChannel:
        def __eq__(self, other):
            raise RuntimeError('eq boom')

    assert notification_util.channel_configured(valid, BadChannel()) is False

    # LINE：token+user 缺一不可；YOUR_ 佔位符停用；值先 str()+strip()
    assert notification_util.channel_configured(_cfg(LINE_CHANNEL_ACCESS_TOKEN='tok'), 'line') is False
    assert notification_util.channel_configured(_cfg(LINE_USER_ID='U' + '0' * 32), 'line') is False
    assert notification_util.channel_configured(
        _cfg(LINE_CHANNEL_ACCESS_TOKEN='  tok  ', LINE_USER_ID='  U' + '0' * 32 + '  '), 'line') is True
    assert notification_util.channel_configured(
        _cfg(LINE_CHANNEL_ACCESS_TOKEN='YOUR_TOKEN', LINE_USER_ID='U' + '0' * 32), 'line') is False
    assert notification_util.channel_configured(
        _cfg(LINE_CHANNEL_ACCESS_TOKEN='tok', LINE_USER_ID='YOUR_USER'), 'line') is False
    # 單一欄位 __str__ 拋例外：只停用該管道，不影響其他管道
    bad_line = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=BadStr())
    assert notification_util.channel_configured(bad_line, 'line') is False
    assert notification_util.channel_configured(bad_line, 'email') is True
    assert notification_util.channel_configured(bad_line, 'telegram') is True

    # Email：user+password+TO_EMAIL；YOUR_（收件人 RECEIVER_）佔位符停用
    email_ok = dict(GMAIL_USER=GMAIL_USER, GMAIL_PASSWORD=GMAIL_PASSWORD, TO_EMAIL=TO_EMAIL)
    assert notification_util.channel_configured(_cfg(**email_ok), 'email') is True
    for missing in ('GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL'):
        partial = dict(email_ok)
        partial[missing] = ''
        assert notification_util.channel_configured(_cfg(**partial), 'email') is False, missing
    assert notification_util.channel_configured(
        _cfg(**dict(email_ok, GMAIL_USER='YOUR_USER')), 'email') is False
    assert notification_util.channel_configured(
        _cfg(**dict(email_ok, GMAIL_PASSWORD='YOUR_PASSWORD')), 'email') is False
    assert notification_util.channel_configured(
        _cfg(**dict(email_ok, TO_EMAIL='RECEIVER_EMAIL')), 'email') is False
    assert notification_util.channel_configured(
        _cfg(**dict(email_ok, TO_EMAIL=BadStr())), 'email') is False
    # P3-2 逐地址語意：混合佔位符＋真實地址（佔位符在前）視為已設定；
    # 全部佔位符（多位）或零地址 ',' 視為未設定，與 _send_email 對齊。
    assert notification_util.channel_configured(
        _cfg(**dict(email_ok, TO_EMAIL='RECEIVER_placeholder@example.com, real@example.com')),
        'email') is True
    assert notification_util.channel_configured(
        _cfg(**dict(email_ok, TO_EMAIL='RECEIVER_a@x, RECEIVER_b@y')), 'email') is False
    assert notification_util.channel_configured(
        _cfg(**dict(email_ok, TO_EMAIL=',')), 'email') is False

    # Telegram：token+chat 缺一不可；YOUR_ 佔位符停用
    tg_ok = dict(TELEGRAM_BOT_TOKEN=TG_TOKEN, TELEGRAM_CHAT_ID=TG_CHAT)
    assert notification_util.channel_configured(_cfg(**tg_ok), 'telegram') is True
    assert notification_util.channel_configured(_cfg(TELEGRAM_BOT_TOKEN=TG_TOKEN), 'telegram') is False
    assert notification_util.channel_configured(_cfg(TELEGRAM_CHAT_ID=TG_CHAT), 'telegram') is False
    assert notification_util.channel_configured(
        _cfg(**dict(tg_ok, TELEGRAM_BOT_TOKEN='YOUR_TOKEN')), 'telegram') is False
    assert notification_util.channel_configured(
        _cfg(**dict(tg_ok, TELEGRAM_CHAT_ID='YOUR_CHAT')), 'telegram') is False

    # __str__ 拋 SystemExit：視同轉型失敗（只停用該管道），不得逸出
    class BadStrSystemExit:
        def __str__(self):
            raise SystemExit(1)

    bad_line_se = _valid_cfg(LINE_CHANNEL_ACCESS_TOKEN=BadStrSystemExit())
    assert notification_util.channel_configured(bad_line_se, 'line') is False
    assert notification_util.channel_configured(bad_line_se, 'email') is True
    assert notification_util.channel_configured(bad_line_se, 'telegram') is True

    # 屬性存取拋 SystemExit：同樣只停用該管道
    class AttrSystemExit:
        def __getattr__(self, name):
            raise SystemExit(1)

    assert notification_util.channel_configured(AttrSystemExit(), 'line') is False

    # KeyboardInterrupt／GeneratorExit 不得被吞
    class BadStrKeyboardInterrupt:
        def __str__(self):
            raise KeyboardInterrupt()

    try:
        notification_util.channel_configured(
            _valid_cfg(GMAIL_USER=BadStrKeyboardInterrupt()), 'email')
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError('channel_configured 不得吞掉 KeyboardInterrupt')

    class BadStrGeneratorExit:
        def __str__(self):
            raise GeneratorExit()

    try:
        notification_util.channel_configured(
            _valid_cfg(TELEGRAM_BOT_TOKEN=BadStrGeneratorExit()), 'telegram')
    except GeneratorExit:
        pass
    else:
        raise AssertionError('channel_configured 不得吞掉 GeneratorExit')


def test_message_sink_receives_messages_incrementally_in_order():
    cfg = _valid_cfg()
    seen = []
    probe_state = {}

    class ProbeSMTP(_FakeSMTP):
        def __init__(self, *a, **k):
            # Email 開始前，LINE 的訊息必須已即時送達 sink（不是結束後才批次補送）
            probe_state['seen_before_email'] = list(seen)
            super().__init__(*a, **k)

    def sink(level, message):
        seen.append((level, message))

    with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=ProbeSMTP):
        result = notification_util.send_notification(lambda: cfg, '測試訊息', message_sink=sink)
    assert seen == list(result.messages)
    assert len(seen) == 3
    assert probe_state['seen_before_email'], 'sink 必須在送出過程中即時收到訊息'


def test_raising_message_sink_does_not_break_sending():
    cfg = _valid_cfg()
    for sink_error in (RuntimeError('sink boom'), SystemExit(1)):
        calls = []

        def bad_sink(level, message, _error=sink_error):
            calls.append((level, message))
            raise _error

        with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=_FakeSMTP):
            result = notification_util.send_notification(
                lambda: cfg, '測試訊息', message_sink=bad_sink)
        assert (result.line, result.email, result.telegram) == ('sent', 'sent', 'sent')
        assert result.any_sent is True
        assert len(calls) == len(result.messages) == 3


def test_message_sink_keyboard_interrupt_and_generator_exit_propagate():
    # sink 的 KeyboardInterrupt／GeneratorExit 不得被吞：必須從 send_notification 向外傳播
    cfg = _valid_cfg()
    for sink_error in (KeyboardInterrupt(), GeneratorExit()):
        calls = []

        def bad_sink(level, message, _error=sink_error):
            calls.append((level, message))
            raise _error

        with _patched(post=lambda *a, **k: _Resp(200, {'ok': True}), smtp_cls=_FakeSMTP):
            try:
                notification_util.send_notification(
                    lambda: cfg, '測試訊息', message_sink=bad_sink)
            except (KeyboardInterrupt, GeneratorExit) as e:
                assert e is sink_error
            else:
                raise AssertionError(f'{sink_error.__class__.__name__} 必須向外傳播')
        assert len(calls) == 1


def test_scraper_wrapper_forwards_subject_and_keeps_default():
    import scraper

    cfg = fake_config
    saved = {
        k: getattr(cfg, k, '')
        for k in ('LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER',
                  'GMAIL_PASSWORD', 'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')
    }
    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = GMAIL_USER
        cfg.GMAIL_PASSWORD = GMAIL_PASSWORD
        cfg.TO_EMAIL = TO_EMAIL
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
            with contextlib.redirect_stdout(io.StringIO()):
                assert scraper.send_notification_text('body', subject='【自訂主旨】測試') is True
        assert _FakeSMTP.instances[-1].sent_messages[0]['Subject'] == '【自訂主旨】測試'
        with _patched(post=_bomb_post_factory([]), smtp_cls=_FakeSMTP):
            with contextlib.redirect_stdout(io.StringIO()):
                assert scraper.send_notification_text('body') is True
        assert _FakeSMTP.instances[-1].sent_messages[0]['Subject'] == notification_util.DEFAULT_SUBJECT
    finally:
        for k, v in saved.items():
            setattr(cfg, k, v)


def run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    failed = 0
    for t in tests:
        _post_snapshot = requests.post
        _smtp_snapshot = notification_util.smtplib
        _requests_module_snapshot = sys.modules.get('requests', _MISSING)
        try:
            t()
            print(f'PASS {t.__name__}')
        except AssertionError as e:
            failed += 1
            print(f'FAIL {t.__name__}: {e}')
        except Exception as e:
            failed += 1
            print(f'ERROR {t.__name__}: {e.__class__.__name__}: {e}')
        finally:
            requests.post = _post_snapshot
            notification_util.smtplib = _smtp_snapshot
            if _requests_module_snapshot is _MISSING:
                sys.modules.pop('requests', None)
            else:
                sys.modules['requests'] = _requests_module_snapshot
    print(f'{len(tests) - failed}/{len(tests)} passed')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    run_all()
