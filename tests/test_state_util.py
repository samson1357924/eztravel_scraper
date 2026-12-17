# -*- coding: utf-8 -*-
"""state_util.py + 經其改寫的 scraper.save_state／run_schedule 介面的離線測試。

用法：
    python3 tests/test_state_util.py     # 直接執行（離線，不需真實 config.py）
另可用 pytest 執行（tests/conftest.py 在收集前安裝共用假 config）。
"""
import sys
import os
import io
import json
import contextlib
import errno
import stat
import shutil
import tempfile
import multiprocessing
from datetime import datetime, timedelta

# Repository root
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

# 共用假 config 由 tests/conftest.py 在收集前安裝；直接執行本檔時 pytest
# 不會載入 conftest，故僅在尚未安裝時補載（模式與 tests/test_scraper.py 相同）。
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
if 'config' not in sys.modules:
    import conftest  # noqa: F401,E402

import scraper  # noqa: E402
import state_util  # noqa: E402


def _tmp():
    return tempfile.mkdtemp(prefix='state_util_test_')


def _cleanup(d):
    shutil.rmtree(d, ignore_errors=True)


def _increment(cur):
    return {**cur, 'n': cur['n'] + 1}


def remove_key_strict(key):
    # 本地嚴格等價版 mutator（Stage2b 改抽取 README 版；規格：notified 非 dict →
    # ValueError、目標鍵不在 → ValueError（含「未執行」字樣）、否則回刪鍵後的完整 state）
    def mutator(state):
        notified = state.get('notified')
        if not isinstance(notified, dict):
            raise ValueError('notified 缺失或非物件，拒絕修改（未寫入）')
        if key not in notified:
            raise ValueError(f'目標鍵不存在，未執行刪除: {key}')
        new_notified = dict(notified)
        del new_notified[key]
        return {**state, 'notified': new_notified}
    return mutator


def clear_notified_strict():
    # 本地嚴格等價版 mutator（Stage2b 改抽取 README 版；規格：notified 非 dict →
    # ValueError、已空 → ValueError、否則 notified={} 且其餘鍵原樣保留）
    def mutator(state):
        notified = state.get('notified')
        if not isinstance(notified, dict):
            raise ValueError('notified 缺失或非物件，拒絕修改（未寫入）')
        if not notified:
            raise ValueError('notified 原已為空，無可清除，未執行')
        return {**state, 'notified': {}}
    return mutator


def _concurrent_worker(state_path, worker_id, count):
    for i in range(count):
        key = f'w{worker_id}_{i}'

        def mutator(cur, key=key):
            cur[key] = worker_id * 1000 + i
            return cur

        state_util.update_state(state_path, mutator)


def test_concurrent_writers_all_keys_survive():
    # C5 回歸：6 行程 × 20 個唯一鍵併發 update_state，鎖內重讀不得互相覆蓋
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        ctx = multiprocessing.get_context('fork')
        procs = [ctx.Process(target=_concurrent_worker, args=(state_path, w, 20))
                 for w in range(6)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(timeout=30)
        for p in procs:
            assert p.exitcode == 0, f'worker exitcode={p.exitcode}'
        with open(state_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        assert len(data) == 120
        for w in range(6):
            for i in range(20):
                assert data[f'w{w}_{i}'] == w * 1000 + i
    finally:
        _cleanup(d)


def test_update_state_mutator_sees_fresh_current():
    # 鎖內重讀：連續兩次遞增必須看到上一次的結果（5 → 7），證明非舊快照
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'n': 5}, f)
        state_util.update_state(state_path, _increment)
        state_util.update_state(state_path, _increment)
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == {'n': 7}
    finally:
        _cleanup(d)


