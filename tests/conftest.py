# -*- coding: utf-8 -*-
"""共用假 config：pytest 收集測試模組前即安裝，讓 scraper 與 run_schedule
共用同一個 config 物件（scraper.config is run_schedule.config is
sys.modules['config']），避免個別測試檔各自注入不同的假模組造成跨檔污染
（sanitize_util 每次呼叫都重新 import config）。

屬性取自兩個測試檔原本各自假 config 的聯集；故意不定義
SCHEDULE_INTERVAL_MINUTES，讓 run_schedule import 時走預設 60 分鐘路徑。

網路守門：本模組 import 時即安裝守門（冪等），pytest session 內涵蓋
collection／import 期，pytest_sessionfinish 時還原。它是 defense-in-depth
而非 sandbox：經補載 conftest 的直接執行（``python tests/test_*.py`` 的
run_all 路徑），主行程自 import 起受守門至 process 結束（此路徑無
sessionfinish 還原）；不涵蓋：conftest import 之前的窗口、安裝前已保存
的舊參照（``from socket import ...``）、subprocess 子行程、ctypes／原生呼叫。
"""
import contextlib
import copy
import ipaddress
import os
import socket
import sys
import types
from datetime import datetime, timedelta

import requests

try:
    import pytest
except Exception:  # pragma: no cover - 直接執行無 pytest 時由各檔 run_all 快照負責
    pytest = None

_MISSING = object()


def _copy(value, key=None):
    """快照複製：先 deepcopy，失敗時 list／dict／set 取獨立淺拷貝。

    淺拷貝（``list(v)``／``dict(v)``／``set(v)``）頂層獨立、元素共享，
    與快照僅還原頂層容器內容的承諾一致；快照的 copied 必須是 enter 時
    建立的獨立容器，絕不回傳原參照（否則就地還原會先清空再從已清空的
    同一物件還原、或靜默保留測試內的修改）。其餘型別 deepcopy 失敗時
    拋含屬性名的 ``RuntimeError``，由呼叫端在 yield 前中斷（禁止半套
    快照）。現有 fake_config 屬性皆可 deepcopy，正常路徑不走 fallback。
    """
    try:
        return copy.deepcopy(value)
    except Exception as exc:
        if isinstance(value, list):
            shallow_factory = list
        elif isinstance(value, dict):
            shallow_factory = dict
        elif isinstance(value, set):
            shallow_factory = set
        else:
            shallow_factory = None
        if shallow_factory is not None:
            try:
                return shallow_factory(value)
            except Exception as shallow_exc:
                raise RuntimeError(
                    f'fake_config 屬性 {key!r} deepcopy 失敗且淺拷貝亦失敗'
                    f'（{shallow_exc!r}），無法建立快照'
                ) from shallow_exc
        raise RuntimeError(
            f'fake_config 屬性 {key!r} deepcopy 失敗且非 list/dict/set，'
            f'無法建立快照（{exc!r}）'
        ) from exc


_now = datetime.now()
FUTURE = (_now + timedelta(days=30)).strftime('%Y-%m-%d')
FUTURE2 = (_now + timedelta(days=31)).strftime('%Y-%m-%d')

# Even explicit production settings must not select a real config or ledger
# during collection, direct offline test runs or their subprocesses.
for _key in ('EZTRAVEL_REQUIRE_JSON', 'EZTRAVEL_REQUIRE_LEGACY', 'EZTRAVEL_DATA_DIR'):
    os.environ.pop(_key, None)

fake_config = types.ModuleType('config')
fake_config.LINE_CHANNEL_ACCESS_TOKEN = ''
fake_config.LINE_USER_ID = ''
fake_config.GMAIL_USER = ''
fake_config.GMAIL_PASSWORD = ''
fake_config.TO_EMAIL = ''
fake_config.TARGET_PRICE = 4000
fake_config.START_DATE = FUTURE
fake_config.END_DATE = FUTURE2
fake_config.FROM_CITY = 'SPK'
fake_config.TO_CITY = 'TPE'
fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
fake_config.REQUEST_DELAY_SECONDS = 0
fake_config.TELEGRAM_BOT_TOKEN = ''
fake_config.TELEGRAM_CHAT_ID = ''

