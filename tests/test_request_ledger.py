# -*- coding: utf-8 -*-
"""request_ledger.py 單元測試（#6 滾動每日請求預算帳本，決策 D3）。

語意釘選：
- 自然日窗口以 ``time.localtime`` 的本地日期為準，每日上限 800 次嘗試
  （``DAILY_REQUEST_BUDGET=800``），計入所有實際查詢嘗試。
- 預檢：``used + planned > 800`` 拒絕整輪；每次實際嘗試前 ``record_attempt`` +1。
- 跨日（ledger date < today）：effective used 歸 0 自動重置。
- 回撥時鐘（ledger date > today）：若 ``today`` 在 ``history`` 中，以
  ``history[today]`` 計算並在回撥期間僅更新該日歷史、維持單調 ``date_local``
  不倒退；若 ``today`` 不在 ``history`` 中，fail-closed 拋出
  ``UnverifiableClockRollbackError`` 且不寫入帳本。
- 損壞／未知 schema：視同當日 0 並印警告至 stderr，下一次 record 以合法
  schema 覆寫自癒（取捨：損壞期間已用次數遺失，換取不因單檔損壞永久停擺；
  須人工刪除才拒絕的替代方案未採，見 request_ledger 模組 docstring）。
"""
import errno
import json
import os
import pathlib
import stat
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import request_ledger  # noqa: E402
import state_util  # noqa: E402

TODAY = '2026-12-16'
YESTERDAY = '2026-12-15'
TOMORROW = '2026-12-17'
DAY_AFTER_TOMORROW = '2026-12-18'


def _seed(path, *, version=1, date_local=TODAY, used=0, updated_at=1000.0, **extra):
    data = {'version': version, 'date_local': date_local, 'used': used, 'updated_at': updated_at}
    data.update(extra)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f)
    return data


def _read_raw(path):
    with open(path, 'r', encoding='utf-8') as f:
        return json.load(f)


def test_budget_constant_and_path_conventions(tmp_path):
    assert request_ledger.DAILY_REQUEST_BUDGET == 800
    assert request_ledger.LEDGER_FILENAME == '.request_ledger.json'
    assert request_ledger.ledger_path_for_state_file('/some/dir/state.json') == os.path.join(
        '/some/dir', '.request_ledger.json')
    assert request_ledger.default_ledger_path() == os.path.join(
        os.path.dirname(os.path.abspath(request_ledger.__file__)), '.request_ledger.json')
    assert request_ledger.default_ledger_path().endswith('.request_ledger.json')


def test_record_attempt_counts_schema_and_0600(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    assert request_ledger.record_attempt(path, today=TODAY, now_ts=1700000000.5) == 1
    assert request_ledger.record_attempt(path, today=TODAY, now_ts=1700000001.5) == 2
    assert request_ledger.read_used(path, today=TODAY) == 2
    raw = _read_raw(path)
    assert raw == {'version': 1, 'date_local': TODAY, 'used': 2, 'updated_at': 1700000001.5}
    if os.name == 'posix':
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_missing_file_reads_zero_silently_and_fits_full_budget(tmp_path, capsys):
    path = str(tmp_path / '.request_ledger.json')
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert request_ledger.planned_fits_budget(path, 800, today=TODAY) is True
    assert capsys.readouterr().err == ''


def test_planned_boundary_exact_fit_and_over(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=799)
    assert request_ledger.planned_fits_budget(path, 0, today=TODAY) is True
    assert request_ledger.planned_fits_budget(path, 1, today=TODAY) is True   # 799+1 == 800
    assert request_ledger.planned_fits_budget(path, 2, today=TODAY) is False  # 801 > 800
    _seed(path, used=800)
    assert request_ledger.planned_fits_budget(path, 0, today=TODAY) is True
    assert request_ledger.planned_fits_budget(path, 1, today=TODAY) is False
    # 超過上限的歷史 used（競態下 record 可累至 >800）仍保守視為已滿
    _seed(path, used=850)
    assert request_ledger.planned_fits_budget(path, 0, today=TODAY) is False


@pytest.mark.parametrize('bad_planned', [-1, True, 1.5, '2', None])
def test_planned_invalid_raises_value_error(tmp_path, bad_planned):
    path = str(tmp_path / '.request_ledger.json')
    with pytest.raises(ValueError):
        request_ledger.planned_fits_budget(path, bad_planned, today=TODAY)


def test_record_attempt_may_exceed_budget_under_race(tmp_path):
    # record 是記帳而非閘門：兩行程預檢同時通過時 used 可累至超過 800，
    # 由下一輪預檢拒絕；record 本身不拒絕累計（否則實際已發出的嘗試會漏記）。
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=800)
    assert request_ledger.record_attempt(path, today=TODAY) == 801


def test_cross_day_resets_effective_used(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=YESTERDAY, used=500)
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert request_ledger.planned_fits_budget(path, 800, today=TODAY) is True
    assert request_ledger.record_attempt(path, today=TODAY) == 1
    raw = _read_raw(path)
    assert raw['date_local'] == TODAY and raw['used'] == 1 and raw['version'] == 1