def test_save_state_notified_union_with_external_update():
    # scraper 層：load_state 後外部行程更新 notified，save_state（舊快照）
    # 不得把外部的新 notified 鍵蓋掉——聯集合併後三個鍵都要在（航線鍵、未來日期）
    d = _tmp()
    real_state = scraper.STATE_FILE
    _dates = [(datetime.now() + timedelta(days=30 + i)).strftime('%Y-%m-%d') for i in range(3)]
    _k1, _k2, _k3 = (scraper.dedup_key(_d) for _d in _dates)
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {_k1: 4000.0}}, f)
        stale = scraper.load_state()  # 抓舊快照

        def external(cur):
            cur.setdefault('notified', {})[_k3] = 3000.0
            return cur

        state_util.update_state(state_path, external)
        stale['notified'][_k2] = 3500.0
        scraper.save_state(stale)
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['notified'] == {_k1: 4000.0, _k2: 3500.0, _k3: 3000.0}
        assert merged['version'] == 2
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_save_state_last_failure_alert_freshness_max():
    # T1：外部較新的 last_failure_alert 不得被舊快照 save_state 回退；
    # 兩側皆為有限數值時取 max，否則維持 state 覆蓋
    d = _tmp()
    real_state = scraper.STATE_FILE
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'last_failure_alert': 999999}, f)
        scraper.save_state({'last_failure_alert': 100})
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f)['last_failure_alert'] == 999999
        # 較新的 state 值照常勝出
        scraper.save_state({'last_failure_alert': 1000000})
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f)['last_failure_alert'] == 1000000
        # 非數值 state 值不適用 max 規則，維持覆蓋語意
        scraper.save_state({'last_failure_alert': 'bogus'})
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f)['last_failure_alert'] == 'bogus'
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_save_state_merge_one_side_invalid_takes_valid():
    # 同鍵僅一側價格有效：取有效側（無效側為字串/bool/0/負數皆不採用）
    d = _tmp()
    real_state = scraper.STATE_FILE
    future = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')
    key = scraper.dedup_key(future)
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        for file_val, save_val, expected in (
                ('abc', 3000.0, 3000.0),   # 檔內無效、save 有效
                (4000.0, 'abc', 4000.0),   # 檔內有效、save 無效
                (True, 2500.0, 2500.0),    # bool 價格無效
                (2000.0, 0, 2000.0),       # 0 價格無效
                (-5, 2600.0, 2600.0)):     # 負價無效
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump({'notified': {key: file_val}}, f)
            scraper.save_state({'notified': {key: save_val}})
            with open(state_path, 'r', encoding='utf-8') as f:
                merged = json.load(f)
            assert merged['notified'][key] == expected, (file_val, save_val)
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_save_state_merge_both_invalid_drops_key():
    # 同鍵兩側皆無效：捨棄該鍵（不寫入狀態檔）
    d = _tmp()
    real_state = scraper.STATE_FILE
    future = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')
    future2 = (datetime.now() + timedelta(days=31)).strftime('%Y-%m-%d')
    key = scraper.dedup_key(future)
    other_key = scraper.dedup_key(future2)
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        for file_val, save_val in (('abc', True), (0, -5), (None, 'bogus')):
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump({'notified': {key: file_val, other_key: 1234.0}}, f)
            scraper.save_state({'notified': {key: save_val}})
            with open(state_path, 'r', encoding='utf-8') as f:
                merged = json.load(f)
            assert key not in merged['notified'], (file_val, save_val)
            assert merged['notified'][other_key] == 1234.0
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_save_state_merge_past_date_key_pruned():
    # 明確過去日期鍵（2000-01-01）不論在哪一側出現，合併後皆 pruning
    d = _tmp()
    real_state = scraper.STATE_FILE
    future = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')
    past_key = scraper.dedup_key('2000-01-01')
    future_key = scraper.dedup_key(future)
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {past_key: 1000.0, future_key: 4000.0}}, f)
        scraper.save_state({'notified': {past_key: 900.0, future_key: 3900.0}})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert past_key not in merged['notified']
        assert merged['notified'][future_key] == 3900.0
        # 僅 save 側帶過去鍵時同樣捨棄
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {future_key: 4000.0}}, f)
        scraper.save_state({'notified': {past_key: 800.0}})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert past_key not in merged['notified']
        assert merged['notified'][future_key] == 4000.0
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_save_state_merge_preserves_other_route_key():
    # 航線變更：舊航線鍵在新航線 save 後仍保留（讀回狀態檔驗證聯集合併）
    d = _tmp()
    real_state = scraper.STATE_FILE
    future = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')
    old_key = f'SPK->TPE|{future}'
    new_key = f'SPK->OSA|{future}'
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {old_key: 3999.0}}, f)
        scraper.save_state({'notified': {new_key: 3999.0}})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['notified'][old_key] == 3999.0
        assert merged['notified'][new_key] == 3999.0
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_save_state_merge_version_not_downgraded_and_bool_invalid():
    # 既有 int version>=2 不得降級（99 保留）；bool version 不算有效 int；
    # 兩側皆無有效 >=2 時 notified 存在即設 2
    d = _tmp()
    real_state = scraper.STATE_FILE
    future = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')
    key = scraper.dedup_key(future)
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        cases = (
            # (檔內 state, save 參數, 期望 version)
            ({'version': 99, 'notified': {key: 4000.0}}, {'version': 2, 'notified': {key: 3500.0}}, 99),
            ({'version': 2, 'notified': {key: 4000.0}}, {'version': 99, 'notified': {key: 3500.0}}, 99),
            ({'version': 99, 'notified': {key: 4000.0}}, {'notified': {key: 3500.0}}, 99),
            ({'version': True, 'notified': {key: 4000.0}}, {'notified': {key: 3500.0}}, 2),
            ({'notified': {key: 4000.0}}, {'version': True, 'notified': {key: 3500.0}}, 2),
            ({'notified': {key: 4000.0}}, {'version': 1, 'notified': {key: 3500.0}}, 2),
        )
        for file_state, save_arg, expected in cases:
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump(file_state, f)
            scraper.save_state(save_arg)
            with open(state_path, 'r', encoding='utf-8') as f:
                merged = json.load(f)
            assert merged['version'] == expected, (file_state, save_arg)
            assert not isinstance(merged['version'], bool)
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_save_state_merge_notified_keys_sorted():
    # 聯集鍵以 sorted(str 鍵) 迭代：寫回檔案的 notified 鍵順序確定（字典載入後順序即檔案順序）
    d = _tmp()
    real_state = scraper.STATE_FILE
    dates = [(datetime.now() + timedelta(days=30 + i)).strftime('%Y-%m-%d') for i in range(3)]
    keys = [scraper.dedup_key(dt) for dt in dates]
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {keys[2]: 3000.0, keys[0]: 3200.0}}, f)
        scraper.save_state({'notified': {keys[1]: 3100.0}})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert list(merged['notified'].keys()) == sorted(keys)
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_symlink_tmp_attack_does_not_truncate_victim():
    # F7 回歸：預植 <state>.tmp → victim 的 symlink，儲存不得跟隨截斷 victim
    d = _tmp()
    real_state = scraper.STATE_FILE
    try:
        state_path = os.path.join(d, 'state.json')
        scraper.STATE_FILE = state_path
        victim = os.path.join(d, 'victim.txt')
        with open(victim, 'w', encoding='utf-8') as f:
            f.write('VICTIM')
        os.symlink(victim, state_path + '.tmp')
        _key = scraper.dedup_key((datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d'))
        scraper.save_state({'notified': {_key: 4000}})
        with open(victim, 'r', encoding='utf-8') as f:
            assert f.read() == 'VICTIM'
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == {'notified': {_key: 4000}, 'version': 2}
    finally:
        scraper.STATE_FILE = real_state
        _cleanup(d)


def test_atomic_write_and_update_state_mode_0600():
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        state_util.atomic_write_json(state_path, {'a': 1})
        assert stat.S_IMODE(os.stat(state_path).st_mode) == 0o600
        state_util.update_state(state_path, lambda cur: {**cur, 'b': 2})
        assert stat.S_IMODE(os.stat(state_path).st_mode) == 0o600
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == {'a': 1, 'b': 2}
    finally:
        _cleanup(d)


def test_try_acquire_lock_singleton_semantics():
    if state_util.fcntl is None:
        return  # 無 fcntl 的平台退化為無互斥，略過
    d = _tmp()
    fd1 = fd3 = None
    try:
        state_path = os.path.join(d, 'state.json')
        fd1 = state_util.try_acquire_lock(state_path)
        assert fd1 is not None
        assert state_util.try_acquire_lock(state_path) is None
        os.close(fd1)
        fd1 = None
        fd3 = state_util.try_acquire_lock(state_path)
        assert fd3 is not None
    finally:
        for fd in (fd1, fd3):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        _cleanup(d)


def test_try_acquire_lock_flock_keyboard_interrupt_closes_fd():
    # flock 拋 KeyboardInterrupt（BaseException）→ KI 穿透且未移交 fd 已關；
    # 僅「事後可重取」不足以證明清理，須以 close 記錄含該 fd 斷言
    if state_util.fcntl is None:
        return  # 無 fcntl 的平台退化為無互斥，略過
    d = _tmp()
    real_flock = state_util.fcntl.flock
    real_close = os.close
    seen = {}
    closed = []
    ownership_released = {}

    def raising_flock(fd, operation):
        seen['fd'] = fd
        raise KeyboardInterrupt

    def tracking_close(fd):
        closed.append(fd)
        result = real_close(fd)
        ownership_released[fd] = True
        return result

    try:
        state_path = os.path.join(d, 'state.json')
        state_util.fcntl.flock = raising_flock
        os.close = tracking_close
        try:
            try:
                state_util.try_acquire_lock(state_path)
                raise AssertionError('flock 拋 KeyboardInterrupt 應穿透')
            except KeyboardInterrupt:
                pass
        finally:
            state_util.fcntl.flock = real_flock
            os.close = real_close
        assert seen.get('fd') is not None
        assert closed.count(seen['fd']) == 1
        assert ownership_released.get(seen['fd']) is True
    finally:
        state_util.fcntl.flock = real_flock
        os.close = real_close
        # 僅在所有权未釋放（真實 close 未成功）時才補清理，避免 fd 數字重用後被誤關
        if seen.get('fd') is not None and not ownership_released.get(seen['fd'], False):
            try:
                real_close(seen['fd'])
            except OSError:
                pass
        _cleanup(d)


def test_try_acquire_lock_flock_runtime_error_closes_fd():
    # flock 拋 RuntimeError（非 OSError）→ 穿透且未移交 fd 已關
    if state_util.fcntl is None:
        return  # 無 fcntl 的平台退化為無互斥，略過
    d = _tmp()
    real_flock = state_util.fcntl.flock
    real_close = os.close
    seen = {}
    closed = []
    ownership_released = {}

    def raising_flock(fd, operation):
        seen['fd'] = fd
        raise RuntimeError('flock boom')

    def tracking_close(fd):
        closed.append(fd)
        result = real_close(fd)
        ownership_released[fd] = True
        return result

    try:
        state_path = os.path.join(d, 'state.json')
        state_util.fcntl.flock = raising_flock
        os.close = tracking_close
        try:
            try:
                state_util.try_acquire_lock(state_path)
                raise AssertionError('flock 拋 RuntimeError 應穿透')
            except RuntimeError:
                pass
        finally:
            state_util.fcntl.flock = real_flock
            os.close = real_close
        assert seen.get('fd') is not None
        assert closed.count(seen['fd']) == 1
        assert ownership_released.get(seen['fd']) is True
    finally:
        state_util.fcntl.flock = real_flock
        os.close = real_close
        # 僅在所有权未釋放（真實 close 未成功）時才補清理，避免 fd 數字重用後被誤關
        if seen.get('fd') is not None and not ownership_released.get(seen['fd'], False):
            try:
                real_close(seen['fd'])
            except OSError:
                pass
        _cleanup(d)


def test_try_acquire_lock_flock_acquired_then_keyboard_interrupt_closes_and_reacquires():
    # flock 真取得後拋 KeyboardInterrupt（模擬授權窗口中斷）→ KI 穿透、
    # fd 已關（close 記錄含該 fd），且事後可重新取得鎖
    if state_util.fcntl is None:
        return  # 無 fcntl 的平台退化為無互斥，略過
    d = _tmp()
    real_flock = state_util.fcntl.flock
    real_close = os.close
    seen = {}
    closed = []
    ownership_released = {}
    reacquired_fd = None

    def acquiring_then_raising_flock(fd, operation):
        seen['fd'] = fd
        real_flock(fd, operation)
        raise KeyboardInterrupt

    def tracking_close(fd):
        closed.append(fd)
        result = real_close(fd)
        ownership_released[fd] = True
        return result

    try:
        state_path = os.path.join(d, 'state.json')
        state_util.fcntl.flock = acquiring_then_raising_flock
        os.close = tracking_close
        try:
            try:
                state_util.try_acquire_lock(state_path)
                raise AssertionError('flock 取得後拋 KeyboardInterrupt 應穿透')
            except KeyboardInterrupt:
                pass
        finally:
            state_util.fcntl.flock = real_flock
            os.close = real_close
        assert seen.get('fd') is not None
        assert closed.count(seen['fd']) == 1
        assert ownership_released.get(seen['fd']) is True
        reacquired_fd = state_util.try_acquire_lock(state_path)
        assert reacquired_fd is not None
    finally:
        state_util.fcntl.flock = real_flock
        os.close = real_close
        if reacquired_fd is not None:
            try:
                real_close(reacquired_fd)
            except OSError:
                pass
        # 僅在所有权未釋放（真實 close 未成功）時才補清理，避免 fd 數字重用後被誤關
        if seen.get('fd') is not None and not ownership_released.get(seen['fd'], False):
            try:
                real_close(seen['fd'])
            except OSError:
                pass
        _cleanup(d)


def test_try_acquire_lock_eagain_close_failure_returns_none():
    # flock 拋 OSError(EAGAIN) 且清理的 os.close 對該 fd 拋 OSError →
    # 回傳 None（Busy 映射不被 close 例外遮蔽）；舊碼在此會穿透 close 例外
    if state_util.fcntl is None:
        return  # 無 fcntl 的平台退化為無互斥，略過
    d = _tmp()
    real_flock = state_util.fcntl.flock
    real_close = os.close
    seen = {}
    close_attempts = []

    def busy_flock(fd, operation):
        seen['fd'] = fd
        raise OSError(errno.EAGAIN, 'busy')

    def failing_close(fd):
        close_attempts.append(fd)
        if fd == seen.get('fd'):
            raise OSError('close boom')
        return real_close(fd)

    try:
        state_path = os.path.join(d, 'state.json')
        state_util.fcntl.flock = busy_flock
        os.close = failing_close
        try:
            result = state_util.try_acquire_lock(state_path)
        finally:
            state_util.fcntl.flock = real_flock
            os.close = real_close
        assert result is None
        assert seen.get('fd') is not None
        assert close_attempts.count(seen['fd']) == 1
    finally:
        state_util.fcntl.flock = real_flock
        os.close = real_close
        # failing_close 未委派真實關閉，fd 仍開著；還原後以真實 close 收尾避免洩漏
        if seen.get('fd') is not None:
            try:
                real_close(seen['fd'])
            except OSError:
                pass
        _cleanup(d)


def test_try_acquire_lock_non_eagain_close_failure_preserves_original():
    # flock 拋非 EAGAIN 的 OSError(EIO) 且清理的 os.close 也拋 OSError →
    # 原 EIO 穿透不被 close 例外遮蔽
    if state_util.fcntl is None:
        return  # 無 fcntl 的平台退化為無互斥，略過
    d = _tmp()
    real_flock = state_util.fcntl.flock
    real_close = os.close
    seen = {}
    close_attempts = []

    def io_flock(fd, operation):
        seen['fd'] = fd
        raise OSError(errno.EIO, 'io boom')

    def failing_close(fd):
        close_attempts.append(fd)
        if fd == seen.get('fd'):
            raise OSError('close boom')
        return real_close(fd)

    try:
        state_path = os.path.join(d, 'state.json')
        state_util.fcntl.flock = io_flock
        os.close = failing_close
        try:
            try:
                state_util.try_acquire_lock(state_path)
                raise AssertionError('flock 拋 EIO 應穿透')
            except OSError as e:
                assert e.errno == errno.EIO
        finally:
            state_util.fcntl.flock = real_flock
            os.close = real_close
        assert seen.get('fd') is not None
        assert close_attempts.count(seen['fd']) == 1
    finally:
        state_util.fcntl.flock = real_flock
        os.close = real_close
        # failing_close 未委派真實關閉，fd 仍開著；還原後以真實 close 收尾避免洩漏
        if seen.get('fd') is not None:
            try:
                real_close(seen['fd'])
            except OSError:
                pass
        _cleanup(d)


def test_try_acquire_lock_symlink_lock_file_fails_closed():
    # 預植 symlink 鎖檔 → O_NOFOLLOW 使開啟以 ELOOP 的 OSError fail-closed，
    # 目標檔未被鎖定（事後可對目標檔非阻塞 flock 成功）
    if state_util.fcntl is None:
        return  # 無 fcntl 的平台退化為無互斥，略過
    if not hasattr(os, 'O_NOFOLLOW'):
        return  # 無 O_NOFOLLOW 的平台無法 fail-closed，略過
    d = _tmp()
    victim_fd = None
    try:
        state_path = os.path.join(d, 'state.json')
        victim = os.path.join(d, 'victim.txt')
        with open(victim, 'w', encoding='utf-8') as f:
            f.write('VICTIM')
        os.symlink(victim, state_path + '.run.lock')
        try:
            state_util.try_acquire_lock(state_path)
            raise AssertionError('symlink 鎖檔應拋 OSError (ELOOP)')
        except OSError as e:
            if hasattr(errno, 'ELOOP'):
                assert e.errno == errno.ELOOP
        victim_fd = os.open(victim, os.O_RDWR)
        state_util.fcntl.flock(victim_fd, state_util.fcntl.LOCK_EX | state_util.fcntl.LOCK_NB)
    finally:
        if victim_fd is not None:
            try:
                os.close(victim_fd)
            except OSError:
                pass
        _cleanup(d)


def test_update_state_keeps_legacy_tolerance_for_existing_invalid_state():
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        for raw in (b'not json', b'[1, 2]'):
            with open(state_path, 'wb') as f:
                f.write(raw)
            seen = []

            def mutator(cur):
                seen.append(cur.copy())
                return {**cur, 'ok': True}

            assert state_util.update_state(state_path, mutator) == {'ok': True}
            assert seen == [{}]
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == {'ok': True}
    finally:
        _cleanup(d)


def test_update_state_fail_on_io_error_refuses_existing_invalid_state():
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        for raw in (b'not json', b'[1, 2]'):
            with open(state_path, 'wb') as f:
                f.write(raw)
            called = {'value': False}

            def mutator(cur):
                called['value'] = True
                return {**cur, 'ok': True}

            try:
                state_util.update_state(state_path, mutator, fail_on_io_error=True)
                raise AssertionError('strict update must refuse existing invalid state')
            except ValueError:
                pass
            assert called['value'] is False
            with open(state_path, 'rb') as f:
                assert f.read() == raw
    finally:
        _cleanup(d)


def test_update_state_fail_on_io_error_does_not_treat_dangling_symlink_as_missing_file():
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        os.symlink(os.path.join(d, 'missing-target'), state_path)
        try:
            state_util.update_state(state_path, lambda cur: {**cur, 'ok': True},
                                    fail_on_io_error=True)
            raise AssertionError('an existing dangling symlink must not be replaced')
        except (OSError, ValueError):
            pass
        assert os.path.islink(state_path)
        assert not os.path.exists(os.path.join(d, 'missing-target'))
    finally:
        _cleanup(d)


def test_update_state_fail_on_io_error_refuses_regular_symlink_without_touching_target():
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        target_path = os.path.join(d, 'target.json')
        raw = b'{"safe":true}'
        with open(target_path, 'wb') as f:
            f.write(raw)
        os.symlink(target_path, state_path)
        called = {'value': False}

        def mutator(cur):
            called['value'] = True
            return {**cur, 'changed': True}

        try:
            state_util.update_state(state_path, mutator, fail_on_io_error=True)
            raise AssertionError('strict update must refuse a regular-file symlink')
        except (OSError, ValueError):
            pass
        assert called['value'] is False
        assert os.path.islink(state_path)
        with open(target_path, 'rb') as f:
            assert f.read() == raw
    finally:
        _cleanup(d)


def _strict_update_state_in_child(path, result_pipe):
    try:
        state_util.update_state(path, lambda current: current,
                                fail_on_io_error=True)
    except BaseException as exc:
        result_pipe.send(('error', type(exc).__name__))
    else:
        result_pipe.send(('updated', None))
    finally:
        result_pipe.close()


def test_update_state_fail_on_io_error_rejects_fifo_without_blocking():
    if not hasattr(os, 'mkfifo'):
        return
    d = _tmp()
    process = None
    recv_pipe = send_pipe = None
    try:
        state_path = os.path.join(d, 'state.fifo')
        os.mkfifo(state_path)
        ctx = multiprocessing.get_context('fork')
        recv_pipe, send_pipe = ctx.Pipe(duplex=False)
        process = ctx.Process(target=_strict_update_state_in_child,
                              args=(state_path, send_pipe))
        process.start()
        send_pipe.close()
        send_pipe = None
        process.join(timeout=2)
        assert not process.is_alive(), 'strict state update blocked opening a FIFO'
        assert recv_pipe.poll(), 'strict state update exited without reporting its result'
        outcome, detail = recv_pipe.recv()
        assert outcome == 'error', (outcome, detail)
        assert detail in ('ValueError', 'OSError'), detail
        assert stat.S_ISFIFO(os.stat(state_path).st_mode)
    finally:
        if process is not None and process.is_alive():
            process.terminate()
            process.join(timeout=2)
        if recv_pipe is not None:
            recv_pipe.close()
        if send_pipe is not None:
            send_pipe.close()
        _cleanup(d)


def test_update_state_fail_on_io_error_rejects_nested_duplicate_json_without_mutation():
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        raw = b'{"nested":{"value":1,"value":2}}'
        with open(state_path, 'wb') as f:
            f.write(raw)
        called = {'value': False}

        def mutator(cur):
            called['value'] = True
            return {**cur, 'changed': True}

        try:
            state_util.update_state(state_path, mutator, fail_on_io_error=True)
            raise AssertionError('strict update must reject duplicate object keys')
        except ValueError:
            pass
        assert called['value'] is False
        with open(state_path, 'rb') as f:
            assert f.read() == raw
    finally:
        _cleanup(d)


def test_update_state_fail_on_io_error_preserves_file_when_locked_reread_fails():
    # An I/O error during the locked reread must not invoke the mutator or replace source bytes.
    d = _tmp()
    real_os_open = os.open
    try:
        state_path = os.path.join(d, 'state.json')
        raw = b'{"request_blocked":"http_403","rate_limit_until":1700007200}'
        with open(state_path, 'wb') as f:
            f.write(raw)
        called = {'value': False}

        def failing_open(path, *args, **kwargs):
            if os.fspath(path) == state_path:
                raise OSError(errno.EIO, 'simulated locked reread failure')
            return real_os_open(path, *args, **kwargs)

        def mutator(cur):
            called['value'] = True
            return {**cur, 'replaced': True}

        os.open = failing_open
        try:
            try:
                state_util.update_state(state_path, mutator, fail_on_io_error=True)
                raise AssertionError('locked reread I/O error must propagate')
            except OSError as exc:
                assert exc.errno == errno.EIO
        finally:
            os.open = real_os_open

        assert called['value'] is False
        with open(state_path, 'rb') as f:
            assert f.read() == raw
        # The lock is released on the failure path and a later valid reread can proceed.
        result = state_util.update_state(state_path, lambda cur: {**cur, 'safe': True})
        assert result['safe'] is True
    finally:
        os.open = real_os_open
        _cleanup(d)


def test_update_state_mutator_raises_propagates_and_releases_lock():
    # Phase 4l：mutator 拋 RuntimeError → update_state 向外拋、鎖釋放（後續更新成功）、
    # 狀態檔位元組不變、目錄內無殘留 *.tmp
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'n': 5}, f)
        with open(state_path, 'rb') as f:
            before = f.read()

        def boom(cur):
            raise RuntimeError('mutator boom')

        try:
            state_util.update_state(state_path, boom)
            raise AssertionError('update_state 應向外拋出 RuntimeError')
        except RuntimeError:
            pass
        with open(state_path, 'rb') as f:
            assert f.read() == before
        assert [n for n in os.listdir(d) if n.endswith('.tmp')] == []
        # 鎖已釋放：後續 update_state 須成功（否則此呼叫會 deadlock／失敗）
        result = state_util.update_state(state_path, _increment)
        assert result == {'n': 6}
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == {'n': 6}
    finally:
        _cleanup(d)