sys.modules['config'] = fake_config


@contextlib.contextmanager
def _fake_config_snapshot():
    """快照／還原 ``sys.modules['config']`` 與 fake_config 屬性。

    以模組層 sentinel ``_MISSING`` 區分三態——setup 時 ``config`` 不在
    ``sys.modules``（absent）、值為 ``None``、或為模組物件——exit 時依
    setup 當時的狀態精確還原（absent→pop、None→``None``、模組→同一
    物件 ``is``）。快照同時記原物件參照與 deepcopy 值：屬性仍是原物件
    且型別為 list／dict／set 時就地還原內容（list slice-assign、dict
    clear+update、set clear+update），使預先持有的參照見到乾淨狀態——
    僅還原頂層 list／dict／set 本體內容，巢狀可變子物件（depth≥2 持有
    參照）不還原；屬性被整體替換（或刪除）時才指派還原。新增屬性刪除、
    被刪屬性還原，例外路徑（context manager 內 raise）亦還原。快照於
    yield 前完整建立：任一屬性 deepcopy 失敗時，list／dict／set 改取
    enter 時的獨立淺拷貝（頂層獨立、元素共享，同上頂層限定），其餘型別
    拋含屬性名的例外中斷於測試體執行前，不留半套快照、亦不改動
    sys.modules 或既有屬性。還原中單一 entry 拋例外時仍嘗試其餘屬性與
    sys.modules 身份還原，全部嘗試後再拋出第一個例外。
    """
    saved_entry = _MISSING if 'config' not in sys.modules else sys.modules['config']
    modules = []
    seen = set()
    for candidate in (saved_entry, fake_config):
        if candidate is _MISSING or candidate is None:
            continue
        if id(candidate) in seen:
            continue
        try:
            vars(candidate)
        except Exception:
            continue
        seen.add(id(candidate))
        modules.append(candidate)
    snapshots = [
        (module, {key: (value, _copy(value, key)) for key, value in vars(module).items()})
        for module in modules
    ]
    try:
        yield
    finally:
        # 單一 entry 還原失敗不跳過其餘屬性與 sys.modules 身份還原；
        # 全部嘗試後再拋第一個例外（正常路徑行為不變）。
        first_restore_error = None

        def _record_restore_error(exc):
            nonlocal first_restore_error
            if first_restore_error is None:
                first_restore_error = exc

        try:
            for module, snapshot in snapshots:
                module_dict = vars(module)
                for key in list(module_dict):
                    if key not in snapshot:
                        try:
                            del module_dict[key]
                        except Exception as exc:
                            _record_restore_error(exc)
                for key, (original, copied) in snapshot.items():
                    try:
                        # 先把還原內容物化為獨立清單，再就地操作原容器：
                        # 即使 payload 與原物件同源，也不得先 clear 再發現
                        # 來源已空。
                        if isinstance(original, list):
                            payload = list(_copy(copied, key))
                            original[:] = payload
                            if module_dict.get(key, _MISSING) is not original:
                                module_dict[key] = original
                        elif isinstance(original, dict):
                            payload_items = list(_copy(copied, key).items())
                            original.clear()
                            original.update(payload_items)
                            if module_dict.get(key, _MISSING) is not original:
                                module_dict[key] = original
                        elif isinstance(original, set):
                            payload = list(_copy(copied, key))
                            original.clear()
                            original.update(payload)
                            if module_dict.get(key, _MISSING) is not original:
                                module_dict[key] = original
                        else:
                            module_dict[key] = _copy(copied, key)
                    except Exception as exc:
                        _record_restore_error(exc)
        finally:
            if saved_entry is _MISSING:
                sys.modules.pop('config', None)
            else:
                sys.modules['config'] = saved_entry
        if first_restore_error is not None:
            raise first_restore_error


_LOOPBACK_NAMES = {
    'localhost',
    'localhost.localdomain',
    'ip6-localhost',
    'ip6-loopback',
}