def test_future_ledger_date_carries_used_not_reset(tmp_path, capsys):
    # 可驗證之回撥時鐘（today in history）：
    # 1. 原日 TOMORROW 已有 used=1、history={TODAY: 799}；時鐘回撥至 TODAY →
    #    read_used==799、record_attempt(today=TODAY, budget=800)==800，磁碟
    #    date_local 維持 TOMORROW、used 維持 1、history[TODAY]==800；第二次
    #    record_attempt(budget=800) 拋 BudgetExhausted(800, 800) 且檔案位元組不變。
    # 2. 時鐘恢復回 TOMORROW → read_used==1 且 planned_fits_budget(1) is True。
    # 3. 真正跨至次日 DAY_AFTER_TOMORROW → read_used==0、fits(800) is True、record==1。
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=TOMORROW, used=1, history={TODAY: 799})

    assert request_ledger.read_used(path, today=TODAY) == 799
    assert '未來' in capsys.readouterr().err
    assert request_ledger.planned_fits_budget(path, 1, today=TODAY) is True
    assert request_ledger.planned_fits_budget(path, 2, today=TODAY) is False
    capsys.readouterr()
    assert request_ledger.record_attempt(path, today=TODAY, budget=800) == 800
    assert '未來' in capsys.readouterr().err
    raw = _read_raw(path)
    assert raw['date_local'] == TOMORROW and raw['used'] == 1
    assert raw['history'] == {TODAY: 800}
    before = _bytes(path)
    with pytest.raises(request_ledger.BudgetExhausted) as ei:
        request_ledger.record_attempt(path, today=TODAY, budget=800)
    assert ei.value.used == 800 and ei.value.budget == 800
    assert _bytes(path) == before
    assert request_ledger.read_used(path, today=TODAY) == 800
    capsys.readouterr()

    assert request_ledger.read_used(path, today=TOMORROW) == 1
    assert capsys.readouterr().err == ''
    assert request_ledger.planned_fits_budget(path, 1, today=TOMORROW) is True

    assert request_ledger.read_used(path, today=DAY_AFTER_TOMORROW) == 0
    assert request_ledger.planned_fits_budget(path, 800, today=DAY_AFTER_TOMORROW) is True
    assert request_ledger.record_attempt(path, today=DAY_AFTER_TOMORROW) == 1
    raw_next = _read_raw(path)
    assert raw_next['date_local'] == DAY_AFTER_TOMORROW and raw_next['used'] == 1


def test_corrupt_json_treated_as_zero_warns_and_self_heals(tmp_path, capsys):
    path = str(tmp_path / '.request_ledger.json')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('not json{{')
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    assert request_ledger.record_attempt(path, today=TODAY) == 1
    assert '警告' in capsys.readouterr().err
    assert _read_raw(path)['used'] == 1
    assert request_ledger.read_used(path, today=TODAY) == 1
    assert capsys.readouterr().err == ''


_CORRUPT_CASES = [
    {'version': 99, 'date_local': TODAY, 'used': 700, 'updated_at': 1.0},       # 未知 schema 版本
    {'version': '1', 'date_local': TODAY, 'used': 700, 'updated_at': 1.0},      # version 型別錯誤
    {'version': True, 'date_local': TODAY, 'used': 700, 'updated_at': 1.0},     # bool 不算 int
    {'date_local': TODAY, 'used': 700, 'updated_at': 1.0},                      # 缺 version
    {'version': 1, 'used': 700, 'updated_at': 1.0},                             # 缺 date_local
    {'version': 1, 'date_local': TODAY, 'updated_at': 1.0},                     # 缺 used
    {'version': 1, 'date_local': TODAY, 'used': True, 'updated_at': 1.0},       # used 為 bool
    {'version': 1, 'date_local': TODAY, 'used': -5, 'updated_at': 1.0},         # used 負數
    {'version': 1, 'date_local': TODAY, 'used': 1.5, 'updated_at': 1.0},        # used 非 int
    {'version': 1, 'date_local': TODAY, 'used': '700', 'updated_at': 1.0},      # used 字串
    {'version': 1, 'date_local': '2026-13-40', 'used': 700, 'updated_at': 1.0}, # date 不合法
    {'version': 1, 'date_local': '16/12/2026', 'used': 700, 'updated_at': 1.0}, # date 格式錯誤
    [1, 2, 3],                                                                  # 根物件非 dict
]


@pytest.mark.parametrize('corrupt', _CORRUPT_CASES)
def test_unknown_or_invalid_schema_treated_as_zero(tmp_path, capsys, corrupt):
    path = str(tmp_path / '.request_ledger.json')
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(corrupt, f)
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '警告' in capsys.readouterr().err


def test_extra_fields_ignored_and_bad_updated_at_ignored(tmp_path, capsys):
    # 額外欄位為前向相容忽略；updated_at 僅資訊欄位，損壞不重置 used（避免誤發新額度）。
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=7, updated_at='not-a-number', future_field='x')
    assert request_ledger.read_used(path, today=TODAY) == 7
    assert capsys.readouterr().err == ''


def test_today_defaults_to_time_localtime(tmp_path, monkeypatch):
    fake = time.struct_time((2026, 1, 2, 23, 59, 59, 4, 2, -1))
    monkeypatch.setattr(request_ledger.time, 'localtime', lambda *a: fake)
    path = str(tmp_path / '.request_ledger.json')
    assert request_ledger.record_attempt(path) == 1
    assert _read_raw(path)['date_local'] == '2026-01-02'


@pytest.mark.parametrize('bad_today', ['2026-13-01', '2026/01/01', '2026-2-3', 123, 20261216])
def test_invalid_today_param_raises(tmp_path, bad_today):
    path = str(tmp_path / '.request_ledger.json')
    with pytest.raises(ValueError):
        request_ledger.read_used(path, today=bad_today)