def test_atomic_write_json_replace_failure_cleans_tmp():
    # Phase 4l：os.replace 失敗時 atomic_write_json 須清掉臨時檔並重新拋出，目的檔不變
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        with open(state_path, 'w', encoding='utf-8') as f:
            f.write('ORIGINAL')
        real_replace = os.replace

        def failing_replace(src, dst):
            raise OSError('replace boom')

        os.replace = failing_replace
        try:
            try:
                state_util.atomic_write_json(state_path, {'a': 1})
                raise AssertionError('atomic_write_json 應向外拋出 OSError')
            except OSError:
                pass
        finally:
            os.replace = real_replace
        with open(state_path, 'r', encoding='utf-8') as f:
            assert f.read() == 'ORIGINAL'
        assert [n for n in os.listdir(d) if n.endswith('.tmp')] == []
    finally:
        _cleanup(d)


def test_update_state_strict_remove_key_preserves_all_siblings():
    # P2-2a T1：嚴格刪單鍵保留全部兄弟鍵（version 2/99 兩變體、rate_limit 配對、
    # partial_failure_* 哨兵、未知頂層不透明鍵、其他 notified 鍵）
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        target = 'SPK->TPE|2027-01-15'
        sibling = 'SPK->TPE|2027-01-16'
        other_route = 'SPK->OSA|2027-01-15'
        for version in (2, 99):
            seed = {
                'version': version,
                'notified': {target: 100, sibling: 3999, other_route: 2500},
                'last_failure_alert': 1234567890.0,
                'rate_limit_until': 1700003600.0,
                'rate_limit_issued_at': 1700000000.0,
                'partial_failure_streak': 2,
                'last_partial_failure_alert': 1699990000.0,
                'future_unknown_key': {'nested': [1, 2, {'a': 'b'}]},
            }
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump(seed, f)
            expected = {**seed, 'notified': {sibling: 3999, other_route: 2500}}
            result = state_util.update_state_strict(state_path, remove_key_strict(target), indent=1)
            assert result == expected, version
            assert target not in result['notified'], version
            with open(state_path, 'r', encoding='utf-8') as f:
                assert json.load(f) == expected, version
    finally:
        _cleanup(d)