def _is_loopback_host(host):
    # host=None（bind 通配）與空字串（本機）視為 loopback 放行；
    # IP 字面值以 is_loopback 判斷（含 IPv6 scope-id 先去 scope 再判）；
    # 名稱只放行已知 loopback 精確名稱（不含 *.localhost 萬用後綴），
    # 其餘外部 DNS 名稱在解析前即阻斷（不實際查詢 DNS）。
    if host is None:
        return True
    if isinstance(host, bytes):
        try:
            host = host.decode('ascii')
        except Exception:
            return False
    if not isinstance(host, str):
        return False
    if host == '':
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except Exception:
        pass
    if '%' in host:
        try:
            return ipaddress.ip_address(host.split('%', 1)[0]).is_loopback
        except Exception:
            pass
    name = host.lower().rstrip('.').split('%', 1)[0]
    return name in _LOOPBACK_NAMES


def _is_loopback_ip(value):
    # 結果驗證用：字串／bytes 的 IP（含 scope-id）才算 loopback；名稱不算。
    if isinstance(value, bytes):
        try:
            value = value.decode('ascii')
        except Exception:
            return False
    if not isinstance(value, str):
        return False
    try:
        return ipaddress.ip_address(value).is_loopback
    except Exception:
        pass
    if '%' in value:
        try:
            return ipaddress.ip_address(value.split('%', 1)[0]).is_loopback
        except Exception:
            return False
    return False


def _extract_host(address):
    if isinstance(address, tuple):
        return address[0] if address else None
    return address


def _is_allowed_address(sock, address):
    if getattr(sock, 'family', None) == socket.AF_UNIX:
        return True
    return _is_loopback_host(_extract_host(address))


def _verify_getaddrinfo_result(result):
    # 委派真實函式後逐項驗證 sockaddr IP：hosts 污染把 localhost 指向
    # 外部 IP 時亦拒絕（fail-closed）。結構不符預期同樣拒絕。
    try:
        entries = list(result)
    except Exception:
        raise OSError('network disabled') from None
    for entry in entries:
        try:
            sockaddr = entry[4]
        except Exception:
            raise OSError('network disabled') from None
        if isinstance(sockaddr, (tuple, list)):
            if not sockaddr:
                raise OSError('network disabled')
            ip = sockaddr[0]
        elif isinstance(sockaddr, (str, bytes)):
            ip = sockaddr
        else:
            raise OSError('network disabled')
        if not _is_loopback_ip(ip):
            raise OSError('network disabled')
    return result


