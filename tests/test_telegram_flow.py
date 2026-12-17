# -*- coding: utf-8 -*-
"""README Telegram 查詢流程的離線抽取測試。

以錨點註解抽取 README 實際 Python 程式區塊，compile 後 exec
（``__name__`` 非 ``__main__``，不自動執行）再呼叫 ``main()``，
確保文件範例與測試行為不漂移。

用法：
    python3 tests/test_telegram_flow.py     # 直接執行
另可用 pytest 執行。

防網路：主要防線是假 ``requests.post`` 完整取代真實呼叫並依方法名路由，
只接受 FAKE_TOKEN 前綴的 Telegram URL 與已知方法，未知呼叫直接斷言失敗
而不轉呼真實 post；pytest 執行時另有 conftest 的 socket 守衛阻斷非
loopback 連線作為第二道防線。直接執行（非 pytest）時無 socket 守衛，
僅靠上述假路由斷言。
"""
import builtins
import contextlib
import getpass
import io
import os
import re
import sys
import warnings

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
README_PATH = os.path.join(ROOT, 'README.md')

# 刻意用非 Telegram 形狀字串，避免 secret scanner 誤報，也不會被當成真 token。
FAKE_TOKEN = 'FAKE_TOKEN_FOR_TESTS_ONLY'
FAKE_WEBHOOK_SECRET = 'FAKE_WEBHOOK_SECRET_FOR_TESTS'
FAKE_WEBHOOK_URL = f'https://example.invalid/hooks/{FAKE_WEBHOOK_SECRET}'


class _FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


def _ok(result):
    return _FakeResponse(200, {'ok': True, 'result': result})


def _load_flow_main():
    with open(README_PATH, encoding='utf-8') as f:
        text = f.read()
    match = re.search(
        r'<!-- telegram-flow:start -->\s*```python\n(.*?)```\s*<!-- telegram-flow:end -->',
        text,
        re.S,
    )
    assert match, 'README 找不到 telegram-flow 錨點程式區塊'
    compiled = compile(match.group(1), 'README telegram-flow', 'exec')
    namespace = {'__name__': 'telegram_flow_under_test'}
    exec(compiled, namespace)
    assert '__main__' != namespace.get('__name__')
    main = namespace.get('main')
    assert callable(main), '抽取程式應定義 main()'
    return main


def _make_fake_post(calls, handlers):
    def fake_post(url, json=None, timeout=None):
        calls.append((url, json, timeout))
        prefix = f'https://api.telegram.org/bot{FAKE_TOKEN}/'
        assert url.startswith(prefix), '假 post 只接受 FAKE_TOKEN 的 Telegram URL'
        method = url.rsplit('/', 1)[-1]
        assert method in handlers, f'未預期的 Telegram 方法: {method}'
        handler = handlers[method]
        if callable(handler):
            return handler(url, json, timeout)
        return handler

    return fake_post


def _run_flow(getpass_fn, input_fn, handlers):
    calls = []
    fake_post = _make_fake_post(calls, handlers)

    def _unexpected_get(*args, **kwargs):
        raise AssertionError(
            '未預期的 requests.get 呼叫：骨架應僅經 fake post 路由，'
            '不得以 requests.get 連絡真實網路'
        )

    orig_post = requests.post
    orig_get = requests.get
    orig_getpass = getpass.getpass
    orig_input = builtins.input
    out = io.StringIO()
    try:
        requests.post = fake_post
        requests.get = _unexpected_get
        getpass.getpass = getpass_fn
        builtins.input = input_fn
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            main = _load_flow_main()
            rc = main()
    finally:
        requests.post = orig_post
        requests.get = orig_get
        getpass.getpass = orig_getpass
        builtins.input = orig_input
    return rc, out.getvalue(), calls


def _input_from(values):
    iterator = iter(values)

    def _input(prompt=''):
        return next(iterator)

    return _input


def _input_raising_eof(prompt=''):
    raise EOFError()


def _getpass_returning(value):
    def _getpass(prompt=''):
        return value

    return _getpass