def test_update_state_strict_missing_file_refused_and_no_creation():
    # P2-2a T2：缺檔 → FileNotFoundError、不建立狀態檔；backup_state 同樣拒絕且無備份殘留
    # （state_lock 會建 <path>.lock，斷言時排除它）
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        for action in (lambda: state_util.update_state_strict(state_path, lambda cur: cur),
                       lambda: state_util.backup_state(state_path)):
            try:
                action()
                raise AssertionError('缺檔應拋 FileNotFoundError')
            except FileNotFoundError:
                pass
            assert not os.path.exists(state_path)
        assert [n for n in os.listdir(d) if n != 'state.json.lock'] == []
    finally:
        _cleanup(d)


def test_update_state_strict_bad_json_refused_mutator_not_called():
    # P2-2a T3：壞 JSON（一般錯誤/空檔/截斷/壞 UTF-8）→ ValueError 家族、原檔 bytes 不變、mutator 未被呼叫
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        for content in (b'not json', b'', b'{"a":', b'\xff\xfe{"a":1}'):
            with open(state_path, 'wb') as f:
                f.write(content)
            with open(state_path, 'rb') as f:
                before = f.read()
            called = {'v': False}

            def mutator(cur, called=called):
                called['v'] = True
                return cur

            try:
                state_util.update_state_strict(state_path, mutator)
                raise AssertionError('壞 JSON 應拋 ValueError')
            except ValueError:
                pass
            assert called['v'] is False, content
            with open(state_path, 'rb') as f:
                assert f.read() == before, content
    finally:
        _cleanup(d)