def test_concurrent_two_processes_record_no_lost_updates(tmp_path):
    if state_util.fcntl is None:
        pytest.skip('無 fcntl 平台鎖退化為 no-op，跨行程互斥不保證')
    path = str(tmp_path / '.request_ledger.json')
    code = (
        "import sys; sys.path.insert(0, %r); import request_ledger; "
        "[request_ledger.record_attempt(sys.argv[1], today=%r) for _ in range(40)]"
        % (ROOT, TODAY)
    )
    procs = [
        subprocess.Popen([sys.executable, '-c', code, path],
                         cwd=str(tmp_path), stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, text=True)
        for _ in range(2)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, (out, err)
    assert request_ledger.read_used(path, today=TODAY) == 80
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600


def test_used_reasonable_upper_bound_huge_treated_corrupt(tmp_path, capsys):
    # used 寬鬆上限 1_000_000（1250×每日上限，單日不可能達此量級且每日重置）：
    # 邊界值保留保守拒絕、超過（含 10**30 巨值）視同損壞歸 0 並自癒。
    assert request_ledger.MAX_LEDGER_USED == 1_000_000
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=request_ledger.MAX_LEDGER_USED)
    assert request_ledger.read_used(path, today=TODAY) == request_ledger.MAX_LEDGER_USED
    assert capsys.readouterr().err == ''
    _seed(path, used=request_ledger.MAX_LEDGER_USED + 1)
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    _seed(path, used=10**30)
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    assert request_ledger.planned_fits_budget(path, 800, today=TODAY) is True
    assert request_ledger.record_attempt(path, today=TODAY) == 1  # 自癒覆寫


def test_used_huge_digit_string_in_file_is_corrupt_not_crash(tmp_path, capsys):
    path = str(tmp_path / '.request_ledger.json')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('{"version": 1, "date_local": "%s", "used": %s, "updated_at": 1.0}'
                % (TODAY, '9' * 5000))
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '警告' in capsys.readouterr().err


def test_future_full_planned_check_does_not_write_or_normalize(tmp_path, capsys):
    # 無可驗證歷史之未來日期回撥（無 history）：所有讀取／預檢／記帳皆應
    # fail-closed 拋 UnverifiableClockRollbackError、印 stderr 診斷、不暴露
    # 檔案路徑、且磁碟位元組 100% 不變。
    assert 'UnverifiableClockRollbackError' in request_ledger.__all__
    assert not issubclass(
        request_ledger.UnverifiableClockRollbackError,
        (OSError, request_ledger.BudgetExhausted),
    )
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=TOMORROW, used=800)
    before = _bytes(path)
    for fn in (
        lambda: request_ledger.read_used(path, today=TODAY),
        lambda: request_ledger.check_planned(path, 1, today=TODAY),
        lambda: request_ledger.planned_fits_budget(path, 1, today=TODAY),
        lambda: request_ledger.record_attempt(path, today=TODAY),
        lambda: request_ledger.record_attempt(path, today=TODAY, budget=800),
    ):
        with pytest.raises(request_ledger.UnverifiableClockRollbackError) as ei:
            fn()
        assert ei.value.today_local == TODAY and ei.value.ledger_date == TOMORROW
        assert str(tmp_path) not in str(ei.value)
        assert os.path.basename(path) not in str(ei.value)
        err = capsys.readouterr().err
        assert '無可驗證用量' in err and 'fail-closed' in err
        assert _bytes(path) == before


def test_directory_ledger_raises_is_a_directory_error(tmp_path):
    path = tmp_path / '.request_ledger.json'
    path.mkdir()
    with pytest.raises(IsADirectoryError):
        request_ledger.read_used(str(path), today=TODAY)
    with pytest.raises(IsADirectoryError):
        request_ledger.record_attempt(str(path), today=TODAY)