@contextlib.contextmanager
def _network_guard(real_connect=None, real_connect_ex=None, real_sendto=None,
                   real_sendmsg=None, real_sendmsg_afalg=None,
                   real_getaddrinfo=None, real_gethostbyname=None,
                   real_gethostbyname_ex=None, real_gethostbyaddr=None,
                   real_getnameinfo=None):
    """可注入 ``real_*`` 的網路守門 context manager（可巢狀）。

    enter 時保存當下 9+ 個 socket 屬性（connect／connect_ex／sendto／
    sendmsg／sendmsg_afalg（平台提供時）／getaddrinfo／gethostbyname／
    gethostbyname_ex／gethostbyaddr／getnameinfo），換上 guarded 版本；
    exit 時精確還原 enter 時的值（``is``），故可在 session 守門之上再疊
    測試 stub 守門。未注入的 ``real_*`` 以 enter 當下的屬性為委派對象。

    殘餘限制：安裝前已以 ``from socket import ...`` 保存舊函式參照的
    呼叫端無法攔截；connect_ex 對非 loopback 目標拋 ``OSError`` 而非
    回傳 errno（fail-closed 取捨）；sendmsg_afalg 無目的地址參數，僅
    委派原函式。getaddrinfo／gethostbyname(_ex) 委派後逐項驗證回傳 IP
    必須 loopback，否則拋 ``OSError('network disabled')``。
    """
    specs = [
        (socket.socket, 'connect', real_connect),
        (socket.socket, 'connect_ex', real_connect_ex),
        (socket.socket, 'sendto', real_sendto),
        (socket.socket, 'sendmsg', real_sendmsg),
        (socket.socket, 'sendmsg_afalg', real_sendmsg_afalg),
        (socket, 'getaddrinfo', real_getaddrinfo),
        (socket, 'gethostbyname', real_gethostbyname),
        (socket, 'gethostbyname_ex', real_gethostbyname_ex),
        (socket, 'gethostbyaddr', real_gethostbyaddr),
        (socket, 'getnameinfo', real_getnameinfo),
    ]
    saved = []
    effective = {}
    for obj, name, injected in specs:
        current = getattr(obj, name, _MISSING)
        saved.append((obj, name, current))
        effective[name] = injected if injected is not None else current
    _real_connect = effective['connect']
    _real_connect_ex = effective['connect_ex']
    _real_sendto = effective['sendto']
    _real_sendmsg = effective['sendmsg']
    _real_sendmsg_afalg = effective['sendmsg_afalg']
    _real_getaddrinfo = effective['getaddrinfo']
    _real_gethostbyname = effective['gethostbyname']
    _real_gethostbyname_ex = effective['gethostbyname_ex']
    _real_gethostbyaddr = effective['gethostbyaddr']
    _real_getnameinfo = effective['getnameinfo']

    def _guarded_connect(sock, address):
        if not _is_allowed_address(sock, address):
            raise OSError('network disabled')
        return _real_connect(sock, address)

    def _guarded_connect_ex(sock, address):
        if not _is_allowed_address(sock, address):
            raise OSError('network disabled')
        return _real_connect_ex(sock, address)

    def _guarded_sendto(sock, data, *args):
        # sendto(data, addr) 或 sendto(data, flags, addr)；無法解析的
        # 形式委派原函式自然報錯。
        if len(args) == 1:
            address = args[0]
        elif len(args) == 2:
            address = args[1]
        else:
            return _real_sendto(sock, data, *args)
        if not _is_allowed_address(sock, address):
            raise OSError('network disabled')
        return _real_sendto(sock, data, *args)

    def _guarded_sendmsg(sock, buffers, ancdata=(), flags=0, address=None):
        # address=None 表示已連線 socket，交由原函式自然處理／報錯。
        if address is not None and not _is_allowed_address(sock, address):
            raise OSError('network disabled')
        return _real_sendmsg(sock, buffers, ancdata, flags, address)

    def _guarded_sendmsg_afalg(sock, *args, **kwargs):
        return _real_sendmsg_afalg(sock, *args, **kwargs)

    def _guarded_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if not _is_loopback_host(host):
            raise OSError('network disabled')
        result = _real_getaddrinfo(host, port, family, type, proto, flags)
        return _verify_getaddrinfo_result(result)

    # gethostbyname* 不經 socket.getaddrinfo（CPython 層直呼系統解析），
    # 故一併以同一 loopback 規則守門，避免 DNS 查詢繞過；委派後驗證
    # 回傳 IP 必須 loopback（防 hosts 污染）。
    def _guarded_gethostbyname(hostname):
        if not _is_loopback_host(hostname):
            raise OSError('network disabled')
        result = _real_gethostbyname(hostname)
        if not _is_loopback_ip(result):
            raise OSError('network disabled')
        return result

    def _guarded_gethostbyname_ex(hostname):
        if not _is_loopback_host(hostname):
            raise OSError('network disabled')
        result = _real_gethostbyname_ex(hostname)
        try:
            ip_list = result[2]
        except Exception:
            raise OSError('network disabled') from None
        for ip in ip_list:
            if not _is_loopback_ip(ip):
                raise OSError('network disabled')
        return result

    def _guarded_gethostbyaddr(ip):
        if not _is_loopback_host(ip):
            raise OSError('network disabled')
        return _real_gethostbyaddr(ip)

    # getnameinfo 簽名為 (sockaddr, flags)：AF_INET 為 (host, port)、
    # AF_INET6 為 (host, port, flowinfo, scopeid)，故取 sockaddr[0] 為 IP／名稱；
    # sockaddr 為 None、host 為 None 或 AF_UNIX 路徑字串（非 tuple）視為放行，交由原函式處理。
    def _guarded_getnameinfo(sockaddr, flags):
        if sockaddr is None:
            return _real_getnameinfo(sockaddr, flags)
        if not isinstance(sockaddr, tuple):
            return _real_getnameinfo(sockaddr, flags)
        host = sockaddr[0] if sockaddr else None
        if host is None:
            return _real_getnameinfo(sockaddr, flags)
        if isinstance(host, bytes):
            try:
                host_check = host.decode('ascii')
            except Exception:
                raise OSError('network disabled') from None
        elif isinstance(host, str):
            host_check = host
        else:
            raise OSError('network disabled')
        # 去除 IPv6 scope id（如 fe80::1%eth0）後再判斷是否 loopback。
        host_check = host_check.split('%', 1)[0]
        if not _is_loopback_host(host_check):
            raise OSError('network disabled')
        return _real_getnameinfo(sockaddr, flags)

    guarded = {
        'connect': _guarded_connect,
        'connect_ex': _guarded_connect_ex,
        'sendto': _guarded_sendto,
        'sendmsg': _guarded_sendmsg,
        'sendmsg_afalg': _guarded_sendmsg_afalg,
        'getaddrinfo': _guarded_getaddrinfo,
        'gethostbyname': _guarded_gethostbyname,
        'gethostbyname_ex': _guarded_gethostbyname_ex,
        'gethostbyaddr': _guarded_gethostbyaddr,
        'getnameinfo': _guarded_getnameinfo,
    }
    installed = []
    for obj, name, _current in saved:
        if effective[name] is _MISSING:
            continue
        setattr(obj, name, guarded[name])
        installed.append((obj, name))
    try:
        yield effective
    finally:
        saved_by_key = {(id(obj), name): current for obj, name, current in saved}
        for obj, name in installed:
            current = saved_by_key[(id(obj), name)]
            if current is _MISSING:
                try:
                    delattr(obj, name)
                except AttributeError:
                    pass
            else:
                setattr(obj, name, current)