def test_update_state_strict_non_object_root_refused():
    # P2-2a T4：非物件根（list/null/str/數值）→ ValueError、bytes 不變、mutator 未被呼叫
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        for content in ('[]', 'null', '"x"', '42'):
            with open(state_path, 'w', encoding='utf-8') as f:
                f.write(content)
            with open(state_path, 'rb') as f:
                before = f.read()
            called = {'v': False}

            def mutator(cur, called=called):
                called['v'] = True
                return cur

            try:
                state_util.update_state_strict(state_path, mutator)
                raise AssertionError('非物件根應拋 ValueError')
            except ValueError:
                pass
            assert called['v'] is False, content
            with open(state_path, 'rb') as f:
                assert f.read() == before, content
    finally:
        _cleanup(d)


def test_update_state_strict_non_dict_return_and_mutator_raise_not_written():
    # P2-2a T5：mutator 回傳 None → ValueError 不寫入；mutator 拋 RuntimeError → 繼續拋出、
    # bytes 不變，且之後合法 update_state 成功（鎖已釋放）
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'n': 5}, f)
        with open(state_path, 'rb') as f:
            before = f.read()
        try:
            state_util.update_state_strict(state_path, lambda cur: None)
            raise AssertionError('mutator 回傳 None 應拋 ValueError')
        except ValueError:
            pass
        with open(state_path, 'rb') as f:
            assert f.read() == before

        def boom(cur):
            raise RuntimeError('mutator boom')

        try:
            state_util.update_state_strict(state_path, boom)
            raise AssertionError('mutator 例外應向上拋出')
        except RuntimeError:
            pass
        with open(state_path, 'rb') as f:
            assert f.read() == before
        result = state_util.update_state(state_path, _increment)
        assert result == {'n': 6}
    finally:
        _cleanup(d)


def test_update_state_strict_notified_type_refused_both_mutators():
    # P2-2a T6：notified 缺失/None/非 dict × remove/clear 兩 mutator → 皆 ValueError、bytes 不變
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        target = 'SPK->TPE|2027-01-15'
        bad_states = (
            {},                                  # notified 缺失
            {'notified': None},
            {'notified': []},
            {'notified': 'x'},
            {'notified': 42},
            {'version': 2, 'notified': True},    # 兄弟鍵哨兵在場仍須拒絕
        )
        for seed in bad_states:
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump(seed, f)
            with open(state_path, 'rb') as f:
                before = f.read()
            for mutator in (remove_key_strict(target), clear_notified_strict()):
                try:
                    state_util.update_state_strict(state_path, mutator)
                    raise AssertionError('notified 型別不符應拋 ValueError')
                except ValueError:
                    pass
                with open(state_path, 'rb') as f:
                    assert f.read() == before, seed
    finally:
        _cleanup(d)


def test_update_state_strict_missing_target_key_refused():
    # P2-2a T7：目標鍵不存在 → ValueError（含「未執行」字樣）、bytes 不變（毒化鍵原樣保留）
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        poisoned = 'SPK->TPE|2027-01-15'
        seed = {'version': 2, 'notified': {poisoned: 100, 'SPK->TPE|2027-01-16': 3999},
                'last_failure_alert': 1234567890.0}
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(seed, f)
        with open(state_path, 'rb') as f:
            before = f.read()
        try:
            state_util.update_state_strict(state_path, remove_key_strict('SPK->TPE|2027-01-17'))
            raise AssertionError('目標鍵不存在應拋 ValueError')
        except ValueError as e:
            assert '未執行' in str(e)
        with open(state_path, 'rb') as f:
            assert f.read() == before
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == seed
    finally:
        _cleanup(d)


def test_update_state_strict_clear_notified_happy_and_empty_refused():
    # P2-2a T8：清空 happy（多鍵→{}、兄弟全保留）；notified 已空 → clear 拒絕、bytes 不變
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        seed = {
            'version': 2,
            'notified': {'SPK->TPE|2027-01-15': 100, 'SPK->TPE|2027-01-16': 3999},
            'last_failure_alert': 1234567890.0,
            'rate_limit_until': 1700003600.0,
            'rate_limit_issued_at': 1700000000.0,
            'partial_failure_streak': 1,
        }
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(seed, f)
        expected = {**seed, 'notified': {}}
        result = state_util.update_state_strict(state_path, clear_notified_strict(), indent=1)
        assert result == expected
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == expected
        # 已空再清：拒絕且不改寫位元組
        with open(state_path, 'rb') as f:
            before = f.read()
        try:
            state_util.update_state_strict(state_path, clear_notified_strict())
            raise AssertionError('notified 已空應拋 ValueError')
        except ValueError:
            pass
        with open(state_path, 'rb') as f:
            assert f.read() == before
    finally:
        _cleanup(d)