def _getpass_raising(exc):
    def _getpass(prompt=''):
        raise exc

    return _getpass


def _methods(calls):
    return [url.rsplit('/', 1)[-1] for url, _json, _timeout in calls]


def test_normal_webhook_unset_dedupes_and_skips_send():
    handlers = {
        'getWebhookInfo': _ok({'url': ''}),
        'getUpdates': _ok([
            {'message': {'chat': {'id': 111111111}}},
            {'channel_post': {'chat': {'id': 222222222}}},
            {'edited_message': {'chat': {'id': -412345678}}},
            {'my_chat_member': {'chat': {'id': 444444444}}},
            {'message': {'chat': {'id': '999999999'}}},
            {'message': {'chat': {'id': True}}},
            # 末筆與首筆 chat.id 重複：count==1 與精確清單斷言同時釘去重。
            {'channel_post': {'chat': {'id': 111111111}}},
        ]),
    }
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from(['']),
        handlers,
    )
    assert rc == 0, out
    assert _methods(calls) == ['getWebhookInfo', 'getUpdates']
    assert all(timeout == 10 for _url, _json, timeout in calls)
    assert '未設定' in out
    assert '111111111' in out
    assert out.count('111111111') == 1
    assert '222222222' in out
    assert out.count('222222222') == 1
    assert '-412345678' in out
    assert out.count('-412345678') == 1
    assert '444444444' in out
    assert out.count('444444444') == 1
    assert '999999999' not in out
    assert 'True' not in out
    list_line = next(
        line for line in out.splitlines() if line.startswith('chat_id 清單：')
    )
    printed_ids = [t.strip() for t in list_line.split('：', 1)[1].split(',')]
    assert printed_ids == ['111111111', '222222222', '-412345678', '444444444']
    assert FAKE_TOKEN not in out

    # 子案例：send 確認輸入 no → rc=0，呼叫序止於 getUpdates，無 sendMessage。
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from(['123456789', 'no']),
        {
            'getWebhookInfo': _ok({'url': ''}),
            'getUpdates': _ok([{'message': {'chat': {'id': 123456789}}}]),
            'sendMessage': _ok({'message_id': 1}),
        },
    )
    assert rc == 0, out
    assert _methods(calls) == ['getWebhookInfo', 'getUpdates']
    assert 'sendMessage' not in _methods(calls)
    assert '已略過' in out
    assert FAKE_TOKEN not in out

    # 子案例：非法 chat_id → rc=2，無 sendMessage。
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from(['12a34']),
        {
            'getWebhookInfo': _ok({'url': ''}),
            'getUpdates': _ok([{'message': {'chat': {'id': 123456789}}}]),
            'sendMessage': _ok({'message_id': 1}),
        },
    )
    assert rc == 2, out
    assert _methods(calls) == ['getWebhookInfo', 'getUpdates']
    assert 'sendMessage' not in _methods(calls)
    assert '格式錯誤' in out
    assert FAKE_TOKEN not in out

    # 子案例：chat_id prompt 的 input 拋 EOFError → rc=130，無 sendMessage。
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_raising_eof,
        {
            'getWebhookInfo': _ok({'url': ''}),
            'getUpdates': _ok([{'message': {'chat': {'id': 123456789}}}]),
            'sendMessage': _ok({'message_id': 1}),
        },
    )
    assert rc == 130, out
    assert _methods(calls) == ['getWebhookInfo', 'getUpdates']
    assert 'sendMessage' not in _methods(calls)
    assert '已取消' in out
    assert 'Traceback' not in out
    assert FAKE_TOKEN not in out