def test_symlink_to_regular_file_corrupt_and_record_disconnects_link(tmp_path, capsys):
    # 讀取端 O_NOFOLLOW：symlink 帳本視同損壞歸 0（不跟隨讀目標）；
    # 寫入端維持既有 atomic replace 行為：record 後路徑變一般檔、目標原樣不動。
    target = tmp_path / 'target.json'
    _seed(str(target), used=700)
    with open(target, 'rb') as f:
        target_before = f.read()
    link = tmp_path / '.request_ledger.json'
    os.symlink(str(target), str(link))
    assert request_ledger.read_used(str(link), today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    assert request_ledger.record_attempt(str(link), today=TODAY) == 1
    assert not os.path.islink(str(link)) and link.is_file()
    assert _read_raw(str(link))['used'] == 1
    with open(target, 'rb') as f:
        assert f.read() == target_before


def test_oversized_ledger_treated_corrupt_without_echoing_content(tmp_path, capsys):
    # 合法 JSON 但加尾空白填充超過 64KiB：視同損壞歸 0，警告不回顯內容。
    path = str(tmp_path / '.request_ledger.json')
    payload = json.dumps({'version': 1, 'date_local': TODAY, 'used': 700, 'updated_at': 1.0})
    with open(path, 'w', encoding='utf-8') as f:
        f.write(payload + ' ' * 70_000)
    assert request_ledger.read_used(path, today=TODAY) == 0
    err = capsys.readouterr().err
    assert '警告' in err and '700' not in err


def test_fifo_and_symlink_to_fifo_reads_do_not_block(tmp_path, capsys):
    # FIFO（直接或經 symlink）以子行程＋timeout 驗證不阻塞：O_NONBLOCK 開啟後
    # fstat 非一般檔案即視同異常回 0 並印警告；record_attempt 直接 replace 覆寫而不阻塞。
    if not hasattr(os, 'mkfifo'):
        pytest.skip('平台無 mkfifo')
    fifo = tmp_path / 'ledger.fifo'
    os.mkfifo(str(fifo))
    link = tmp_path / '.request_ledger.json'
    os.symlink(str(fifo), str(link))
    code = (
        "import sys; sys.path.insert(0, %r); import request_ledger; "
        "print(request_ledger.read_used(sys.argv[1], today=%r))" % (ROOT, TODAY)
    )
    for target in (str(fifo), str(link)):
        proc = subprocess.run([sys.executable, '-c', code, target],
                              cwd=str(tmp_path), capture_output=True, text=True, timeout=15)
        assert proc.returncode == 0, (proc.stdout, proc.stderr)
        assert proc.stdout.strip() == '0'
        assert '警告' in proc.stderr
    assert request_ledger.record_attempt(str(fifo), today=TODAY) == 1
    assert '警告' in capsys.readouterr().err
    assert not stat.S_ISFIFO(os.stat(str(fifo)).st_mode)
    assert _read_raw(str(fifo))['used'] == 1


def test_import_has_no_side_effects(tmp_path):
    code = "import request_ledger; print('imported')"
    proc = subprocess.run([sys.executable, '-c', code], cwd=str(tmp_path),
                          env={**os.environ, 'PYTHONPATH': ROOT},
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert proc.stdout.strip() == 'imported'
    assert os.listdir(tmp_path) == []


def test_transient_io_errors_propagate_without_clobbering_ledger(tmp_path, monkeypatch):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=799)
    with open(path, 'rb') as f:
        before = f.read()

    real_open = request_ledger.os.open

    def eio_open(p, flags, *args, **kwargs):
        if p == path:
            raise OSError(errno.EIO, 'disk error')
        return real_open(p, flags, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(request_ledger.os, 'open', eio_open)
        with pytest.raises(OSError) as exc_info:
            request_ledger.read_used(path, today=TODAY)
        assert exc_info.value.errno == errno.EIO
        with pytest.raises(OSError) as exc_info:
            request_ledger.check_planned(path, 1, today=TODAY)
        assert exc_info.value.errno == errno.EIO
        with pytest.raises(OSError) as exc_info:
            request_ledger.record_attempt(path, today=TODAY)
        assert exc_info.value.errno == errno.EIO
    with open(path, 'rb') as f:
        assert f.read() == before

    with monkeypatch.context() as m:
        def eio_fstat(_fd):
            raise OSError(errno.EIO, 'disk error')

        m.setattr(request_ledger.os, 'fstat', eio_fstat)
        with pytest.raises(OSError):
            request_ledger.read_used(path, today=TODAY)
        with pytest.raises(OSError):
            request_ledger.check_planned(path, 1, today=TODAY)
        with pytest.raises(OSError):
            request_ledger.record_attempt(path, today=TODAY)
    with open(path, 'rb') as f:
        assert f.read() == before

    real_fdopen = request_ledger.os.fdopen

    class _EioReader:
        def __init__(self, inner):
            self._inner = inner

        def read(self, *_args):
            raise OSError(errno.EIO, 'disk error')

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *args):
            return self._inner.__exit__(*args)

    def eio_fdopen(fd, mode='r', *args, **kwargs):
        fobj = real_fdopen(fd, mode, *args, **kwargs)
        if mode == 'rb':
            return _EioReader(fobj)
        return fobj

    with monkeypatch.context() as m:
        m.setattr(request_ledger.os, 'fdopen', eio_fdopen)
        with pytest.raises(OSError):
            request_ledger.read_used(path, today=TODAY)
        with pytest.raises(OSError):
            request_ledger.check_planned(path, 1, today=TODAY)
        with pytest.raises(OSError):
            request_ledger.record_attempt(path, today=TODAY)
    with open(path, 'rb') as f:
        assert f.read() == before


def test_permission_error_and_emfile_propagate_without_clobbering(tmp_path, monkeypatch):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=799)
    with open(path, 'rb') as f:
        before = f.read()

    if os.name == 'posix' and os.geteuid() != 0:
        os.chmod(path, 0o000)
        try:
            with pytest.raises(PermissionError):
                request_ledger.read_used(path, today=TODAY)
            with pytest.raises(PermissionError):
                request_ledger.check_planned(path, 1, today=TODAY)
            with pytest.raises(PermissionError):
                request_ledger.record_attempt(path, today=TODAY)
        finally:
            os.chmod(path, 0o600)
        with open(path, 'rb') as f:
            assert f.read() == before

    real_open = request_ledger.os.open
    for err in (PermissionError(errno.EACCES, 'permission denied'), OSError(errno.EMFILE, 'too many open files')):
        def failing_open(p, flags, *args, _err=err, **kwargs):
            if p == path:
                raise _err
            return real_open(p, flags, *args, **kwargs)

        with monkeypatch.context() as m:
            m.setattr(request_ledger.os, 'open', failing_open)
            expected_exc = type(err)
            with pytest.raises(expected_exc):
                request_ledger.read_used(path, today=TODAY)
            with pytest.raises(expected_exc):
                request_ledger.check_planned(path, 1, today=TODAY)
            with pytest.raises(expected_exc):
                request_ledger.record_attempt(path, today=TODAY)
        with open(path, 'rb') as f:
            assert f.read() == before


def test_max_ledger_used_clamped_on_record_attempt(tmp_path, capsys):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=request_ledger.MAX_LEDGER_USED)
    assert request_ledger.record_attempt(path, today=TODAY) == request_ledger.MAX_LEDGER_USED
    assert request_ledger.read_used(path, today=TODAY) == request_ledger.MAX_LEDGER_USED
    assert capsys.readouterr().err == ''


def test_record_attempt_samples_clock_inside_state_lock(tmp_path, monkeypatch):
    path = str(tmp_path / '.request_ledger.json')
    before_midnight = time.mktime((2026, 12, 16, 23, 59, 59, 0, 0, -1))
    after_midnight = before_midnight + 5.0
    clock = [before_midnight]
    real_state_lock = state_util.state_lock

    @contextmanager
    def advancing_lock(lock_target):
        with real_state_lock(lock_target):
            clock[0] = after_midnight
            yield

    monkeypatch.setattr(request_ledger.time, 'time', lambda: clock[0])
    monkeypatch.setattr(request_ledger.state_util, 'state_lock', advancing_lock)
    assert request_ledger.record_attempt(path) == 1
    raw = _read_raw(path)
    assert raw['date_local'] == request_ledger.local_today_str(after_midnight)
    assert raw['updated_at'] == after_midnight