def test_backup_state_unique_private_and_failure_clean():
    # P2-2a T9：備份內容==原位元組、0600、連呼兩次路徑相異且互不覆寫、預置固定名 .bak
    # 哨兵不被覆寫；來源為目錄 → 拋 OSError 且無半成品備份殘留（目錄旁 .lock 除外）
    d = _tmp()
    try:
        state_path = os.path.join(d, '.scraper_state.json')
        sentinel_path = state_path + '.bak'
        with open(sentinel_path, 'wb') as f:
            f.write(b'SENTINEL')
        v1 = b'{"version": 2, "notified": {"SPK->TPE|2027-01-15": 100}}'
        with open(state_path, 'wb') as f:
            f.write(v1)
        backup1 = state_util.backup_state(state_path)
        assert isinstance(backup1, str)
        assert os.path.dirname(os.path.abspath(backup1)) == os.path.dirname(os.path.abspath(state_path))
        with open(backup1, 'rb') as f:
            assert f.read() == v1
        assert stat.S_IMODE(os.stat(backup1).st_mode) == 0o600
        v2 = b'{"version": 2, "notified": {}}'
        with open(state_path, 'wb') as f:
            f.write(v2)
        backup2 = state_util.backup_state(state_path)
        assert backup2 != backup1
        with open(backup1, 'rb') as f:
            assert f.read() == v1      # 先前備份不被第二次呼叫覆寫
        with open(backup2, 'rb') as f:
            assert f.read() == v2
        with open(sentinel_path, 'rb') as f:
            assert f.read() == b'SENTINEL'   # 舊制固定名備份原封不動
        # 來源為目錄：open('rb') 拋 OSError（IsADirectoryError），半成品備份不得殘留
        dir_path = os.path.join(d, 'a_directory')
        os.mkdir(dir_path)
        try:
            state_util.backup_state(dir_path)
            raise AssertionError('來源為目錄應拋 OSError')
        except OSError:
            pass
        assert [n for n in os.listdir(d) if n.startswith('a_directory.bak.')] == []
        with open(state_path, 'rb') as f:
            assert f.read() == v2      # 原狀態不變
    finally:
        _cleanup(d)


def test_backup_state_fsync_failure_cleans_partial_and_recovers():
    # P2-2a 複核 Required：備份寫入期 fsync 第一次呼叫拋 OSError → backup_state 上拋、
    # 無 *.bak.* 半成品殘留、來源 bytes 不變；還原後重呼 backup_state 成功
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        original = b'{"version": 2, "notified": {"SPK->TPE|2027-01-15": 100}}'
        with open(state_path, 'wb') as f:
            f.write(original)
        real_fsync = os.fsync
        calls = {'n': 0}

        def flaky_fsync(fd):
            calls['n'] += 1
            if calls['n'] == 1:
                raise OSError('fsync boom')
            return real_fsync(fd)

        os.fsync = flaky_fsync
        try:
            try:
                state_util.backup_state(state_path)
                raise AssertionError('fsync 失敗應拋 OSError')
            except OSError:
                pass
        finally:
            os.fsync = real_fsync
        assert calls['n'] == 1
        assert [n for n in os.listdir(d) if '.bak.' in n] == []
        with open(state_path, 'rb') as f:
            assert f.read() == original
        # 還原後重呼應成功（鎖已釋放、備份內容正確）
        backup_path = state_util.backup_state(state_path)
        with open(backup_path, 'rb') as f:
            assert f.read() == original
    finally:
        _cleanup(d)