_PROXY_ENV_NAMES = {'http_proxy', 'https_proxy', 'all_proxy', 'ftp_proxy'}
_SESSION_GUARD_STATE_ATTR = '_eztravel_session_network_guard_state'


def _snapshot_proxy_env():
    return {key: value for key, value in os.environ.items()
            if key.lower() in _PROXY_ENV_NAMES}


def _clear_proxy_env():
    for key in list(os.environ):
        if key.lower() in _PROXY_ENV_NAMES:
            del os.environ[key]


def _restore_proxy_env(saved_proxy):
    _clear_proxy_env()
    os.environ.update(saved_proxy)


def _install_session_guard():
    """冪等安裝 session 守門：已安裝時不再包一層。

    狀態存於 socket 模組屬性，故直接以 importlib 載入本檔副本的路徑
    （meta-test 直接執行轉交、其他測試檔補載）共用同一份狀態，不會
    重複安裝；任一成功載入的副本其 ``pytest_sessionfinish`` 皆可還原。
    """
    if getattr(socket, _SESSION_GUARD_STATE_ATTR, None) is not None:
        return False
    saved_proxy = _snapshot_proxy_env()
    guard = _network_guard()
    guard.__enter__()
    _clear_proxy_env()
    setattr(socket, _SESSION_GUARD_STATE_ATTR,
            {'guard': guard, 'proxy': saved_proxy})
    return True


def _restore_session_guard():
    state = getattr(socket, _SESSION_GUARD_STATE_ATTR, None)
    if state is None:
        return False
    try:
        delattr(socket, _SESSION_GUARD_STATE_ATTR)
    except AttributeError:
        pass
    try:
        state['guard'].__exit__(None, None, None)
    finally:
        _restore_proxy_env(state['proxy'])
    return True


# conftest import 時即安裝（涵蓋 collection／import 期）；sessionstart
# 備援供同一行程第二次 pytest.main（模組已快取、import 不重跑）時重裝。
_install_session_guard()


def pytest_sessionstart(session):
    _install_session_guard()


def pytest_sessionfinish(session, exitstatus):
    _restore_session_guard()