def test_webhook_set_declining_delete_never_prints_webhook_url():
    # 拒刪：deleteWebhook/getUpdates 僅備探測器（被呼叫即記錄），
    # 不提供成功 stub 讓舊「略過刪除後繼續 getUpdates」行為假綠。
    probed = []

    def _probe(result):
        def _handler(url, json=None, timeout=None):
            probed.append(url.rsplit('/', 1)[-1])
            return _ok(result)

        return _handler

    handlers = {
        'getWebhookInfo': _ok({'url': FAKE_WEBHOOK_URL}),
        'deleteWebhook': _probe(True),
        'getUpdates': _probe([{'message': {'chat': {'id': 555}}}]),
    }
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from(['no', '']),
        handlers,
    )
    assert rc == 2, out
    assert _methods(calls) == ['getWebhookInfo']
    assert probed == []
    assert all(timeout == 10 for _url, _json, timeout in calls)
    assert 'deleteWebhook' not in _methods(calls)
    assert '已設定' in out
    assert '未繼續查詢' in out
    assert 'webhook 啟用期間無法使用 getUpdates' in out
    assert '自行填入目前使用的設定檔' in out
    assert 'config.py' not in out
    assert 'chat_id 清單' not in out
    assert FAKE_WEBHOOK_URL not in out
    assert FAKE_WEBHOOK_SECRET not in out
    assert FAKE_TOKEN not in out
    assert 'Traceback' not in out


def test_webhook_confirmed_delete_and_send_message():
    handlers = {
        'getWebhookInfo': _ok({'url': FAKE_WEBHOOK_URL}),
        'deleteWebhook': _ok(True),
        'getUpdates': _ok([{'message': {'chat': {'id': 123456789}}}]),
        'sendMessage': _ok({'message_id': 1}),
    }
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from(['yes', '123456789', 'yes']),
        handlers,
    )
    assert rc == 0, out
    assert _methods(calls) == [
        'getWebhookInfo',
        'deleteWebhook',
        'getUpdates',
        'sendMessage',
    ]
    assert all(timeout == 10 for _url, _json, timeout in calls)
    by_method = {url.rsplit('/', 1)[-1]: payload for url, payload, _t in calls}
    assert by_method['deleteWebhook'] == {}
    assert 'drop_pending_updates' not in by_method['deleteWebhook']
    assert by_method['sendMessage'] == {
        'chat_id': 123456789,
        'text': '機票爬蟲測試訊息',
    }
    assert '已送達' in out
    assert FAKE_TOKEN not in out
    assert FAKE_WEBHOOK_URL not in out
    assert FAKE_WEBHOOK_SECRET not in out

    # 子案例：getWebhookInfo 回應形狀異常 → rc=1、只呼叫 getWebhookInfo，
    # 不備 getUpdates handler（誤呼叫即被 fake 斷言），只印固定安全訊息。
    for bad_result in (
        True,
        [],
        'x',
        None,
        123,
        {'url': 123},
        {'url': []},
        {'url': {}},
        {'url': None},
        {},
    ):
        rc, out, calls = _run_flow(
            _getpass_returning(FAKE_TOKEN),
            _input_from(['no', '']),
            {'getWebhookInfo': _ok(bad_result)},
        )
        assert rc == 1, out
        assert _methods(calls) == ['getWebhookInfo']
        assert '格式異常' in out
        assert FAKE_WEBHOOK_URL not in out
        assert FAKE_WEBHOOK_SECRET not in out
        assert FAKE_TOKEN not in out
        assert 'Traceback' not in out

    # 子案例：url 為偽造 str 子類別（__bool__ 回 False、值帶假 secret）→
    # exact 型別檢查不通過，rc=1 格式異常且不續呼叫；若誤用 isinstance
    # 會因 __bool__ 為 False 走「未設定」路徑續呼叫 getUpdates 而被本案例抓獲。
    class _SneakyStr(str):
        def __bool__(self):
            return False

    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from(['no', '']),
        {'getWebhookInfo': _ok({'url': _SneakyStr(FAKE_WEBHOOK_URL)})},
    )
    assert rc == 1, out
    assert _methods(calls) == ['getWebhookInfo']
    assert '格式異常' in out
    assert FAKE_WEBHOOK_URL not in out
    assert FAKE_WEBHOOK_SECRET not in out
    assert FAKE_TOKEN not in out
    assert 'Traceback' not in out

    # 子案例：result 為 dict 子類別（{'url': ''}）→ exact 型別檢查不通過，
    # rc=1 格式異常且不續呼叫；若誤用 isinstance 會誤判合法續呼叫
    # getUpdates 而被 fake 斷言抓獲。
    class _SneakyDict(dict):
        pass

    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from(['no', '']),
        {'getWebhookInfo': _ok(_SneakyDict({'url': ''}))},
    )
    assert rc == 1, out
    assert _methods(calls) == ['getWebhookInfo']
    assert '格式異常' in out
    assert FAKE_WEBHOOK_SECRET not in out
    assert FAKE_TOKEN not in out
    assert 'Traceback' not in out

    # 子案例：deleteWebhook 回應非 True → rc=1、不印已刪除、不呼叫 getUpdates
    # （不備 getUpdates handler，誤呼叫即被 fake 斷言）。
    for bad_delete_result in (False, None, 1, 'true'):
        rc, out, calls = _run_flow(
            _getpass_returning(FAKE_TOKEN),
            _input_from(['yes']),
            {
                'getWebhookInfo': _ok({'url': FAKE_WEBHOOK_URL}),
                'deleteWebhook': _ok(bad_delete_result),
            },
        )
        assert rc == 1, out
        assert _methods(calls) == ['getWebhookInfo', 'deleteWebhook']
        assert '刪除未確認成功' in out
        assert 'webhook：已刪除' not in out
        assert FAKE_WEBHOOK_URL not in out
        assert FAKE_WEBHOOK_SECRET not in out
        assert FAKE_TOKEN not in out
        assert 'Traceback' not in out