def test_backup_state_large_file_chunks_preserved():
    # P2-2a Optional：200KiB 確定性 pattern 跨 64KiB 分塊邊界（3 整塊+尾塊），
    # 備份內容全等且 mode 0600（釘住分塊複製迴圈無遺漏/錯位）
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        content = bytes(((i // 4096) * 37 + i) % 256 for i in range(200 * 1024))
        assert len(content) == 200 * 1024
        with open(state_path, 'wb') as f:
            f.write(content)
        backup_path = state_util.backup_state(state_path)
        with open(backup_path, 'rb') as f:
            assert f.read() == content
        assert stat.S_IMODE(os.stat(backup_path).st_mode) == 0o600
        with open(state_path, 'rb') as f:
            assert f.read() == content
    finally:
        _cleanup(d)


def _readme_maintenance_block():
    # 從 README.md 找同時含 def remove_key 與 def clear_notified 的 fenced python 區塊原文
    readme_path = os.path.join(ROOT, 'README.md')
    with open(readme_path, 'r', encoding='utf-8') as f:
        lines = f.read().splitlines()
    blocks = []
    in_block = False
    language = ''
    buf = []
    for line in lines:
        stripped = line.strip()
        if not in_block and stripped.startswith('```'):
            in_block = True
            language = stripped[3:].strip()
            buf = []
            continue
        if in_block and stripped.startswith('```'):
            if language == 'python':
                blocks.append('\n'.join(buf))
            in_block = False
            buf = []
            continue
        if in_block:
            buf.append(line)
    for block in blocks:
        if 'def remove_key' in block and 'def clear_notified' in block:
            return block
    raise AssertionError('README 備忘找不到同時含 remove_key/clear_notified 的 python 區塊')


def _readme_maintenance_namespace():
    # exec README 備忘區塊（__name__ 非 __main__，不觸發 main）；每次呼叫為全新 REMOVED
    namespace = {'__name__': 'readme_maintenance'}
    exec(compile(_readme_maintenance_block(), 'README.md', 'exec'), namespace)
    return namespace


def test_readme_maintenance_block_uses_strict_primitives():
    # P2-2b 防漂移守衛：README 備忘區塊必須用嚴格原語（backup_state/update_state_strict），
    # 不得含寬容舊寫法 pop(KEY, None) 或固定 .bak 的 cp 殼命令；改回舊版必在此轉紅
    block = _readme_maintenance_block()
    assert 'backup_state' in block
    assert 'update_state_strict' in block
    assert 'pop(KEY, None)' not in block
    assert 'cp .scraper_state.json .scraper_state.json.bak' not in block
    _readme_maintenance_namespace()  # 區塊本身可 exec（語法與頂層定義成立）


def test_readme_maintenance_extracted_mutators_drive_strict_update():
    # P2-2b：以抽取版 remove_key/clear_notified 驅動 update_state_strict 四情境
    # （刪單鍵保留兄弟、目標不存在拒絕、清空 happy、已空拒絕）；REMOVED 從 namespace 取
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        sibling = 'SPK->TPE|2027-01-16'

        def full_seed():
            return {
                'version': 2,
                'notified': {'SPK->TPE|2027-01-15': 100, sibling: 3999},
                'last_failure_alert': 1234567890.0,
                'rate_limit_until': 1700003600.0,
                'rate_limit_issued_at': 1700000000.0,
                'partial_failure_streak': 2,
                'last_partial_failure_alert': 1699990000.0,
            }

        def write_seed(seed):
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump(seed, f)

        # 刪單鍵 happy：兄弟深度保留、REMOVED 含 KEY
        ns = _readme_maintenance_namespace()
        key = ns['KEY']
        seed = full_seed()
        write_seed(seed)
        expected = {**seed, 'notified': {sibling: 3999}}
        result = state_util.update_state_strict(state_path, ns['remove_key'], indent=1)
        assert result == expected
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == expected
        assert ns['REMOVED'] == [key]
        # 目標鍵不存在：拒絕、bytes 不變、REMOVED 空
        ns = _readme_maintenance_namespace()
        ns['KEY'] = 'SPK->TPE|2027-02-01'
        write_seed(full_seed())
        with open(state_path, 'rb') as f:
            before = f.read()
        try:
            state_util.update_state_strict(state_path, ns['remove_key'])
            raise AssertionError('目標鍵不存在應拋 ValueError')
        except ValueError:
            pass
        with open(state_path, 'rb') as f:
            assert f.read() == before
        assert ns['REMOVED'] == []
        # 清空 happy：notified={}、兄弟保留、REMOVED 記實際清除數
        ns = _readme_maintenance_namespace()
        seed = full_seed()
        write_seed(seed)
        expected = {**seed, 'notified': {}}
        result = state_util.update_state_strict(state_path, ns['clear_notified'], indent=1)
        assert result == expected
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == expected
        assert ns['REMOVED'] == [2]
        # 已空清空：拒絕、bytes 不變、REMOVED 空
        ns = _readme_maintenance_namespace()
        write_seed({**full_seed(), 'notified': {}})
        with open(state_path, 'rb') as f:
            before = f.read()
        try:
            state_util.update_state_strict(state_path, ns['clear_notified'])
            raise AssertionError('notified 已空應拋 ValueError')
        except ValueError:
            pass
        with open(state_path, 'rb') as f:
            assert f.read() == before
        assert ns['REMOVED'] == []
    finally:
        _cleanup(d)


def test_readme_maintenance_main_mode_dispatch_fail_closed():
    # P2-2b 複核：README main() 的 MODE 分派 fail-closed——未知 MODE 在備份之前
    # 拒絕（SystemExit 非零、零副作用）；合法 remove-one-key 主路徑正常刪除並印成功訊息
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        target = 'SPK->TPE|2027-01-15'
        sibling = 'SPK->TPE|2027-01-16'
        seed = {
            'version': 2,
            'notified': {target: 100, sibling: 3999},
            'last_failure_alert': 1234567890.0,
            'rate_limit_until': 1700003600.0,
            'rate_limit_issued_at': 1700000000.0,
        }
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(seed, f)
        with open(state_path, 'rb') as f:
            before = f.read()
        # 未知 MODE（拼字錯誤）：分派驗證在備份之前 → 不建備份、不寫狀態、REMOVED 空
        ns = _readme_maintenance_namespace()
        ns['STATE'] = state_path
        ns['KEY'] = target
        ns['MODE'] = 'clear-notifid'
        out, err = io.StringIO(), io.StringIO()
        exit_code = None
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                ns['main']()
        except SystemExit as e:
            exit_code = e.code
        assert exit_code == 1
        assert 'clear-notifid' in err.getvalue()
        assert 'remove-one-key' in err.getvalue() and 'clear-notified' in err.getvalue()
        assert '已實際' not in out.getvalue()
        with open(state_path, 'rb') as f:
            assert f.read() == before
        assert [n for n in os.listdir(d) if '.bak.' in n] == []
        assert ns['REMOVED'] == []
        # 合法 remove 主路徑：無 SystemExit、印「已實際刪除」、刪目標鍵保留兄弟、備份已建立
        ns = _readme_maintenance_namespace()
        ns['STATE'] = state_path
        ns['KEY'] = target
        ns['MODE'] = 'remove-one-key'
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            ns['main']()
        assert '已實際刪除' in out.getvalue() and target in out.getvalue()
        assert err.getvalue() == ''
        expected = {**seed, 'notified': {sibling: 3999}}
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == expected
        assert ns['REMOVED'] == [target]
        backups = [n for n in os.listdir(d) if '.bak.' in n]
        assert len(backups) == 1
        with open(os.path.join(d, backups[0]), 'rb') as f:
            assert f.read() == before
    finally:
        _cleanup(d)


def test_update_state_strict_rejects_nonstandard_constants_and_overflow():
    # P3-2 R1/R2：NaN/Infinity/-Infinity 字面與 1e400 溢位（頂層+巢狀）→
    # ValueError、mutator 未呼叫、原檔 bytes 不變
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        raws = []
        for const in (b'NaN', b'Infinity', b'-Infinity', b'1e400', b'-1e400'):
            raws.append(b'{"a": ' + const + b', "notified": {"K": 1}}')
            raws.append(b'{"a": {"b": [1, ' + const + b']}, "notified": {"K": 1}}')
        for raw in raws:
            with open(state_path, 'wb') as f:
                f.write(raw)
            called = {'v': False}

            def mutator(cur, called=called):
                called['v'] = True
                return cur

            try:
                state_util.update_state_strict(state_path, mutator)
                raise AssertionError('非標準常數/溢位字面應拋 ValueError')
            except ValueError:
                pass
            assert called['v'] is False, raw
            with open(state_path, 'rb') as f:
                assert f.read() == raw, raw
    finally:
        _cleanup(d)


def test_update_state_strict_rejects_duplicate_keys():
    # P3-2 R3：重複鍵（頂層/巢狀 sibling/notified 內、含同值重複）→ ValueError、
    # mutator 未呼叫、bytes 不變
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        raws = (
            b'{"a": 1, "a": 2, "notified": {"K": 1}}',
            b'{"a": 1, "a": 1, "notified": {"K": 1}}',
            b'{"x": {"b": 1, "b": 2}, "notified": {"K": 1}}',
            b'{"notified": {"K": 1, "K": 2}}',
            b'{"notified": {"K": 1, "K": 1}}',
            b'{"x": [{"b": 1, "b": 1}], "notified": {"K": 1}}',
        )
        for raw in raws:
            with open(state_path, 'wb') as f:
                f.write(raw)
            called = {'v': False}

            def mutator(cur, called=called):
                called['v'] = True
                return cur

            try:
                state_util.update_state_strict(state_path, mutator)
                raise AssertionError('重複鍵應拋 ValueError')
            except ValueError:
                pass
            assert called['v'] is False, raw
            with open(state_path, 'rb') as f:
                assert f.read() == raw, raw
    finally:
        _cleanup(d)


def test_update_state_strict_rejects_excessive_depth():
    # P3-2 R4：深度 101 與 5000 巢狀 → ValueError（非 RecursionError 漏出）、
    # mutator 未呼叫、bytes 不變
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        for depth in (101, 5000):
            raw = b'{"a": ' + b'[' * depth + b']' * depth + b', "notified": {"K": 1}}'
            with open(state_path, 'wb') as f:
                f.write(raw)
            called = {'v': False}

            def mutator(cur, called=called):
                called['v'] = True
                return cur

            try:
                state_util.update_state_strict(state_path, mutator)
                raise AssertionError('過深巢狀應拋 ValueError')
            except ValueError:
                pass
            assert called['v'] is False, depth
            with open(state_path, 'rb') as f:
                assert f.read() == raw, depth
    finally:
        _cleanup(d)


def test_update_state_strict_depth_boundary_100_accepted():
    # P3-2 R4 邊界另一側：與 R4 相同深度定義（root dict depth0、逐層 +1）下
    # 恰 100 層空 list 鏈合法檔仍接受刪鍵成功、結果深等保留（>100 拒絕側由 R4 的 101 案釘住）
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        # root dict(0) -> list 鏈 100 層（最內空 list 為 depth100，未逾上限）
        nested = []
        node = nested
        for _ in range(99):
            nxt = []
            node.append(nxt)
            node = nxt
        seed = {'a': nested, 'version': 2,
                'notified': {'K': 100, 'SPK->TPE|2027-01-16': 3999}}
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(seed, f)
        result = state_util.update_state_strict(state_path, remove_key_strict('K'), indent=1)
        expected = {**seed, 'notified': {'SPK->TPE|2027-01-16': 3999}}
        assert result == expected
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == expected
    finally:
        _cleanup(d)


def test_update_state_strict_mutator_result_rejected_before_atomic():
    # P3-2 W1-W5：mutator 回傳非有限/非字串鍵/非JSON型別/循環/過深 → ValueError、
    # bytes 不變、atomic_write_json spy=0（驗證在進入 atomic_write 前攔截）；mutator 已呼叫（與讀取層區別）
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        target = 'SPK->TPE|2027-01-15'
        seed = {'version': 2, 'notified': {target: 100, 'SPK->TPE|2027-01-16': 3999}}

        def circular(cur):
            out = dict(cur)
            out['self'] = out
            return out

        def deep_result(cur):
            root = []
            node = root
            for _ in range(120):
                nxt = []
                node.append(nxt)
                node = nxt
            return {**cur, 'deep': root}

        cases = [
            ('top inf', lambda cur: {**cur, 'bad': float('inf')}),
            ('nested nan', lambda cur: {**cur, 'x': {'y': [float('nan')]}}),
            ('price inf', lambda cur: {**cur, 'notified': {**cur['notified'], target: float('inf')}}),
            ('int key', lambda cur: {**cur, 1: 'a'}),
            ('bool key', lambda cur: {**cur, True: 'a'}),
            ('None key', lambda cur: {**cur, None: 'a'}),
            ('tuple key', lambda cur: {**cur, (1, 2): 'a'}),
            ('tuple value', lambda cur: {**cur, 't': (1, 2)}),
            ('set value', lambda cur: {**cur, 's': {1, 2}}),
            ('bytes value', lambda cur: {**cur, 'b': b'x'}),
            ('circular', circular),
            ('deep result', deep_result),
        ]
        real_atomic = state_util.atomic_write_json
        for label, mut in cases:
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump(seed, f)
            with open(state_path, 'rb') as f:
                before = f.read()
            called = {'v': False}
            atomic_calls = {'n': 0}

            def tracking(cur, mut=mut, called=called):
                called['v'] = True
                return mut(cur)

            def spy_atomic(path, data, *, indent=None):
                atomic_calls['n'] += 1
                return real_atomic(path, data, indent=indent)

            state_util.atomic_write_json = spy_atomic
            try:
                try:
                    state_util.update_state_strict(state_path, tracking)
                    raise AssertionError('mutator 結果不符嚴格語意應拋 ValueError')
                except ValueError:
                    pass
            finally:
                state_util.atomic_write_json = real_atomic
            assert called['v'] is True, label
            assert atomic_calls['n'] == 0, label
            with open(state_path, 'rb') as f:
                assert f.read() == before, label
    finally:
        _cleanup(d)


def test_backup_state_of_nonstandard_file_then_strict_refuses():
    # P3-2 B1：含 NaN+重複鍵原檔 backup_state 照常成功（原始位元組/0600），
    # 隨後 strict 拒絕且原檔不變、備份仍可用
    d = _tmp()
    try:
        state_path = os.path.join(d, '.scraper_state.json')
        raw = b'{"a": NaN, "a": 2, "notified": {"K": 1}}'
        with open(state_path, 'wb') as f:
            f.write(raw)
        backup_path = state_util.backup_state(state_path)
        with open(backup_path, 'rb') as f:
            assert f.read() == raw
        assert stat.S_IMODE(os.stat(backup_path).st_mode) == 0o600
        try:
            state_util.update_state_strict(state_path, lambda cur: cur)
            raise AssertionError('非標準檔應拋 ValueError')
        except ValueError:
            pass
        with open(state_path, 'rb') as f:
            assert f.read() == raw
        with open(backup_path, 'rb') as f:
            assert f.read() == raw
    finally:
        _cleanup(d)


def test_update_state_strict_finite_literals_and_results_preserved():
    # P3-2 H1：合法有限字面（1e308/-0.0/1e3）與有限 float mutator 結果不誤殺，
    # 刪鍵成功且兄弟深度保留
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        target = 'SPK->TPE|2027-01-15'
        sibling = 'SPK->TPE|2027-01-16'
        raw = ('{"a": 1e308, "b": -0.0, "c": 1e3, "version": 2, '
               '"notified": {"SPK->TPE|2027-01-15": 100, "SPK->TPE|2027-01-16": 3999}}').encode('utf-8')
        with open(state_path, 'wb') as f:
            f.write(raw)
        base = remove_key_strict(target)

        def mutator(cur):
            return {**base(cur), 'extra': 2.5}

        result = state_util.update_state_strict(state_path, mutator, indent=1)
        assert result['a'] == 1e308
        assert result['b'] == 0.0
        assert result['c'] == 1000.0
        assert result['extra'] == 2.5
        assert result['version'] == 2
        assert result['notified'] == {sibling: 3999}
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == result
    finally:
        _cleanup(d)


def test_update_state_tolerant_still_accepts_nan_file():
    # P3-2 H2：容錯路徑不動釘子——update_state（非 strict）對 NaN 檔仍容錯
    # （不拋、照常寫回），與 strict 拒絕形成對照；既有 corrupt-as-empty 測試不改
    d = _tmp()
    try:
        state_path = os.path.join(d, 'state.json')
        with open(state_path, 'wb') as f:
            f.write(b'{"a": NaN, "n": 5}')
        result = state_util.update_state(state_path, _increment)
        assert result['n'] == 6
        assert result['a'] != result['a']  # NaN 仍是 NaN（容錯保留，非 strict 語意）
        with open(state_path, 'rb') as f:
            assert b'NaN' in f.read()
    finally:
        _cleanup(d)


def test_state_lock_symlink_lock_file_fails_closed():
    # 預植 symlink 鎖檔 → O_NOFOLLOW 使開啟以 ELOOP 的 OSError fail-closed，
    # 目標檔未被寫入或鎖定（事後可對目標檔非阻塞 flock 成功且內容不變）
    if not hasattr(os, 'O_NOFOLLOW'):
        return  # 無 O_NOFOLLOW 的平台無法 fail-closed，略過
    d = _tmp()
    victim_fd = None
    try:
        state_path = os.path.join(d, 'state.json')
        victim = os.path.join(d, 'victim.txt')
        with open(victim, 'w', encoding='utf-8') as f:
            f.write('VICTIM')
        os.symlink(victim, state_path + '.lock')
        try:
            with state_util.state_lock(state_path):
                pass
            raise AssertionError('symlink 鎖檔應拋 OSError (ELOOP)')
        except OSError as e:
            if hasattr(errno, 'ELOOP'):
                assert e.errno == errno.ELOOP
        if state_util.fcntl is not None:
            victim_fd = os.open(victim, os.O_RDWR)
            state_util.fcntl.flock(victim_fd, state_util.fcntl.LOCK_EX | state_util.fcntl.LOCK_NB)
        with open(victim, 'r', encoding='utf-8') as f:
            assert f.read() == 'VICTIM'
    finally:
        if victim_fd is not None:
            try:
                os.close(victim_fd)
            except OSError:
                pass
        _cleanup(d)


def test_atomic_write_json_fdopen_failure_closes_fd_and_unlinks_tmp():
    # os.fdopen 失敗時，atomic_write_json 必須關閉尚未接管的 fd 並清除臨時檔
    d = _tmp()
    real_mkstemp = tempfile.mkstemp
    real_fdopen = os.fdopen
    real_close = os.close
    seen = {}
    closed = []

    def tracking_mkstemp(*args, **kwargs):
        fd, tmp_path = real_mkstemp(*args, **kwargs)
        seen['fd'] = fd
        seen['tmp_path'] = tmp_path
        return fd, tmp_path

    def failing_fdopen(fd, *args, **kwargs):
        if fd == seen.get('fd'):
            raise OSError(errno.ENOMEM, 'fdopen boom')
        return real_fdopen(fd, *args, **kwargs)

    def tracking_close(fd):
        closed.append(fd)
        res = real_close(fd)
        if fd == seen.get('fd'):
            seen['closed_ok'] = True
        return res

    try:
        state_path = os.path.join(d, 'state.json')
        tempfile.mkstemp = tracking_mkstemp
        os.fdopen = failing_fdopen
        os.close = tracking_close
        try:
            try:
                state_util.atomic_write_json(state_path, {'a': 1})
                raise AssertionError('atomic_write_json 應向外拋出 OSError')
            except OSError as e:
                assert e.errno == errno.ENOMEM
        finally:
            tempfile.mkstemp = real_mkstemp
            os.fdopen = real_fdopen
            os.close = real_close
        assert seen.get('fd') is not None
        assert closed.count(seen['fd']) == 1
        assert seen.get('closed_ok') is True
        assert not os.path.exists(seen['tmp_path'])
        assert [n for n in os.listdir(d) if n.endswith('.tmp')] == []
    finally:
        tempfile.mkstemp = real_mkstemp
        os.fdopen = real_fdopen
        os.close = real_close
        if seen.get('fd') is not None and not seen.get('closed_ok'):
            try:
                real_close(seen['fd'])
            except OSError:
                pass
        _cleanup(d)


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