# H2 defense-in-depth: autouse fixture snapshots/restores requests.post per test, so a
# mock leaked by a failing test cannot pollute later tests in either module (redundant
# with test_scraper.py's local fixture under pytest; harmless for state_util tests).
if pytest is not None:

    @pytest.fixture(autouse=True)
    def _snapshot_fake_config_each_test():
        # F12：逐測快照／還原 fake_config，避免某測改了 TARGET_PRICE／
        # RESOURCE_TYPES 等屬性外洩到後續測試；細節見 _fake_config_snapshot。
        # 與測試內既有手動 _save_attrs/_restore_attrs 相容：手動還原本可
        # 互相獨立，autouse 僅在每測結束時把整個模組還原到測試開始前狀態。
        with _fake_config_snapshot():
            yield

    @pytest.fixture(autouse=True)
    def _restore_requests_post_after_each_test():
        _real_post_snapshot = requests.post
        try:
            yield
        finally:
            requests.post = _real_post_snapshot

    @pytest.fixture(autouse=True)
    def _restore_scraper_state_globals_after_each_test():
        # P2 defense-in-depth（比照 requests.post 快照）：僅在 scraper 已載入時
        # 快照 STATE_FILE／try_acquire_lock／REQUEST_LEDGER_FILE／DAILY_REQUEST_BUDGET
        # 並逐測還原，避免失敗測試殘留的 stub 或暫存路徑污染後續測試；未載入時
        # 不 import（避免無謂副作用），函式內才 import scraper 的測試由其自身還原涵蓋。
        # 與 test_scraper.py 既有手動還原相容：還原的是測試開始前的值（同一物件），
        # 不改變測試內語意。
        scraper_mod = sys.modules.get('scraper')
        if scraper_mod is None:
            yield
            return
        saved_state = getattr(scraper_mod, 'STATE_FILE', _MISSING)
        saved_lock = getattr(scraper_mod, 'try_acquire_lock', _MISSING)
        saved_ledger = getattr(scraper_mod, 'REQUEST_LEDGER_FILE', _MISSING)
        saved_budget = getattr(scraper_mod, 'DAILY_REQUEST_BUDGET', _MISSING)
        try:
            yield
        finally:
            if saved_state is _MISSING:
                vars(scraper_mod).pop('STATE_FILE', None)
            else:
                scraper_mod.STATE_FILE = saved_state
            if saved_lock is _MISSING:
                vars(scraper_mod).pop('try_acquire_lock', None)
            else:
                scraper_mod.try_acquire_lock = saved_lock
            if saved_ledger is _MISSING:
                vars(scraper_mod).pop('REQUEST_LEDGER_FILE', None)
            else:
                scraper_mod.REQUEST_LEDGER_FILE = saved_ledger
            if saved_budget is _MISSING:
                vars(scraper_mod).pop('DAILY_REQUEST_BUDGET', None)
            else:
                scraper_mod.DAILY_REQUEST_BUDGET = saved_budget

    @pytest.fixture(autouse=True)
    def _restore_environ_after_each_test():
        # 逐測快照／還原 os.environ：測試內新增／改寫／刪除的環境變數
        # 不外洩到後續測試（測試開始前的狀態即基準，含 import 期設定）。
        # 還原在 finally 執行，測試失敗／拋例外亦還原。
        saved_environ = dict(os.environ)
        try:
            yield
        finally:
            for key in list(os.environ):
                if key not in saved_environ:
                    del os.environ[key]
            for key, value in saved_environ.items():
                if os.environ.get(key) != value:
                    os.environ[key] = value

    @pytest.fixture(autouse=True)
    def _restore_sanitize_util_globals_after_each_test():
        # 比照 scraper 全域快照：僅在 sanitize_util 已載入時快照其
        # config 追蹤全域（_config_fail_key／_config_ok_key／
        # _config_reload_fail_key／_config_origin／_config_origin_module／
        # _last_good_config_module）並逐測還原，避免失敗測試殘留的
        # 快取鍵或最後可用模組污染後續測試；未載入時不 import（避免
        # 無謂副作用）。還原在 finally 執行，測試失敗亦還原。
        sanitize_mod = sys.modules.get('sanitize_util')
        if sanitize_mod is None:
            yield
            return
        saved_values = {
            name: getattr(sanitize_mod, name, _MISSING)
            for name in (
                '_config_fail_key',
                '_config_ok_key',
                '_config_reload_fail_key',
                '_config_origin',
                '_config_origin_module',
                '_last_good_config_module',
            )
        }
        try:
            yield
        finally:
            for name, saved_value in saved_values.items():
                if saved_value is _MISSING:
                    vars(sanitize_mod).pop(name, None)
                else:
                    setattr(sanitize_mod, name, saved_value)