def test_record_attempt_single_clock_read_and_nonfinite_time_rejected(tmp_path, monkeypatch):
    path = str(tmp_path / '.request_ledger.json')
    fixed_ts = time.mktime((2026, 12, 16, 12, 0, 0, 0, 0, -1))
    calls = []

    def counting_time():
        calls.append(1)
        return fixed_ts

    with monkeypatch.context() as m:
        m.setattr(request_ledger.time, 'time', counting_time)
        assert request_ledger.record_attempt(path) == 1
    assert len(calls) == 1
    raw = _read_raw(path)
    assert raw['updated_at'] == fixed_ts
    assert raw['date_local'] == request_ledger.local_today_str(fixed_ts)

    for bad_ts in (float('nan'), float('inf'), float('-inf')):
        with monkeypatch.context() as m:
            m.setattr(request_ledger.time, 'time', lambda _v=bad_ts: _v)
            with pytest.raises(ValueError):
                request_ledger.record_attempt(path)


@pytest.mark.parametrize('bad_path,exc_type', [
    ('', ValueError),
    ('/tmp/a\x00b', ValueError),
    (None, TypeError),
    (b'/tmp/x', TypeError),
])
def test_invalid_path_rejected_before_lock_and_no_cwd_lock(tmp_path, monkeypatch, bad_path, exc_type):
    monkeypatch.chdir(tmp_path)
    for fn in (
        lambda p: request_ledger.read_used(p, today=TODAY),
        lambda p: request_ledger.check_planned(p, 1, today=TODAY),
        lambda p: request_ledger.record_attempt(p, today=TODAY),
    ):
        with pytest.raises(exc_type):
            fn(bad_path)
    assert os.listdir(tmp_path) == []


def test_trailing_separator_path_rejected_before_lock(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bad_dir_path = str(tmp_path) + os.sep
    for fn in (
        lambda p: request_ledger.read_used(p, today=TODAY),
        lambda p: request_ledger.check_planned(p, 1, today=TODAY),
        lambda p: request_ledger.record_attempt(p, today=TODAY),
    ):
        with pytest.raises(ValueError):
            fn(bad_dir_path)
    assert os.listdir(tmp_path) == []


def test_check_planned_and_budget_and_now_ts_validation(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=5)
    assert request_ledger.check_planned(path, 3, today=TODAY, budget=10) == (5, True)
    assert request_ledger.check_planned(path, 5, today=TODAY, budget=10) == (5, True)
    assert request_ledger.check_planned(path, 6, today=TODAY, budget=10) == (5, False)
    assert request_ledger.check_planned(path, 0, today=TODAY, budget=0) == (5, False)

    for bad_budget in (-1, True, False, 1.5, '800', None, request_ledger.MAX_LEDGER_USED + 1):
        with pytest.raises(ValueError):
            request_ledger.check_planned(path, 1, today=TODAY, budget=bad_budget)

    with pytest.raises(ValueError):
        request_ledger.check_planned(path, False, today=TODAY)

    for bad_now_ts in (True, False, float('nan'), float('inf'), float('-inf'), '123', 10**400):
        with pytest.raises(ValueError):
            request_ledger.record_attempt(path, today=TODAY, now_ts=bad_now_ts)


def test_dangling_symlink_warns_and_record_replaces_without_creating_target(tmp_path, capsys):
    missing_target = tmp_path / 'does_not_exist.json'
    link = tmp_path / '.request_ledger.json'
    os.symlink(str(missing_target), str(link))
    assert request_ledger.read_used(str(link), today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    assert request_ledger.record_attempt(str(link), today=TODAY) == 1
    assert '警告' in capsys.readouterr().err
    assert not os.path.islink(str(link)) and link.is_file()
    assert not missing_target.exists()
    assert _read_raw(str(link))['used'] == 1


def test_max_ledger_bytes_boundary_and_post_fstat_growth(tmp_path, capsys, monkeypatch):
    path = str(tmp_path / '.request_ledger.json')
    payload = json.dumps({'version': 1, 'date_local': TODAY, 'used': 700, 'updated_at': 1.0}).encode('utf-8')
    exact = payload + b' ' * (request_ledger.MAX_LEDGER_BYTES - len(payload))
    assert len(exact) == request_ledger.MAX_LEDGER_BYTES
    with open(path, 'wb') as f:
        f.write(exact)
    assert request_ledger.read_used(path, today=TODAY) == 700
    assert capsys.readouterr().err == ''

    oversized = exact + b' '
    assert len(oversized) == request_ledger.MAX_LEDGER_BYTES + 1
    with open(path, 'wb') as f:
        f.write(oversized)
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    assert request_ledger.record_attempt(path, today=TODAY) == 1
    assert '警告' in capsys.readouterr().err
    assert _read_raw(path)['used'] == 1

    with open(path, 'wb') as f:
        f.write(oversized)
    real_fstat = request_ledger.os.fstat

    class _SmallStat:
        st_mode = stat.S_IFREG | 0o600
        st_size = 100

    monkeypatch.setattr(request_ledger.os, 'fstat', lambda _fd: _SmallStat())
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '超過大小上限' in capsys.readouterr().err
    monkeypatch.setattr(request_ledger.os, 'fstat', real_fstat)


def test_additional_corrupt_inputs_dates_paths_and_local_today_str(tmp_path, capsys):
    path = str(tmp_path / '.request_ledger.json')
    for raw_bytes in (
        b'',
        b'\xff\xfe',
        ('[' * 5000 + ']' * 5000).encode('utf-8'),
    ):
        with open(path, 'wb') as f:
            f.write(raw_bytes)
        assert request_ledger.read_used(path, today=TODAY) == 0
        assert '警告' in capsys.readouterr().err

    with pytest.raises(ValueError):
        request_ledger.read_used(path, today='2026-02-29')
    with pytest.raises(ValueError):
        request_ledger.read_used(path, today='2026-01-01\n')

    _seed(path, date_local='2024-02-29', used=5)
    assert request_ledger.read_used(path, today='2024-02-29') == 5
    assert capsys.readouterr().err == ''

    expected = os.path.join(os.path.abspath(str(tmp_path)), '.request_ledger.json')
    assert request_ledger.ledger_path_for_state_file(pathlib.Path(tmp_path) / 'state.json') == expected
    old_cwd = os.getcwd()
    os.chdir(tmp_path)
    try:
        assert request_ledger.ledger_path_for_state_file('state.json') == expected
    finally:
        os.chdir(old_cwd)

    ts = time.mktime((2026, 3, 15, 10, 0, 0, 0, 0, -1))
    assert request_ledger.local_today_str(ts) == '2026-03-15'


@pytest.mark.parametrize('bad_now_ts', [
    True,
    False,
    float('nan'),
    float('inf'),
    float('-inf'),
    '2026-01-01',
    1e20,
    10**400,
])
def test_local_today_str_invalid_now_ts_raises_value_error(bad_now_ts):
    with pytest.raises(ValueError):
        request_ledger.local_today_str(bad_now_ts)


def test_local_today_str_zero_pads_year_below_1000(monkeypatch):
    fake = time.struct_time((999, 1, 2, 3, 4, 5, 0, 2, -1))
    monkeypatch.setattr(request_ledger.time, 'localtime', lambda *a: fake)
    assert request_ledger.local_today_str() == '0999-01-02'
    assert request_ledger.local_today_str(1.0) == '0999-01-02'


def _bytes(path):
    with open(path, 'rb') as f:
        return f.read()


def test_history_cross_day_then_rollback_keeps_earlier_day_usage(tmp_path, capsys):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=TODAY, used=800)
    assert request_ledger.record_attempt(path, today=TOMORROW) == 1
    raw = _read_raw(path)
    assert raw['date_local'] == TOMORROW and raw['used'] == 1 and raw['history'] == {TODAY: 800}
    # 回到 D：仍 800、預檢拒絕、警告、閘門 record 亦拒絕且不改寫磁碟
    assert request_ledger.read_used(path, today=TODAY) == 800
    capsys.readouterr()
    assert request_ledger.planned_fits_budget(path, 1, today=TODAY) is False
    assert '未來' in capsys.readouterr().err
    before = _bytes(path)
    with pytest.raises(request_ledger.BudgetExhausted) as ei:
        request_ledger.record_attempt(path, today=TODAY, budget=800)
    assert ei.value.used == 800 and ei.value.budget == 800
    assert _bytes(path) == before
    capsys.readouterr()
    # 再恢復 D+1：仍為 D+1 的計數
    assert request_ledger.read_used(path, today=TOMORROW) == 1
    assert request_ledger.record_attempt(path, today=TOMORROW) == 2
    raw = _read_raw(path)
    assert raw['used'] == 2 and raw['history'] == {TODAY: 800}


def test_history_rollback_record_increments_history_only(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=TODAY, used=10)
    request_ledger.record_attempt(path, today=TOMORROW)
    assert request_ledger.record_attempt(path, today=TODAY) == 11
    raw = _read_raw(path)
    assert raw['date_local'] == TOMORROW and raw['used'] == 1
    assert raw['history'] == {TODAY: 11}


def test_rollback_to_unknown_old_date_fails_closed(tmp_path, capsys):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=TOMORROW, used=300, history={TODAY: 5})
    before = _bytes(path)
    with pytest.raises(request_ledger.UnverifiableClockRollbackError) as ei:
        request_ledger.read_used(path, today=YESTERDAY)
    assert ei.value.today_local == YESTERDAY and ei.value.ledger_date == TOMORROW
    assert '無可驗證用量' in capsys.readouterr().err
    with pytest.raises(request_ledger.UnverifiableClockRollbackError):
        request_ledger.record_attempt(path, today=YESTERDAY)
    assert '無可驗證用量' in capsys.readouterr().err
    assert _bytes(path) == before