def test_empty_token_makes_no_requests():
    rc, out, calls = _run_flow(
        _getpass_returning('   '),
        _input_from([]),
        {},
    )
    assert rc == 2, out
    assert calls == []


def test_input_failures_at_getpass_abort_without_requests():
    for exc in (KeyboardInterrupt(), EOFError()):
        rc, out, calls = _run_flow(
            _getpass_raising(exc),
            _input_from([]),
            {},
        )
        assert rc == 130, out
        assert calls == []
        assert 'Traceback' not in out
        assert FAKE_TOKEN not in out

    # 子案例：warn 版 GetPassWarning → filter 須轉 error 中止，
    # warn 後不得正常返回（counter 保持 0），只印固定安全訊息。
    warn_returned = []

    def _warn_getpass(prompt=''):
        warnings.warn(
            'Can not control echo of the terminal.',
            getpass.GetPassWarning,
            stacklevel=2,
        )
        warn_returned.append(1)
        return FAKE_TOKEN

    rc, out, calls = _run_flow(
        _warn_getpass,
        _input_from([]),
        {},
    )
    assert rc == 2, out
    assert calls == []
    assert warn_returned == []
    assert '無法在不回顯的情況下讀取 token，已中止且未發出請求。請改用真實終端機執行。' in out
    assert 'Can not control echo' not in out
    assert 'GetPassWarning' not in out
    assert FAKE_TOKEN not in out
    assert 'Traceback' not in out

    # 子案例：直接 raise 版 GetPassWarning（雙保險），
    # 警告原文 CANARY 不得出現在輸出。
    canary = 'CANARY_GETPASS_WARNING_TEXT'

    def _raise_getpass_warning(prompt=''):
        raise getpass.GetPassWarning(canary)

    rc, out, calls = _run_flow(
        _raise_getpass_warning,
        _input_from([]),
        {},
    )
    assert rc == 2, out
    assert calls == []
    assert '無法在不回顯的情況下讀取 token，已中止且未發出請求。請改用真實終端機執行。' in out
    assert 'Can not control echo' not in out
    assert 'GetPassWarning' not in out
    assert canary not in out
    assert FAKE_TOKEN not in out
    assert 'Traceback' not in out


