# -*- coding: utf-8 -*-
"""tests/conftest.py 網路守門與 fake_config 快照的 meta-test（F12/G7）。

守門與快照皆經 conftest 提供的 context manager 以 stub 驗證：注入記錄
呼叫的 stub real 函式，外部矩陣斷言未被呼叫、loopback 矩陣斷言恰被
呼叫且結果通過，本檔不依賴系統 resolver 結果、零真實外網依賴（僅一支
held-listener smoke 打 loopback）。fake_config 以同一測試內 enter→污染→
exit→斷言還原取代舊的順序成對測試，順序無關。

守門是 conftest 的 session 安裝，故本檔僅供 pytest 執行：
    python -m pytest tests/test_conftest_network_guard.py -q
直接執行本檔（__main__）時改以 pytest.main 轉交同一批測試。
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import types
import xml.etree.ElementTree as ET

# 共用假 config 由 tests/conftest.py 安裝（pytest 會先載入 conftest）；
# 直接執行時 pytest 會在轉交後重新載入，故與其他測試檔相同：僅在尚未安裝時補載。
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
if 'config' not in sys.modules:
    try:
        import conftest  # noqa: F401
    except Exception:
        pass
fake_config = sys.modules.get('config')

_ABSENT = object()
_CONFTEST_MODULE = None


def _conftest():
    # pytest 載入的 conftest 模組可能註冊於 sys.modules 不同名稱下，依
    # __file__ 找到已載入的那份（避免 import conftest 重新執行檔案、換掉
    # sys.modules['config'] 物件）；找不到才走補載路徑。
    global _CONFTEST_MODULE
    if _CONFTEST_MODULE is not None:
        return _CONFTEST_MODULE
    conftest_path = os.path.join(_TESTS_DIR, 'conftest.py')
    for module in list(sys.modules.values()):
        try:
            module_file = getattr(module, '__file__', None)
        except Exception:
            continue
        if not module_file:
            continue
        if os.path.abspath(module_file) == conftest_path and hasattr(module, '_network_guard'):
            _CONFTEST_MODULE = module
            return module
    if 'config' not in sys.modules:
        import conftest as loaded_conftest
        _CONFTEST_MODULE = loaded_conftest
        return loaded_conftest
    raise AssertionError('找不到已載入的 tests/conftest.py 模組')


class _StubRecorder:
    """記錄呼叫的 stub real 函式：回 canned 值或拋 sentinel 例外。"""

    def __init__(self, return_value=None, raises=None):
        self.calls = []
        self.return_value = return_value
        self.raises = raises

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises is not None:
            raise self.raises
        return self.return_value


def _make_stubs(getaddrinfo_return=None, gethostbyname_return='127.0.0.1',
                gethostbyname_ex_return=None):
    if getaddrinfo_return is None:
        getaddrinfo_return = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('127.0.0.1', 80))]
    if gethostbyname_ex_return is None:
        gethostbyname_ex_return = ('localhost', [], ['127.0.0.1'])
    stubs = {
        'real_connect': _StubRecorder(return_value=None),
        'real_connect_ex': _StubRecorder(return_value=0),
        'real_sendto': _StubRecorder(return_value=1),
        'real_getaddrinfo': _StubRecorder(return_value=getaddrinfo_return),
        'real_gethostbyname': _StubRecorder(return_value=gethostbyname_return),
        'real_gethostbyname_ex': _StubRecorder(return_value=gethostbyname_ex_return),
        'real_gethostbyaddr': _StubRecorder(return_value=('localhost', [], ['127.0.0.1'])),
        'real_getnameinfo': _StubRecorder(return_value=('localhost', '80')),
    }
    if hasattr(socket.socket, 'sendmsg'):
        stubs['real_sendmsg'] = _StubRecorder(return_value=1)
    if hasattr(socket.socket, 'sendmsg_afalg'):
        stubs['real_sendmsg_afalg'] = _StubRecorder(return_value=1)
    return stubs


def _assert_no_stub_calls(stubs, label):
    called = [name for name, stub in stubs.items() if stub.calls]
    assert not called, f'{label}: stub 不應被呼叫，但被呼叫：{called}'


def _assert_network_disabled(label, func, *args, **kwargs):
    try:
        func(*args, **kwargs)
    except OSError as exc:
        assert 'network disabled' in str(exc), f'{label}: 非預期 OSError: {exc!r}'
    else:
        raise AssertionError(f'{label}: 預期 OSError(network disabled)，但未拋出例外')


def _tcp_socket(family=socket.AF_INET):
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(5)
    return sock


def test_external_targets_blocked_for_all_guarded_functions():
    # 外部矩陣經 stub 驗證：守門須在委派前阻斷，stub 一次都不許被呼叫；
    # 守門若被弄壞（白名單恆 True），stub 會被呼叫並回 canned 值，本測
    # 立即 assert fail，不觸真實網路。
    guard = _conftest()._network_guard
    external_hosts = [
        '192.0.2.1',            # RFC 5737 TEST-NET-1
        'example.com',          # 外部 DNS 名稱
        '2606:4700:4700::1111',  # 外部 IPv6 字面值
        '::ffff:8.8.8.8',       # IPv4-mapped 外部位址
        b'example.com',         # bytes 名稱
        'foo.localhost',        # 舊 *.localhost 萬用後綴已移除，非精確白名單
    ]
    socket_ops = ('connect', 'connect_ex', 'sendto')
    if hasattr(socket.socket, 'sendmsg'):
        socket_ops += ('sendmsg',)
    for host in external_hosts:
        label = f'external host={host!r}'
        for op in socket_ops:
            stubs = _make_stubs()
            with _tcp_socket() as sock:
                with guard(**stubs):
                    if op == 'connect':
                        _assert_network_disabled(label, sock.connect, (host, 80))
                    elif op == 'connect_ex':
                        _assert_network_disabled(label, sock.connect_ex, (host, 80))
                    elif op == 'sendto':
                        _assert_network_disabled(
                            label + ' (data, addr)', sock.sendto, b'x', (host, 80))
                        _assert_network_disabled(
                            label + ' (data, flags, addr)', sock.sendto, b'x', 0, (host, 80))
                    else:
                        _assert_network_disabled(
                            label, sock.sendmsg, [b'x'], [], 0, (host, 80))
                _assert_no_stub_calls(stubs, f'{label} op={op}')
        stubs = _make_stubs()
        with guard(**stubs):
            _assert_network_disabled(label, socket.getaddrinfo, host, 80)
            _assert_network_disabled(label, socket.gethostbyname, host)
            _assert_network_disabled(label, socket.gethostbyname_ex, host)
            _assert_network_disabled(label, socket.gethostbyaddr, host)
            _assert_network_disabled(label, socket.getnameinfo, (host, 80), 0)
        _assert_no_stub_calls(stubs, label + ' dns')
    # IPv6 scope-id：fe80::1%lo 為 link-local 而非 loopback，須阻斷。
    stubs = _make_stubs()
    with _tcp_socket(socket.AF_INET6) as sock:
        with guard(**stubs):
            _assert_network_disabled('scope', sock.connect, ('fe80::1%lo', 80))
            _assert_network_disabled('scope', sock.sendto, b'x', ('fe80::1%lo', 80))
    _assert_no_stub_calls(stubs, 'scope socket ops')
    stubs = _make_stubs()
    with guard(**stubs):
        _assert_network_disabled('scope', socket.getaddrinfo, 'fe80::1%lo', 80)
        _assert_network_disabled('scope', socket.gethostbyaddr, 'fe80::1%lo')
        _assert_network_disabled('scope', socket.getnameinfo, ('fe80::1%lo', 80), 0)
    _assert_no_stub_calls(stubs, 'scope dns')


def test_loopback_dns_allowed_via_stub():
    guard = _conftest()._network_guard
    for host in ('localhost', 'LOCALHOST.', '127.0.0.1', '::1', None, ''):
        stubs = _make_stubs()
        with guard(**stubs):
            result = socket.getaddrinfo(host, 80)
        assert len(stubs['real_getaddrinfo'].calls) == 1, f'getaddrinfo({host!r}) stub 應恰被呼叫一次'
        assert result == stubs['real_getaddrinfo'].return_value
    for host in ('localhost', 'LOCALHOST.', '127.0.0.1', '::1',
                 'localhost.localdomain', 'ip6-localhost', 'ip6-loopback'):
        stubs = _make_stubs()
        with guard(**stubs):
            assert socket.gethostbyname(host) == '127.0.0.1'
        assert len(stubs['real_gethostbyname'].calls) == 1, f'gethostbyname({host!r}) stub 應恰被呼叫一次'
        stubs = _make_stubs()
        with guard(**stubs):
            assert socket.gethostbyname_ex(host) == ('localhost', [], ['127.0.0.1'])
        assert len(stubs['real_gethostbyname_ex'].calls) == 1
    for host in ('127.0.0.1', '::1', 'localhost'):
        stubs = _make_stubs()
        with guard(**stubs):
            assert socket.gethostbyaddr(host) == ('localhost', [], ['127.0.0.1'])
        assert len(stubs['real_gethostbyaddr'].calls) == 1
    for sockaddr in (('127.0.0.1', 80), ('::1', 80, 0, 0), ('localhost', 80)):
        stubs = _make_stubs()
        with guard(**stubs):
            assert socket.getnameinfo(sockaddr, 0) == ('localhost', '80')
        assert len(stubs['real_getnameinfo'].calls) == 1


def test_loopback_socket_ops_allowed_via_stub():
    guard = _conftest()._network_guard
    for address in (('127.0.0.1', 80), ('::1', 80), ('localhost', 80)):
        stubs = _make_stubs()
        with _tcp_socket() as sock:
            with guard(**stubs):
                sock.connect(address)
        assert len(stubs['real_connect'].calls) == 1, f'connect({address!r}) stub 應恰被呼叫一次'
        stubs = _make_stubs()
        with _tcp_socket() as sock:
            with guard(**stubs):
                assert sock.connect_ex(address) == 0
        assert len(stubs['real_connect_ex'].calls) == 1
        stubs = _make_stubs()
        with _tcp_socket() as sock:
            with guard(**stubs):
                assert sock.sendto(b'x', address) == 1
                assert sock.sendto(b'x', 0, address) == 1
        assert len(stubs['real_sendto'].calls) == 2
        if hasattr(socket.socket, 'sendmsg'):
            stubs = _make_stubs()
            with _tcp_socket() as sock:
                with guard(**stubs):
                    assert sock.sendmsg([b'x'], [], 0, address) == 1
            assert len(stubs['real_sendmsg'].calls) == 1
    # AF_UNIX 目的路徑放行（經 stub，不觸檔案系統）。
    unix_path = '/nonexistent-eztravel-guard-test.sock'
    stubs = _make_stubs()
    with _tcp_socket(socket.AF_UNIX) as sock:
        with guard(**stubs):
            sock.connect(unix_path)
            sock.sendto(b'x', unix_path)
    assert len(stubs['real_connect'].calls) == 1
    assert len(stubs['real_sendto'].calls) == 1
    # sendmsg address=None（已連線）委派原函式。
    if hasattr(socket.socket, 'sendmsg'):
        stubs = _make_stubs()
        with _tcp_socket() as sock:
            with guard(**stubs):
                assert sock.sendmsg([b'x']) == 1
        assert len(stubs['real_sendmsg'].calls) == 1


def test_stub_spoofed_external_result_is_rejected():
    # stub 回傳外部 IP 冒充 localhost 結果：守門委派後驗證應拒絕，
    # 且 stub 確實被呼叫過（拒絕發生在驗證階段而非解析前）。
    guard = _conftest()._network_guard
    spoofed_gai = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 80))]
    stubs = _make_stubs(getaddrinfo_return=spoofed_gai)
    with guard(**stubs):
        _assert_network_disabled('spoofed getaddrinfo', socket.getaddrinfo, 'localhost', 80)
    assert len(stubs['real_getaddrinfo'].calls) == 1
    stubs = _make_stubs(gethostbyname_return='8.8.8.8')
    with guard(**stubs):
        _assert_network_disabled('spoofed gethostbyname', socket.gethostbyname, 'localhost')
    assert len(stubs['real_gethostbyname'].calls) == 1
    stubs = _make_stubs(gethostbyname_ex_return=('localhost', [], ['2606:4700:4700::1111']))
    with guard(**stubs):
        _assert_network_disabled('spoofed gethostbyname_ex', socket.gethostbyname_ex, '127.0.0.1')
    assert len(stubs['real_gethostbyname_ex'].calls) == 1


def _capture_socket_attrs():
    captured = {}
    socket_methods = ['connect', 'connect_ex', 'sendto']
    if hasattr(socket.socket, 'sendmsg'):
        socket_methods.append('sendmsg')
    for name in (*socket_methods, 'getaddrinfo',
                 'gethostbyname', 'gethostbyname_ex', 'gethostbyaddr', 'getnameinfo'):
        obj = socket.socket if name in socket_methods else socket
        captured[(obj, name)] = getattr(obj, name)
    if hasattr(socket.socket, 'sendmsg_afalg'):
        captured[(socket.socket, 'sendmsg_afalg')] = socket.socket.sendmsg_afalg
    return captured


def test_network_guard_teardown_restores_enter_values_and_nesting():
    guard = _conftest()._network_guard
    before = _capture_socket_attrs()
    with guard(**_make_stubs()):
        inside_outer = _capture_socket_attrs()
        for key, value in before.items():
            assert inside_outer[key] is not value, f'守門未安裝: {key}'
        with guard(**_make_stubs()):
            inside_inner = _capture_socket_attrs()
            for key, value in inside_outer.items():
                assert inside_inner[key] is not value, f'巢狀守門未安裝: {key}'
        after_inner = _capture_socket_attrs()
        for key, value in inside_outer.items():
            assert after_inner[key] is value, f'巢狀 exit 未精確還原 enter 值: {key}'
    after = _capture_socket_attrs()
    for key, value in before.items():
        assert after[key] is value, f'exit 未精確還原 enter 值: {key}'

    # 模擬沒有 optional sendmsg API 的平台：測試 stub 不應憑空安裝它。
    conftest = _conftest()
    original_socket_type = socket.socket

    class _SocketWithoutOptionalMethods:
        def connect(self, _address):
            return None

        def connect_ex(self, _address):
            return 0

        def sendto(self, _data, *_args):
            return 1

    try:
        socket.socket = _SocketWithoutOptionalMethods
        stubs = _make_stubs()
        assert 'real_sendmsg' not in stubs
        with conftest._network_guard(**stubs) as effective:
            assert effective['sendmsg'] is conftest._MISSING
            assert not hasattr(socket.socket, 'sendmsg')
        assert not hasattr(socket.socket, 'sendmsg')
    finally:
        socket.socket = original_socket_type


def test_session_guard_allows_real_loopback_held_listener_connect():
    # 保留一支真實 loopback 整合 smoke：listener 保持監聽（held），
    # 禁止先 bind-close 再 connect 的競態寫法。
    listener = _tcp_socket()
    try:
        listener.bind(('127.0.0.1', 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with _tcp_socket() as client:
            client.connect(('127.0.0.1', port))
            accepted, _addr = listener.accept()
            try:
                accepted.settimeout(5)
            finally:
                accepted.close()
    finally:
        listener.close()


def test_session_guard_blocks_external_targets_for_all_wrappers():
    # Session guard must install every destination-aware socket/DNS wrapper.
    # Fake socket receivers make a missing wrapper fail safely with TypeError,
    # never an actual external connect/send. Numeric getnameinfo suppresses
    # reverse DNS if its wrapper is missing; invalid resolver argument types
    # likewise fail locally rather than issuing DNS requests.
    class _SocketProbe:
        family = socket.AF_INET

    probe = _SocketProbe()
    target = ('192.0.2.1', 80)
    socket_calls = [
        ('connect', (probe, target)),
        ('connect_ex', (probe, target)),
        ('sendto', (probe, b'x', target)),
    ]
    if hasattr(socket.socket, 'sendmsg'):
        socket_calls.append(('sendmsg', (probe, [b'x'], [], 0, target)))
    for name, args in socket_calls:
        _assert_network_disabled(
            f'session socket.{name}', getattr(socket.socket, name), *args)

    _assert_network_disabled('session ip literal', socket.getaddrinfo, '192.0.2.1', 80)
    for name in ('gethostbyname', 'gethostbyname_ex', 'gethostbyaddr'):
        _assert_network_disabled(
            f'session socket.{name}', getattr(socket, name), object())
    _assert_network_disabled(
        'session socket.getnameinfo', socket.getnameinfo, target,
        socket.NI_NUMERICHOST)


class _UncopyableDict(dict):
    def __deepcopy__(self, memo=None):
        raise TypeError('uncopyable dict')


class _UncopyableList(list):
    def __deepcopy__(self, memo=None):
        raise TypeError('uncopyable list')


class _UncopyableSet(set):
    def __deepcopy__(self, memo=None):
        raise TypeError('uncopyable set')


class _UncopyableScalar:
    def __init__(self, value):
        self.value = value

    def __deepcopy__(self, memo=None):
        raise TypeError('uncopyable scalar')


def test_fake_config_snapshot_restores_mutations_and_identity():
    snapshot = _conftest()._fake_config_snapshot
    original_entry = sys.modules.get('config', _ABSENT)
    held_list = fake_config.RESOURCE_TYPES
    original_list = list(held_list)
    original_price = fake_config.TARGET_PRICE
    original_to_city = fake_config.TO_CITY
    held_dict = {'a': 1}
    held_set = {1, 2}
    fake_config._EZTRAVEL_SNAPSHOT_DICT = held_dict
    fake_config._EZTRAVEL_SNAPSHOT_SET = held_set
    dummy = types.ModuleType('config')
    dummy.TARGET_PRICE = 1
    try:
        with snapshot():
            fake_config.TARGET_PRICE = 9999
            held_list.append('__LEAK__')
            held_dict['a'] = 99
            held_dict['b'] = 2
            held_set.add(99)
            held_set.discard(1)
            fake_config.__EZTRAVEL_TEST_LEAK__ = 'leaked'
            del fake_config.TO_CITY
            fake_config.RESOURCE_TYPES = ['REPLACED']
            sys.modules['config'] = dummy
            assert sys.modules['config'] is dummy
        assert sys.modules.get('config', _ABSENT) is original_entry
        assert fake_config.RESOURCE_TYPES is held_list
        assert held_list == original_list
        assert fake_config._EZTRAVEL_SNAPSHOT_DICT is held_dict
        assert held_dict == {'a': 1}
        assert fake_config._EZTRAVEL_SNAPSHOT_SET is held_set
        assert held_set == {1, 2}
        assert fake_config.TARGET_PRICE == original_price
        assert not hasattr(fake_config, '__EZTRAVEL_TEST_LEAK__')
        assert fake_config.TO_CITY == original_to_city
    finally:
        vars(fake_config).pop('_EZTRAVEL_SNAPSHOT_DICT', None)
        vars(fake_config).pop('_EZTRAVEL_SNAPSHOT_SET', None)
        vars(fake_config).pop('__EZTRAVEL_TEST_LEAK__', None)
        held_list[:] = original_list
        fake_config.RESOURCE_TYPES = held_list
        fake_config.TARGET_PRICE = original_price
        fake_config.TO_CITY = original_to_city
        held_dict.clear()
        held_dict.update({'a': 1})
        held_set.clear()
        held_set.update({1, 2})
        if original_entry is _ABSENT:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = original_entry


def test_fake_config_snapshot_restores_none_sys_modules_state():
    snapshot = _conftest()._fake_config_snapshot
    original_entry = sys.modules.get('config', _ABSENT)
    original_price = fake_config.TARGET_PRICE
    try:
        sys.modules['config'] = None
        with snapshot():
            assert sys.modules['config'] is None
            sys.modules['config'] = types.ModuleType('config')
            fake_config.TARGET_PRICE = 9999
        assert 'config' in sys.modules
        assert sys.modules['config'] is None
        assert fake_config.TARGET_PRICE == original_price
    finally:
        fake_config.TARGET_PRICE = original_price
        if original_entry is _ABSENT:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = original_entry


def test_fake_config_snapshot_restores_absent_sys_modules_state():
    snapshot = _conftest()._fake_config_snapshot
    original_entry = sys.modules.get('config', _ABSENT)
    original_price = fake_config.TARGET_PRICE
    try:
        sys.modules.pop('config', None)
        with snapshot():
            assert 'config' not in sys.modules
            sys.modules['config'] = types.ModuleType('config')
            fake_config.TARGET_PRICE = 9999
        assert 'config' not in sys.modules
        assert fake_config.TARGET_PRICE == original_price
    finally:
        fake_config.TARGET_PRICE = original_price
        if original_entry is _ABSENT:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = original_entry


def test_fake_config_snapshot_restores_on_exception():
    snapshot = _conftest()._fake_config_snapshot
    original_entry = sys.modules.get('config', _ABSENT)
    held_list = fake_config.RESOURCE_TYPES
    original_list = list(held_list)
    original_price = fake_config.TARGET_PRICE
    try:
        try:
            with snapshot():
                fake_config.TARGET_PRICE = 9999
                held_list.append('__LEAK__')
                sys.modules['config'] = None
                raise RuntimeError('boom')
        except RuntimeError:
            pass
        else:
            raise AssertionError('預期 RuntimeError 傳出 context manager')
        assert sys.modules.get('config', _ABSENT) is original_entry
        assert fake_config.TARGET_PRICE == original_price
        assert fake_config.RESOURCE_TYPES is held_list
        assert held_list == original_list
    finally:
        held_list[:] = original_list
        fake_config.RESOURCE_TYPES = held_list
        fake_config.TARGET_PRICE = original_price
        if original_entry is _ABSENT:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = original_entry


def test_fake_config_snapshot_restore_failure_still_restores_rest():
    # P3-1：單一 entry 還原拋例外時，其後屬性與 sys.modules 身份還原
    # 不得被跳過，且例外仍向外拋出。
    snapshot = _conftest()._fake_config_snapshot

    class _ExplodingDict(dict):
        def clear(self):
            raise RuntimeError('clear boom')

    original_entry = sys.modules.get('config', _ABSENT)
    held_list = fake_config.RESOURCE_TYPES
    original_list = list(held_list)
    original_price = fake_config.TARGET_PRICE
    exploding = _ExplodingDict({'a': 1})
    after_list = ['x']
    fake_config._EZTRAVEL_EXPLODING_DICT = exploding
    fake_config._EZTRAVEL_AFTER_EXPLODING = after_list
    try:
        try:
            with snapshot():
                fake_config.TARGET_PRICE = 9999
                held_list.append('__LEAK__')
                exploding['b'] = 2
                after_list.append('__LEAK_AFTER__')
                sys.modules['config'] = None
        except RuntimeError as exc:
            assert 'clear boom' in str(exc)
        else:
            raise AssertionError('預期 restore 例外向外拋出')
        assert sys.modules.get('config', _ABSENT) is original_entry
        assert fake_config.TARGET_PRICE == original_price
        assert fake_config.RESOURCE_TYPES is held_list
        assert held_list == original_list
        assert after_list == ['x'], 'exploding entry 之後的屬性還原不得被跳過'
    finally:
        vars(fake_config).pop('_EZTRAVEL_EXPLODING_DICT', None)
        vars(fake_config).pop('_EZTRAVEL_AFTER_EXPLODING', None)
        dict.clear(exploding)
        held_list[:] = original_list
        fake_config.RESOURCE_TYPES = held_list
        fake_config.TARGET_PRICE = original_price
        if original_entry is _ABSENT:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = original_entry


def test_fake_config_snapshot_uncopyable_dict_unmodified_preserved():
    # P3-2：不可 deepcopy 的 dict 未修改時，exit 不得清空原預設值。
    snapshot = _conftest()._fake_config_snapshot
    held = _UncopyableDict({'a': 1, 'b': 2})
    fake_config._EZTRAVEL_UNCOPYABLE_DICT = held
    try:
        with snapshot():
            assert fake_config._EZTRAVEL_UNCOPYABLE_DICT is held
        assert fake_config._EZTRAVEL_UNCOPYABLE_DICT is held
        assert held == {'a': 1, 'b': 2}
    finally:
        vars(fake_config).pop('_EZTRAVEL_UNCOPYABLE_DICT', None)
        dict.clear(held)
        dict.update(held, {'a': 1, 'b': 2})


def test_fake_config_snapshot_uncopyable_dict_modified_restored():
    # P3-2：不可 deepcopy 的 dict 經增刪鍵後，exit 還原頂層鍵值（is 同物件）。
    snapshot = _conftest()._fake_config_snapshot
    held = _UncopyableDict({'a': 1, 'b': 2})
    fake_config._EZTRAVEL_UNCOPYABLE_DICT = held
    try:
        with snapshot():
            held['a'] = 99
            held['c'] = 3
            del held['b']
            assert held == {'a': 99, 'c': 3}
        assert fake_config._EZTRAVEL_UNCOPYABLE_DICT is held
        assert held == {'a': 1, 'b': 2}
    finally:
        vars(fake_config).pop('_EZTRAVEL_UNCOPYABLE_DICT', None)
        dict.clear(held)
        dict.update(held, {'a': 1, 'b': 2})


def test_fake_config_snapshot_uncopyable_set_modified_restored():
    # P3-2：不可 deepcopy 的 set 經 add/discard 後，exit 還原頂層內容。
    snapshot = _conftest()._fake_config_snapshot
    held = _UncopyableSet({1, 2})
    fake_config._EZTRAVEL_UNCOPYABLE_SET = held
    try:
        with snapshot():
            held.add(99)
            held.discard(1)
            assert held == {2, 99}
        assert fake_config._EZTRAVEL_UNCOPYABLE_SET is held
        assert held == {1, 2}
    finally:
        vars(fake_config).pop('_EZTRAVEL_UNCOPYABLE_SET', None)
        set.clear(held)
        set.update(held, {1, 2})


def test_fake_config_snapshot_uncopyable_list_modified_restored():
    # P3-2：不可 deepcopy 的 list 經 append 後，exit 還原（不靜默洩漏修改）。
    snapshot = _conftest()._fake_config_snapshot
    held = _UncopyableList(['a', 'b'])
    fake_config._EZTRAVEL_UNCOPYABLE_LIST = held
    try:
        with snapshot():
            held.append('__LEAK__')
            assert held == ['a', 'b', '__LEAK__']
        assert fake_config._EZTRAVEL_UNCOPYABLE_LIST is held
        assert held == ['a', 'b']
    finally:
        vars(fake_config).pop('_EZTRAVEL_UNCOPYABLE_LIST', None)
        list.clear(held)
        list.extend(held, ['a', 'b'])


def test_fake_config_snapshot_uncopyable_scalar_raises_on_enter_without_mutation():
    # P3-2：不可複製的非容器屬性須在 enter（快照建立）即拋含屬性名的
    # 例外，不得進測試體、不得留下半套快照或改動 sys.modules／既有屬性。
    import pytest
    snapshot = _conftest()._fake_config_snapshot
    held = _UncopyableScalar(42)
    original_entry = sys.modules.get('config', _ABSENT)
    original_price = fake_config.TARGET_PRICE
    held_list = fake_config.RESOURCE_TYPES
    original_list = list(held_list)
    fake_config._EZTRAVEL_UNCOPYABLE_SCALAR = held
    entered = False
    try:
        with pytest.raises((RuntimeError, TypeError),
                           match='_EZTRAVEL_UNCOPYABLE_SCALAR'):
            with snapshot():
                entered = True
        assert not entered, '快照建立失敗時不得進入測試體'
        assert sys.modules.get('config', _ABSENT) is original_entry
        assert fake_config.TARGET_PRICE == original_price
        assert fake_config.RESOURCE_TYPES is held_list
        assert held_list == original_list
        assert fake_config._EZTRAVEL_UNCOPYABLE_SCALAR is held
    finally:
        vars(fake_config).pop('_EZTRAVEL_UNCOPYABLE_SCALAR', None)
        fake_config.TARGET_PRICE = original_price
        held_list[:] = original_list
        fake_config.RESOURCE_TYPES = held_list
        if original_entry is _ABSENT:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = original_entry


def test_autouse_fake_config_wiring_inner_pytest_is_clean():
    # autouse 接線整合：內層 conftest 放與 repo conftest 同內容的副本，
    # 內層固定循序兩測（mutator 污染 → assertor 斷言乾淨）；移除或弄壞
    # thin wrapper 時 inner 應轉紅、外層 assert 跟著失敗。
    inner_dir = tempfile.mkdtemp(prefix='eztravel_inner_autouse_')
    try:
        inner_tests = os.path.join(inner_dir, 'tests')
        os.makedirs(inner_tests)
        shutil.copyfile(os.path.join(_TESTS_DIR, 'conftest.py'),
                        os.path.join(inner_tests, 'conftest.py'))
        inner_test_path = os.path.join(inner_tests, 'test_inner_fake_config.py')
        with open(inner_test_path, 'w', encoding='utf-8') as fh:
            fh.write(
                "import sys\n"
                "\n"
                "\n"
                "def test_1_mutator_pollutes_fake_config():\n"
                "    cfg = sys.modules['config']\n"
                "    cfg.TARGET_PRICE = 9999\n"
                "    cfg.RESOURCE_TYPES.append('__LEAK__')\n"
                "    cfg.__EZTRAVEL_INNER_LEAK__ = 'leaked'\n"
                "    assert cfg.TARGET_PRICE == 9999\n"
                "    assert '__LEAK__' in cfg.RESOURCE_TYPES\n"
                "\n"
                "\n"
                "def test_2_assertor_sees_clean_fake_config():\n"
                "    cfg = sys.modules['config']\n"
                "    assert cfg.TARGET_PRICE == 4000\n"
                "    assert cfg.RESOURCE_TYPES == ['Ct', 'EzTravel']\n"
                "    assert not hasattr(cfg, '__EZTRAVEL_INNER_LEAK__')\n"
            )
        inner_env = os.environ.copy()
        inner_env.pop('PYTEST_ADDOPTS', None)
        inner_env.pop('PYTEST_PLUGINS', None)
        inner_env['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
        repo_root = os.path.dirname(_TESTS_DIR)
        pythonpath = inner_env.get('PYTHONPATH')
        inner_env['PYTHONPATH'] = os.pathsep.join(
            path for path in (repo_root, pythonpath) if path)
        result = subprocess.run(
            [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', inner_test_path],
            cwd=inner_dir, env=inner_env, capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, (
            f'inner pytest 應全綠（autouse 快照接線失效？）\n{result.stdout}\n{result.stderr}')
        assert '2 passed' in result.stdout, (
            f'inner pytest 應實際執行兩個 fake_config 測試\n'
            f'{result.stdout}\n{result.stderr}')
        _assert_autouse_environment_and_sanitize_globals_restore_after_failure()
    finally:
        shutil.rmtree(inner_dir, ignore_errors=True)


def _assert_autouse_environment_and_sanitize_globals_restore_after_failure():
    # 以真實 inner pytest 驗證兩個 autouse fixture 自動執行，且成功與失敗
    # 測試的 teardown 都還原狀態。sanitize_util 必須在 collection 時載入，
    # 才能確保 sanitize fixture setup 時已存在於 sys.modules。
    inner_dir = tempfile.mkdtemp(prefix='eztravel_inner_state_restore_')
    try:
        inner_tests = os.path.join(inner_dir, 'tests')
        os.makedirs(inner_tests)
        shutil.copyfile(os.path.join(_TESTS_DIR, 'conftest.py'),
                        os.path.join(inner_tests, 'conftest.py'))

        keep_key = 'EZTRAVEL_INNER_GUARD_KEEP'
        delete_key = 'EZTRAVEL_INNER_GUARD_DELETE'
        add_key = 'EZTRAVEL_INNER_GUARD_ADD'
        inner_env = os.environ.copy()
        inner_env.pop('PYTEST_ADDOPTS', None)
        inner_env.pop('PYTEST_PLUGINS', None)
        inner_env['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
        inner_env[keep_key] = 'original-value'
        inner_env[delete_key] = 'original-delete-value'
        inner_env.pop(add_key, None)
        repo_root = os.path.dirname(_TESTS_DIR)
        pythonpath = inner_env.get('PYTHONPATH')
        inner_env['PYTHONPATH'] = os.pathsep.join(
            path for path in (repo_root, pythonpath) if path)

        inner_test_path = os.path.join(inner_tests, 'test_inner_autouse_state.py')
        with open(inner_test_path, 'w', encoding='utf-8') as fh:
            fh.write(
                "import os\n"
                "import types\n"
                "import sanitize_util  # collection-time import: fixture must see it in sys.modules\n"
                "\n"
                "KEEP_KEY = 'EZTRAVEL_INNER_GUARD_KEEP'\n"
                "DELETE_KEY = 'EZTRAVEL_INNER_GUARD_DELETE'\n"
                "ADD_KEY = 'EZTRAVEL_INNER_GUARD_ADD'\n"
                "ENV_INITIAL = {key: os.environ.get(key) for key in (KEEP_KEY, DELETE_KEY, ADD_KEY)}\n"
                "ENV_PRESENT_INITIAL = {key: key in os.environ for key in (KEEP_KEY, DELETE_KEY, ADD_KEY)}\n"
                "TRACKED = (\n"
                "    '_config_fail_key', '_config_ok_key', '_config_reload_fail_key',\n"
                "    '_config_origin', '_config_origin_module', '_last_good_config_module',\n"
                ")\n"
                "ABSENT = object()\n"
                "# Create a known absent tracked global so the fixture must restore both\n"
                "# present values and absence; all other initial states come from import.\n"
                "ORIGINAL_ORIGIN_MODULE = types.ModuleType('inner_original_origin')\n"
                "ORIGINAL_LAST_GOOD_MODULE = types.ModuleType('inner_original_last_good')\n"
                "sanitize_util._config_origin_module = ORIGINAL_ORIGIN_MODULE\n"
                "sanitize_util._last_good_config_module = ORIGINAL_LAST_GOOD_MODULE\n"
                "vars(sanitize_util).pop('_config_origin', None)\n"
                "SANITIZE_INITIAL = {name: vars(sanitize_util).get(name, ABSENT) for name in TRACKED}\n"
                "\n"
                "def _pollute_state():\n"
                "    os.environ[KEEP_KEY] = 'mutated-value'\n"
                "    del os.environ[DELETE_KEY]\n"
                "    os.environ[ADD_KEY] = 'added-value'\n"
                "    sanitize_util._config_fail_key = ('mutated', object())\n"
                "    sanitize_util._config_ok_key = ('mutated', object())\n"
                "    del sanitize_util._config_reload_fail_key\n"
                "    sanitize_util._config_origin = 'newly-added-origin'\n"
                "    sanitize_util._config_origin_module = types.ModuleType('mutated_origin')\n"
                "    sanitize_util._last_good_config_module = types.ModuleType('mutated_last_good')\n"
                "\n"
                "def _assert_state_restored():\n"
                "    for key, was_present in ENV_PRESENT_INITIAL.items():\n"
                "        assert (key in os.environ) is was_present, f'env presence not restored: {key}'\n"
                "        if was_present:\n"
                "            assert os.environ[key] == ENV_INITIAL[key], f'env value not restored: {key}'\n"
                "    current = vars(sanitize_util)\n"
                "    for name, expected in SANITIZE_INITIAL.items():\n"
                "        if expected is ABSENT:\n"
                "            assert name not in current, f'{name} should be absent'\n"
                "        else:\n"
                "            assert name in current, f'{name} should be present'\n"
                "            actual = current[name]\n"
                "            assert actual is expected or actual == expected, f'{name} value/identity not restored'\n"
                "\n"
                "def test_1_successful_mutator():\n"
                "    _pollute_state()\n"
                "    assert os.environ[KEEP_KEY] == 'mutated-value'\n"
                "    assert DELETE_KEY not in os.environ and os.environ[ADD_KEY] == 'added-value'\n"
                "    assert sanitize_util._config_fail_key[0] == 'mutated'\n"
                "    assert sanitize_util._config_ok_key[0] == 'mutated'\n"
                "    assert not hasattr(sanitize_util, '_config_reload_fail_key')\n"
                "    assert sanitize_util._config_origin == 'newly-added-origin'\n"
                "\n"
                "def test_2_asserts_successful_mutations_were_restored():\n"
                "    _assert_state_restored()\n"
                "\n"
                "def test_3_intentionally_fails_after_polluting_state():\n"
                "    # This deliberate failure proves fixture finally-teardown runs on failure.\n"
                "    _pollute_state()\n"
                "    assert False, 'intentional failure after state pollution'\n"
                "\n"
                "def test_4_asserts_failed_test_mutations_were_restored():\n"
                "    _assert_state_restored()\n"
            )

        junit_path = os.path.join(inner_dir, 'inner-results.xml')
        result = subprocess.run(
            [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
             f'--junitxml={junit_path}', inner_test_path],
            cwd=inner_dir, env=inner_env, capture_output=True, text=True, timeout=120)
        assert result.returncode == 1, (
            f'inner pytest 應只有指定的故意 failure，其餘測試通過\n'
            f'{result.stdout}\n{result.stderr}')

        report = ET.parse(junit_path).getroot()
        cases = report.findall('.//testcase')
        failures = [(case, case.find('failure')) for case in cases
                    if case.find('failure') is not None]
        errors = [case for case in cases if case.find('error') is not None]
        skipped = [case for case in cases if case.find('skipped') is not None]
        assert len(cases) == 4, f'inner pytest 應執行四個測試：{result.stdout}'
        assert {case.attrib['name'] for case in cases} == {
            'test_1_successful_mutator',
            'test_2_asserts_successful_mutations_were_restored',
            'test_3_intentionally_fails_after_polluting_state',
            'test_4_asserts_failed_test_mutations_were_restored',
        }, f'inner pytest 未執行完整 mutator/assertor 流程：{result.stdout}'
        assert not errors and not skipped, f'不應有 error/skipped：{result.stdout}'
        assert len(failures) == 1, (
            f'應恰有一個預期 failure；teardown/wiring 失效會令 assertor 額外失敗\n'
            f'{result.stdout}\n{result.stderr}')
        failure_case, failure = failures[0]
        assert failure_case.attrib['name'] == 'test_3_intentionally_fails_after_polluting_state'
        assert 'intentional failure after state pollution' in failure.text
        assert all(case.find('failure') is None and case.find('error') is None
                   and case.find('skipped') is None
                   for case in cases if case is not failure_case), result.stdout
    finally:
        shutil.rmtree(inner_dir, ignore_errors=True)


if __name__ == '__main__':
    try:
        import pytest
    except ImportError:
        print('本 meta-test 需以 pytest 執行：python -m pytest tests/test_conftest_network_guard.py -q')
        raise SystemExit(2)
    raise SystemExit(pytest.main([__file__, '-q']))