def test_history_trimmed_to_seven_most_recent(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    days = [f'2026-12-{d:02d}' for d in range(1, 13)]
    for day in days:
        assert request_ledger.record_attempt(path, today=day) == 1
    raw = _read_raw(path)
    assert raw['date_local'] == days[-1]
    assert sorted(raw['history']) == days[-8:-1]
    assert len(raw['history']) == request_ledger.MAX_LEDGER_HISTORY_KEEP
    # 回撥到已被修剪的舊日：fail-closed 拋 UnverifiableClockRollbackError，絕不寫入或擴張超過 7 筆
    before = _bytes(path)
    with pytest.raises(request_ledger.UnverifiableClockRollbackError):
        request_ledger.record_attempt(path, today=days[0])
    assert _bytes(path) == before

    # 外部帳本含 10 筆 history 時（<=16 可讀），回撥至最舊一筆並 record 后仍嚴格修剪至 <= 7 筆且保留當日
    ext_days = [f'2026-11-{d:02d}' for d in range(1, 11)]
    _seed(path, date_local='2026-11-11', used=1, history={d: 2 for d in ext_days})
    assert request_ledger.record_attempt(path, today=ext_days[0]) == 3
    raw_ext = _read_raw(path)
    assert len(raw_ext['history']) == request_ledger.MAX_LEDGER_HISTORY_KEEP
    assert raw_ext['history'][ext_days[0]] == 3


def test_evicted_day_rollback_raises_unverifiable_never_resets_to_one(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    day0 = '2026-12-01'
    _seed(path, date_local=day0, used=800)
    # 連續推進 D+1..D+8，共 8 天推入 history 後將 D 淘汰出 7 日保留窗口
    for offset in range(1, 9):
        day = f'2026-12-{1 + offset:02d}'
        assert request_ledger.record_attempt(path, today=day) == 1
    raw = _read_raw(path)
    assert len(raw['history']) == request_ledger.MAX_LEDGER_HISTORY_KEEP
    assert day0 not in raw['history']
    before = _bytes(path)
    for fn in (
        lambda: request_ledger.read_used(path, today=day0),
        lambda: request_ledger.check_planned(path, 1, today=day0),
        lambda: request_ledger.record_attempt(path, today=day0),
    ):
        with pytest.raises(request_ledger.UnverifiableClockRollbackError):
            fn()
    assert _bytes(path) == before


@pytest.mark.parametrize('history', [
    None, [1, 2], 'x', 5,
    {'2026-13-40': 1}, {'bad': 1}, {'2026-02-29': 1}, {'2026-1-2': 1}, {'2026-01-01\n': 1},
    {TODAY: 1}, {TOMORROW: 1},
    {YESTERDAY: True}, {YESTERDAY: False}, {YESTERDAY: -1}, {YESTERDAY: 1.5},
    {YESTERDAY: '3'}, {YESTERDAY: request_ledger.MAX_LEDGER_USED + 1},
    {YESTERDAY: {}}, {YESTERDAY: []}, {YESTERDAY: None},
    {f'2026-01-{d:02d}': 1 for d in range(1, 18)},
])
def test_corrupt_history_treated_as_corrupt(tmp_path, capsys, history):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=TODAY, used=700, history=history)
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    assert request_ledger.record_attempt(path, today=TODAY) == 1
    assert _read_raw(path)['used'] == 1


@pytest.mark.parametrize('raw_json', [
    '{"version": 1, "date_local": "%s", "used": 700, "history": {"%s": NaN}}' % (TODAY, YESTERDAY),
    '{"version": 1, "date_local": "%s", "used": 700, "history": {"%s": Infinity}}' % (TODAY, YESTERDAY),
])
def test_corrupt_history_raw_nan_infinity_treated_as_corrupt(tmp_path, capsys, raw_json):
    path = str(tmp_path / '.request_ledger.json')
    with open(path, 'w', encoding='utf-8') as f:
        f.write(raw_json)
    assert request_ledger.read_used(path, today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    assert request_ledger.record_attempt(path, today=TODAY) == 1
    assert _read_raw(path)['used'] == 1


def test_history_boundary_sixteen_entries_valid_and_missing_is_empty(tmp_path, capsys):
    path = str(tmp_path / '.request_ledger.json')
    hist = {f'2026-01-{d:02d}': d for d in range(1, 17)}
    _seed(path, date_local=TODAY, used=7, history=hist)
    assert request_ledger.read_used(path, today=TODAY) == 7
    assert capsys.readouterr().err == ''
    # 舊格式（無 history）相容，同日 record 不新增 history
    _seed(path, date_local=TODAY, used=7)
    assert request_ledger.record_attempt(path, today=TODAY) == 8
    assert 'history' not in _read_raw(path)
    assert capsys.readouterr().err == ''


def test_old_format_ledger_cross_day_adds_history(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=TODAY, used=42)
    assert request_ledger.record_attempt(path, today=TOMORROW) == 1
    assert _read_raw(path)['history'] == {TODAY: 42}


# --- 型別確認後才自癒（ENXIO/EOPNOTSUPP） ---

@pytest.mark.parametrize('err', [errno.EOPNOTSUPP, errno.ENXIO])
def test_open_enxio_eopnotsupp_on_regular_file_propagates(tmp_path, monkeypatch, err):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=799)
    before = _bytes(path)
    real_open = os.open

    def fake_open(p, *a, **kw):
        if p == path:
            raise OSError(err, os.strerror(err))
        return real_open(p, *a, **kw)

    monkeypatch.setattr(request_ledger.os, 'open', fake_open)
    with pytest.raises(OSError) as ei:
        request_ledger.read_used(path, today=TODAY)
    assert ei.value.errno == err
    with pytest.raises(OSError):
        request_ledger.check_planned(path, 1, today=TODAY)
    with pytest.raises(OSError):
        request_ledger.record_attempt(path, today=TODAY)
    assert _bytes(path) == before


def test_open_errno_with_lstat_failure_or_not_symlink_propagates(tmp_path, monkeypatch):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=5)
    before = _bytes(path)
    real_open = os.open

    def fake_open(p, *a, **kw):
        if p == path:
            raise OSError(errno.ELOOP, 'loop')
        return real_open(p, *a, **kw)

    monkeypatch.setattr(request_ledger.os, 'open', fake_open)
    with pytest.raises(OSError) as ei:  # 一般檔案不是 symlink：不自癒
        request_ledger.read_used(path, today=TODAY)
    assert ei.value.errno == errno.ELOOP

    def bad_lstat(p):
        raise PermissionError(errno.EACCES, 'denied')

    monkeypatch.setattr(request_ledger.os, 'lstat', bad_lstat)
    with pytest.raises(OSError) as ei:
        request_ledger.record_attempt(path, today=TODAY)
    assert ei.value.errno == errno.ELOOP
    assert _bytes(path) == before


