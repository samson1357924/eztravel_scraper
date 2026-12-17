# -*- coding: utf-8 -*-
"""sanitize_util 脫敏核心的離線單元測試。

重點釘住 sanitize_truncated 的 explicit-config 參數：
- 顯式 config 物件直接使用，不得回頭讀全域 config 來源；
- 顯式 None 僅做樣式遮蔽（不讀全域來源）；
- 省略參數（預設）行為不變，仍使用全域來源；
- 顯式 config 下仍保有 headroom／截斷與非字串值正規化。

用法：
    python3 tests/test_sanitize_util.py     # 直接執行
    python3 -m pytest tests/test_sanitize_util.py
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

import sanitize_util  # noqa: E402


def _cfg(**over):
    base = {key: '' for key in sanitize_util.SECRET_KEYS}
    base.update(over)
    return types.SimpleNamespace(**base)


def _with_global_source(source, fn):
    """暫時替換 _config_for_sanitize，執行 fn 後必定還原。"""
    saved = sanitize_util._config_for_sanitize
    sanitize_util._config_for_sanitize = source
    try:
        return fn()
    finally:
        sanitize_util._config_for_sanitize = saved


def test_secret_keys_public_tuple():
    assert sanitize_util.SECRET_KEYS == (
        'LINE_CHANNEL_ACCESS_TOKEN',
        'GMAIL_PASSWORD',
        'TELEGRAM_BOT_TOKEN',
        'LINE_USER_ID',
        'TELEGRAM_CHAT_ID',
        'GMAIL_USER',
        'TO_EMAIL',
    )
    assert not hasattr(sanitize_util, '_SECRET_KEYS'), '舊內部別名應已移除'


def test_sanitize_truncated_explicit_config_used_instead_of_global_source():
    calls = []
    decoy = _cfg(GMAIL_PASSWORD='GLOBAL_DECOY_SECRET_9999')

    def global_source():
        calls.append(1)
        return decoy

    explicit = _cfg(LINE_CHANNEL_ACCESS_TOKEN='EXPLICIT_SECRET_ABC12345')
    out = _with_global_source(
        global_source,
        lambda: sanitize_util.sanitize_truncated(
            'explicit EXPLICIT_SECRET_ABC12345 global GLOBAL_DECOY_SECRET_9999',
            500, config=explicit),
    )
    assert calls == [], '顯式 config 不得呼叫全域來源'
    assert 'EXPLICIT_SECRET_ABC12345' not in out
    # decoy 只存在於全域來源；顯式 config 不含它，故不得被精確遮蔽
    assert 'GLOBAL_DECOY_SECRET_9999' in out


def test_sanitize_truncated_explicit_none_is_pattern_only():
    calls = []
    decoy = _cfg(LINE_CHANNEL_ACCESS_TOKEN='NONE_DECOY_SECRET_777')

    def global_source():
        calls.append(1)
        return decoy

    out = _with_global_source(
        global_source,
        lambda: sanitize_util.sanitize_truncated(
            'NONE_DECOY_SECRET_777 Bearer abcdef', 500, config=None),
    )
    assert calls == [], '顯式 None 不得呼叫全域來源'
    # 不讀全域來源，故 decoy 不被精確遮蔽；樣式遮蔽仍須運作
    assert 'NONE_DECOY_SECRET_777' in out
    assert 'Bearer ***' in out


def test_sanitize_truncated_default_still_uses_global_source():
    calls = []
    cfg = _cfg(LINE_CHANNEL_ACCESS_TOKEN='DEFAULT_SOURCE_SECRET_42')

    def global_source():
        calls.append(1)
        return cfg

    out = _with_global_source(
        global_source,
        lambda: sanitize_util.sanitize_truncated('leak DEFAULT_SOURCE_SECRET_42', 500),
    )
    assert calls == [1], '預設呼叫應使用全域來源'
    assert 'DEFAULT_SOURCE_SECRET_42' not in out
    assert '***' in out


def test_sanitize_truncated_explicit_config_headroom_straddles_limit():
    secret = 'A' * 200 + 'TAILMARKER'
    cfg = _cfg(GMAIL_PASSWORD=secret)
    text = 'x' * 40 + secret + 'y' * 40
    out = sanitize_util.sanitize_truncated(text, 50, config=cfg)
    assert len(out) <= 50
    assert secret[:20] not in out
    assert 'TAILMARKER' not in out
    assert '***' in out


def test_sanitize_truncated_extra_configs_union_longest_first():
    short = 'UnionSecretPrefix_123'
    long = short + 'LONGSUFFIX_456'
    primary = _cfg(GMAIL_PASSWORD=short)
    extra = _cfg(LINE_CHANNEL_ACCESS_TOKEN=long)
    out = sanitize_util.sanitize_truncated(
        f'prose {long} end', 500, config=primary, extra_configs=(extra,))
    assert long not in out
    assert 'LONGSUFFIX_456' not in out, '短前綴先遮會留下長機密後綴'
    assert short not in out


def test_sanitize_truncated_explicit_config_normalizes_non_str_values():
    cfg = _cfg(GMAIL_PASSWORD=123456789, TELEGRAM_CHAT_ID=True, TO_EMAIL=None)
    out = sanitize_util.sanitize_truncated('auth 123456789 failed', 500, config=cfg)
    assert '123456789' not in out
    assert '***' in out


def test_one_line_flattens_control_ansi_bidi_and_applies_limit():
    raw = 'a\x00b\x1b[31mc\u200ed\u202ee\u2066f\ufeffg\nh'
    out = sanitize_util.one_line(raw)
    assert out.startswith('a b')
    assert '[31m' in out  # 只去掉 ESC 控制字元，ANSI 參數序列本身保留
    for ch in ('\x00', '\x1b', '\u200e', '\u202e', '\u2066', '\ufeff', '\n'):
        assert ch not in out, repr(ch)
    assert sanitize_util.one_line('x' * 500, limit=10) == 'x' * 10
    assert sanitize_util.one_line('abc', limit=0) == ''


def run_all():
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    failed = 0
    for t in tests:
        try:
            t()
            print(f'PASS {t.__name__}')
        except AssertionError as e:
            failed += 1
            print(f'FAIL {t.__name__}: {e}')
        except Exception as e:
            failed += 1
            print(f'ERROR {t.__name__}: {e.__class__.__name__}: {e}')
    print(f'{len(tests) - failed}/{len(tests)} passed')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    run_all()