def test_api_failures_do_not_leak_token_or_exception_text():
    # 子案例 1：RequestException 的 str 常含 token URL，只能取 status_code。
    exc_text = (
        '401 Client Error: Unauthorized for url: '
        f'https://api.telegram.org/bot{FAKE_TOKEN}/getWebhookInfo'
    )

    def _raise_request_exception(url, json=None, timeout=None):
        exc = requests.exceptions.RequestException(exc_text)
        exc.response = _FakeResponse(401, {'ok': False, 'error_code': 401})
        raise exc

    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from([]),
        {'getWebhookInfo': _raise_request_exception},
    )
    assert rc == 1, out
    assert _methods(calls) == ['getWebhookInfo']
    assert 'status=401' in out
    assert '網路或連線錯誤' in out
    assert FAKE_TOKEN not in out
    assert exc_text not in out
    assert 'Traceback' not in out

    # 子案例 2：HTTP 401 回應的 description 含 token，輸出須遮蔽為 ***。
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from([]),
        {
            'getWebhookInfo': _FakeResponse(
                401,
                {
                    'ok': False,
                    'error_code': 401,
                    'description': f'Unauthorized: {FAKE_TOKEN}',
                },
            ),
        },
    )
    assert rc == 1, out
    assert _methods(calls) == ['getWebhookInfo']
    assert 'status=401' in out
    assert '***' in out
    assert FAKE_TOKEN not in out

    # 子案例 3：description 超過 200 字 → 先剔除控制字元（含換行）再截斷 200 字，
    # 輸出只含截斷後部分，第 201 字之後內容不出現。
    long_desc = 'A' * 100 + '\n' + 'B' * 150 + 'TAIL_BEYOND_200'
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from([]),
        {
            'getWebhookInfo': _FakeResponse(
                401,
                {'ok': False, 'error_code': 401, 'description': long_desc},
            ),
        },
    )
    assert rc == 1, out
    assert _methods(calls) == ['getWebhookInfo']
    assert 'status=401' in out
    assert 'A' * 100 + 'B' * 100 in out
    assert 'B' * 101 not in out
    assert 'TAIL_BEYOND_200' not in out
    assert FAKE_TOKEN not in out

    # 子案例 4：error_code 為含 FAKE_TOKEN 的字串 → 非 int 視為 None 不印，
    # 輸出不含 FAKE_TOKEN。
    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from([]),
        {
            'getWebhookInfo': _FakeResponse(
                401,
                {
                    'ok': False,
                    'error_code': f'error-{FAKE_TOKEN}-code',
                    'description': 'Unauthorized',
                },
            ),
        },
    )
    assert rc == 1, out
    assert _methods(calls) == ['getWebhookInfo']
    assert 'Unauthorized' in out
    assert 'status=' not in out
    assert FAKE_TOKEN not in out

    # 子案例 5：description 中 token 被控制字元分隔（\n、\x00、\u2028 或 \u2029）→
    # 先剔控制字元使 token 接合再 replace，輸出不得出現完整 FAKE_TOKEN。
    for sep in ('\n', '\x00', '\u2028', '\u2029'):
        desc = f"pre {FAKE_TOKEN[:10]}{sep}{FAKE_TOKEN[10:]} post"
        rc, out, calls = _run_flow(
            _getpass_returning(FAKE_TOKEN),
            _input_from([]),
            {
                'getWebhookInfo': _FakeResponse(
                    401,
                    {'ok': False, 'error_code': 401, 'description': desc},
                ),
            },
        )
        assert rc == 1, out
        assert _methods(calls) == ['getWebhookInfo']
        assert 'status=401' in out
        assert 'pre *** post' in out
        assert FAKE_TOKEN not in out

    # 子案例 6（N1）：RequestException 的 response.status_code 為含
    # FAKE_TOKEN 的字串 → 非 int 歸 None，不印原文，輸出不含 FAKE_TOKEN。
    def _raise_bad_status_exception(url, json=None, timeout=None):
        exc = requests.exceptions.RequestException('boom')
        exc.response = _FakeResponse(f'401-{FAKE_TOKEN}', {'ok': False})
        raise exc

    rc, out, calls = _run_flow(
        _getpass_returning(FAKE_TOKEN),
        _input_from([]),
        {'getWebhookInfo': _raise_bad_status_exception},
    )
    assert rc == 1, out
    assert _methods(calls) == ['getWebhookInfo']
    assert '網路或連線錯誤' in out
    assert 'status=' not in out
    assert FAKE_TOKEN not in out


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