def test_real_fifo_and_symlink_still_self_heal_after_confirmation(tmp_path, monkeypatch, capsys):
    if not hasattr(os, 'mkfifo'):
        pytest.skip('平台無 mkfifo')
    # 強制 open 回報 ENXIO，再由 lstat 確認 FIFO 才自癒
    fifo = tmp_path / '.request_ledger.json'
    os.mkfifo(str(fifo))
    real_open = os.open

    def fake_open(p, *a, **kw):
        if p == str(fifo):
            raise OSError(errno.ENXIO, 'no reader')
        return real_open(p, *a, **kw)

    monkeypatch.setattr(request_ledger.os, 'open', fake_open)
    assert request_ledger.read_used(str(fifo), today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    monkeypatch.undo()
    target = tmp_path / 't.json'
    _seed(str(target), used=9)
    link = tmp_path / 'link.json'
    os.symlink(str(target), str(link))
    assert request_ledger.read_used(str(link), today=TODAY) == 0
    assert '警告' in capsys.readouterr().err
    assert request_ledger.record_attempt(str(link), today=TODAY) == 1


# --- 閘門式 record ---

def test_record_budget_gate_allows_799_to_800_and_rejects_at_800(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=799)
    assert request_ledger.record_attempt(path, today=TODAY, budget=800) == 800
    before = _bytes(path)
    with pytest.raises(request_ledger.BudgetExhausted) as ei:
        request_ledger.record_attempt(path, today=TODAY, budget=800)
    assert ei.value.used == 800 and ei.value.budget == 800
    assert str(tmp_path) not in str(ei.value)
    assert os.path.basename(path) not in str(ei.value)
    assert _bytes(path) == before
    assert 'BudgetExhausted' in request_ledger.__all__
    if state_util.fcntl is not None:
        lock_fd = os.open(path + '.lock', os.O_RDONLY)
        try:
            state_util.fcntl.flock(lock_fd, state_util.fcntl.LOCK_EX | state_util.fcntl.LOCK_NB)
            state_util.fcntl.flock(lock_fd, state_util.fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


def test_record_budget_none_remains_non_gate(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=800)
    assert request_ledger.record_attempt(path, today=TODAY, budget=None) == 801


@pytest.mark.parametrize('bad', [True, False, -1, 1.5, '800', request_ledger.MAX_LEDGER_USED + 1])
def test_record_budget_invalid_raises_value_error(tmp_path, bad):
    path = str(tmp_path / '.request_ledger.json')
    with pytest.raises(ValueError):
        request_ledger.record_attempt(path, today=TODAY, budget=bad)
    assert os.listdir(tmp_path) == []


def test_record_budget_zero_and_check_planned_over_max_budget(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    with pytest.raises(ValueError):
        request_ledger.check_planned(path, 1, today=TODAY, budget=request_ledger.MAX_LEDGER_USED + 1)
    assert os.listdir(tmp_path) == []

    with pytest.raises(request_ledger.BudgetExhausted) as ei:
        request_ledger.record_attempt(path, today=TODAY, budget=0)
    assert ei.value.used == 0 and ei.value.budget == 0
    assert not os.path.exists(path)


def test_record_budget_gate_rechecks_new_day_inside_lock(tmp_path, monkeypatch):
    path = str(tmp_path / '.request_ledger.json')
    before_midnight = time.mktime((2026, 12, 16, 23, 59, 59, 0, 0, -1))
    after_midnight = before_midnight + 5.0
    clock = [before_midnight]
    real_localtime = time.localtime
    real_state_lock = state_util.state_lock
    shift_on_lock = [None]

    @contextmanager
    def shifting_lock(lock_target):
        with real_state_lock(lock_target):
            if shift_on_lock[0] is not None:
                clock[0] = shift_on_lock[0]
            yield

    monkeypatch.setattr(request_ledger.time, 'time', lambda: clock[0])
    monkeypatch.setattr(
        request_ledger.time,
        'localtime',
        lambda secs=None: real_localtime(clock[0] if secs is None else secs),
    )
    monkeypatch.setattr(request_ledger.state_util, 'state_lock', shifting_lock)

    _seed(path, date_local=request_ledger.local_today_str(before_midnight), used=799)
    assert request_ledger.planned_fits_budget(path, 1) is True  # 預檢（舊日剩 1）
    assert request_ledger.planned_fits_budget(path, 2) is False
    # 進入鎖後才跨午夜：新日 0 → 鎖內複驗放行並記為新日 1
    shift_on_lock[0] = after_midnight
    assert request_ledger.record_attempt(path, budget=800) == 1
    raw = _read_raw(path)
    assert raw['date_local'] == request_ledger.local_today_str(after_midnight) and raw['used'] == 1

    # 預檢於新日通過（used=1），進入鎖後時鐘才回撥至已滿 800 之舊日 → 鎖內複驗拒絕
    _seed(path, date_local=request_ledger.local_today_str(after_midnight), used=1,
          history={request_ledger.local_today_str(before_midnight): 800})
    before = _bytes(path)
    clock[0] = after_midnight
    shift_on_lock[0] = None
    assert request_ledger.planned_fits_budget(path, 1) is True
    shift_on_lock[0] = before_midnight
    with pytest.raises(request_ledger.BudgetExhausted) as ei:
        request_ledger.record_attempt(path, budget=800)
    assert ei.value.used == 800 and ei.value.budget == 800
    assert _bytes(path) == before


def test_record_budget_gate_rollback_day_full_rejected(tmp_path):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, date_local=TOMORROW, used=1, history={TODAY: 800})
    before = _bytes(path)
    with pytest.raises(request_ledger.BudgetExhausted) as ei:
        request_ledger.record_attempt(path, today=TODAY, budget=800)
    assert ei.value.used == 800 and ei.value.budget == 800
    assert _bytes(path) == before


def test_record_budget_gate_io_errors_remain_oserror(tmp_path, monkeypatch):
    path = str(tmp_path / '.request_ledger.json')
    _seed(path, used=800)
    before = _bytes(path)
    real_open = os.open

    def fake_open(p, *a, **kw):
        if p == path:
            raise OSError(errno.EIO, 'io')
        return real_open(p, *a, **kw)

    monkeypatch.setattr(request_ledger.os, 'open', fake_open)
    with pytest.raises(OSError) as ei:
        request_ledger.record_attempt(path, today=TODAY, budget=800)
    assert ei.value.errno == errno.EIO
    assert _bytes(path) == before
    assert not isinstance(ei.value, request_ledger.BudgetExhausted)
    assert not issubclass(request_ledger.BudgetExhausted, OSError)


if __name__ == '__main__':
    raise SystemExit(pytest.main([os.path.abspath(__file__), '-q']))
