# -*- coding: utf-8 -*-
"""scraper.py 的離線單元測試（不打網路、不需要真實 config.py）。

用法：
    python3 tests/test_scraper.py     # 直接執行（僅需 requirements.txt 內套件（requests／schedule），經補載 conftest 後受網路守門（defense-in-depth 非 sandbox，見 README））
"""
import sys
import os
import builtins
import json
import stat
import tempfile
import shutil
import subprocess
import types
import io
import re
import contextlib
import copy
import multiprocessing
from dataclasses import replace
from unittest.mock import patch

# Repository root
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from datetime import datetime, timedelta
FUTURE = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')
FUTURE2 = (datetime.now() + timedelta(days=31)).strftime('%Y-%m-%d')

# 共用假 config 由 tests/conftest.py 在 import scraper 之前安裝（pytest 會先載入
# conftest），讓 scraper 與 run_schedule 共用同一個 config 物件。直接執行本檔
# （python3 tests/test_scraper.py，見 run_all）時 pytest 不會載入 conftest，
# 故僅在尚未安裝時在此補載一次。
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
if 'config' not in sys.modules:
    import conftest  # noqa: F401,E402
from cli_fixture import child_root  # noqa: E402

fake_config = sys.modules['config']

import scraper  # noqa: E402
import notification_util  # noqa: E402 （Email 管道已搬移至此；SMTP patch 目標隨之改指此模組）


def _override_settings(**changes):
    """Inject otherwise unreachable values to exercise downstream guards."""
    load = scraper.load_cli_settings
    return patch.object(scraper, 'load_cli_settings', lambda: replace(load(), **changes))


class FakeDate:
    def strftime(self, fmt):
        if fmt.startswith('%Y-%m-%d'):
            return '2026-12-01'
        return '01/12/2026'


def fake_resp(body, status=200, headers=None):
    class R:
        status_code = status
        text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)

        def json(self):
            if isinstance(body, Exception):
                raise body
            return body
    if headers is not None:
        R.headers = headers
    return R()


def with_mocked_post(body, status=200, headers=None):
    """暫時把 scraper.requests.post 換成回傳固定 body 的假函数。"""
    real = scraper.requests.post
    scraper.requests.post = lambda *a, **k: fake_resp(body, status, headers=headers)
    return real


def restore_post(real):
    scraper.requests.post = real


# H2：個別 with_mocked_post 測試多半已把 restore_post 放在 assert 之前或 finally，
# 但若被 mock 的呼叫本身拋出例外，restore 仍可能漏執行而跨測試污染 requests.post。
# 以 autouse fixture（pytest）／run_all 快照還原（直接執行）統一在每測試後還原，
# 不必逐一改寫每個呼叫點；pytest 未安裝時直接執行路徑仍由 run_all 保證。
try:
    import pytest as _pytest_for_post_restore
except Exception:  # pragma: no cover - 直接執行環境無 pytest 時由 run_all 快照負責
    _pytest_for_post_restore = None

if _pytest_for_post_restore is not None:
    @_pytest_for_post_restore.fixture(autouse=True)
    def _restore_scraper_post_after_each_test():
        _real_post_snapshot = scraper.requests.post
        try:
            yield
        finally:
            scraper.requests.post = _real_post_snapshot

    @_pytest_for_post_restore.fixture(autouse=True)
    def _zero_scraper_request_delay_during_each_test(monkeypatch):
        # 子行程另行驗證延遲地板，避免本行程累積真實 sleep。
        monkeypatch.setenv('EZTRAVEL_ALLOW_SHORT_DELAY', '1')

    @_pytest_for_post_restore.fixture(autouse=True)
    def _isolate_request_ledger_each_test(tmp_path):
        # #6 滾動預算帳本逐測隔離：每測把 REQUEST_LEDGER_FILE 指向獨立暫存檔，
        # 避免既有大量以 ROOT/.test_scraper_state.json 或暫存 STATE_FILE 推導
        # 的測試共用真實帳本而累積超過每日 800 後互相污染（斷言不放寬）；
        # 帳本專屬測試可在測內改指自備暫存路徑或設 None 驗證同目錄推導。
        _real_ledger_snapshot = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
        scraper.REQUEST_LEDGER_FILE = os.path.join(str(tmp_path), '.request_ledger.json')
        try:
            yield
        finally:
            scraper.REQUEST_LEDGER_FILE = _real_ledger_snapshot


def test_parse_price():
    assert scraper.parse_price(4518) == 4518.0
    assert scraper.parse_price('4,518') == 4518.0
    assert scraper.parse_price('NT$ 4518') == 4518.0
    assert scraper.parse_price('abc') is None
    assert scraper.parse_price(None) is None
    assert scraper.parse_price(True) is None


def test_build_found_message_cap():
    # 新契約：build 只組所給航班（含航線標頭，不截斷）；分批由 chunk helper 保證每批 <=20 且 <=3800 字
    flights = [{
        'date': (datetime.now() + timedelta(days=30 + d)).strftime('%Y-%m-%d'),
        'price': 1000 + d, 'link': 'https://x',
    } for d in range(30)]
    msg = scraper.build_found_message(flights)
    assert f"{fake_config.FROM_CITY}->{fake_config.TO_CITY}" in msg
    assert msg.count('日期:') == 30
    batches = scraper.chunk_found_flights(flights)
    assert len(batches) == 2
    assert [len(b) for b in batches] == [20, 10]
    for i, batch in enumerate(batches):
        built = scraper.build_found_message(batch, batch_index=i + 1, batch_total=len(batches))
        assert len(batch) <= scraper.MAX_FLIGHTS_PER_MESSAGE
        assert len(built) <= 3800
        assert f"{fake_config.FROM_CITY}->{fake_config.TO_CITY}" in built


def test_build_found_message_batch_label_backward_compatible():
    flights = [{'date': FUTURE, 'price': 3000, 'link': 'https://x'}]
    assert '第 1/3 批' in scraper.build_found_message(flights, batch_index=1, batch_total=3)
    assert '自訂標籤' in scraper.build_found_message(flights, batch_label='自訂標籤')
    assert f"{fake_config.FROM_CITY}->{fake_config.TO_CITY}" in scraper.build_found_message(flights)


def test_chunk_found_flights_long_links_within_3800():
    flights = [{
        'date': (datetime.now() + timedelta(days=30 + d)).strftime('%Y-%m-%d'),
        'price': 3000, 'link': 'https://x/' + 'a' * 300,
    } for d in range(30)]
    batches = scraper.chunk_found_flights(flights)
    assert len(batches) > 1
    seen_dates = []
    for i, batch in enumerate(batches):
        assert len(batch) <= scraper.MAX_FLIGHTS_PER_MESSAGE
        built = scraper.build_found_message(batch, batch_index=i + 1, batch_total=len(batches))
        assert len(built) <= 3800, len(built)
        assert len(scraper.build_found_message(batch)) <= 3800
        seen_dates.extend(f['date'] for f in batch)
    assert seen_dates == [f['date'] for f in flights]


def test_chunk_found_flights_suffix_near_limit_still_within_3800():
    flights = [{
        'date': (datetime.now() + timedelta(days=30 + d)).strftime('%Y-%m-%d'),
        'price': 3000, 'link': 'https://x/' + 'a' * 200,
    } for d in range(30)]
    suffix = 'S' * 3000  # 接近 3800 上限的 suffix：末批加上 suffix 後仍須 <=3800
    batches = scraper.chunk_found_flights(flights, suffix=suffix)
    assert len(batches) > 1
    assert [f['date'] for b in batches for f in b] == [f['date'] for f in flights]
    for i, batch in enumerate(batches):
        assert len(batch) <= scraper.MAX_FLIGHTS_PER_MESSAGE
        if len(batches) > 1:
            built = scraper.build_found_message(batch, batch_index=i + 1, batch_total=len(batches))
        else:
            built = scraper.build_found_message(batch)
        effective = built + (suffix if i == len(batches) - 1 else '')
        assert len(effective) <= 3800, (i, len(effective))


def test_chunk_found_flights_over_nine_batches_labels_and_limits():
    flights = [{
        'date': (datetime.now() + timedelta(days=30 + d)).strftime('%Y-%m-%d'),
        'price': 3000, 'link': 'https://x',
    } for d in range(205)]
    batches = scraper.chunk_found_flights(flights)
    assert len(batches) == 11  # 205 / 20 向上：兩位數批號標籤亦須正確且不超限
    assert [len(b) for b in batches] == [20] * 10 + [5]
    assert [f['date'] for b in batches for f in b] == [f['date'] for f in flights]
    for i, batch in enumerate(batches):
        assert len(batch) <= scraper.MAX_FLIGHTS_PER_MESSAGE
        built = scraper.build_found_message(batch, batch_index=i + 1, batch_total=len(batches))
        assert f"第 {i + 1}/11 批" in built
        assert len(built) <= 3800, (i, len(built))


def test_build_and_chunk_reject_unknown_alias_kwargs():
    flights = [{'date': FUTURE, 'price': 3000, 'link': 'https://x'}]
    bad_calls = (
        lambda: scraper.build_found_message(flights, label='x'),
        lambda: scraper.build_found_message(flights, batch_number=1),
        lambda: scraper.build_found_message(flights, chunk_index=1),
        lambda: scraper.build_found_message(flights, total_batches=3),
        lambda: scraper.chunk_found_flights(flights, extra_suffix='x'),
        lambda: scraper.chunk_found_flights(flights, max_message_chars=100),
    )
    for call in bad_calls:
        try:
            call()
        except TypeError:
            pass
        else:
            raise AssertionError('未知 alias kwarg 應直接拋 TypeError，不得被靜默接受')
    # 明確參數仍照常運作
    assert '自訂標籤' in scraper.build_found_message(flights, batch_label='自訂標籤')
    assert '第 1/3 批' in scraper.build_found_message(flights, batch_index=1, batch_total=3)
    _batches = scraper.chunk_found_flights(flights, suffix='尾巴', max_chars=3800)
    assert _batches == [flights]
    # max_chars 明確給 0 時以 0 為上限（不再以 `or` 把 0 當預設值吞掉）；單筆仍成一批留待送出迴圈守門
    assert scraper.chunk_found_flights(flights, max_chars=0) == [flights]


def test_query_one_resource_non_dict_body():
    real = with_mocked_post(['not', 'a', 'dict'])
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert not ok and 'JSON' in err


def test_query_one_resource_past_date_data_null():
    real = with_mocked_post({'head': {'code': 0}, 'data': None})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok and price is None and err is None


def test_query_one_resource_bad_code():
    real = with_mocked_post({'head': {'code': 400405, 'message': '請求參數無效'}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert not ok and '400405' in err


def test_query_one_resource_price_parsing():
    real = with_mocked_post({'head': {'code': 0}, 'data': {'routings': [
        {'prices': [{'price': '4,998'}, {'price': None}, 'bad']},
        {'prices': [{'price': 4500}]},
    ]}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok and price == 4500.0


def test_query_one_resource_malformed_nested():
    real = with_mocked_post({'head': {'code': 0}, 'data': {'routings': ['oops', {'prices': 'oops'}, None]}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    # routings 非空但無任何合法 prices 清單 → 視為格式變更而失敗，不得靜默當無票
    assert not ok and price is None and err is not None


def test_query_one_resource_all_prices_unparseable_is_failure():
    real = with_mocked_post({'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 'abc'}, {'price': None}]}]}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok is False
    assert price is None
    assert err is not None and '解析失敗' in err


def test_state_safe_float_and_roundtrip():
    assert scraper.safe_float('abc', 1.5) == 1.5
    assert scraper.safe_float('4000') == 4000.0
    assert scraper.safe_float('nan', 1.5) == 1.5
    assert scraper.safe_float('inf', 2.5) == 2.5
    real_state = scraper.STATE_FILE
    try:
        scraper.STATE_FILE = os.path.join(ROOT, '.test_scraper_state.json')
        # 預先清除可能的殘留狀態檔，避免其他 state 測試洩漏的檔案影響 assert == {}
        if os.path.exists(scraper.STATE_FILE):
            os.remove(scraper.STATE_FILE)
        state = scraper.load_state()
        assert state == {}
        _key = scraper.dedup_key(FUTURE)
        assert scraper.save_state({'notified': {_key: 4000}}) is True
        _loaded = scraper.load_state()
        assert _loaded['notified'][_key] == 4000
        assert _loaded['version'] == 2
    finally:
        if os.path.exists(scraper.STATE_FILE):
            os.remove(scraper.STATE_FILE)
        scraper.STATE_FILE = real_state


def test_safe_float_huge_int_returns_default():
    # JSON 超大整數 float() 丟 OverflowError，必須回傳 default 而非崩潰
    assert scraper.safe_float(10**400) == 0.0
    assert scraper.safe_float(10**400, 1.5) == 1.5
    assert scraper.safe_float(-(10**400), 2.5) == 2.5


def test_state_huge_int_last_failure_alert_does_not_crash():
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)
    scraper.query_one_resource = lambda date, rt: (False, None, 'boom')
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_tmp
    try:
        with open(state_tmp, 'w', encoding='utf-8') as f:
            json.dump({'last_failure_alert': 10**400}, f)
        scraper.run_scraper(FUTURE, FUTURE)  # 不得因 OverflowError 崩潰
        assert len(sends) == 1
        with open(state_tmp, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert isinstance(state['last_failure_alert'], float)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def test_state_huge_int_notified_does_not_crash():
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_tmp
    try:
        with open(state_tmp, 'w', encoding='utf-8') as f:
            json.dump({'notified': {scraper.dedup_key(FUTURE): 10**400}}, f)
        scraper.run_scraper(FUTURE, FUTURE)  # 不得因 OverflowError 崩潰
        assert len(sends) == 1
        with open(state_tmp, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][scraper.dedup_key(FUTURE)] == 3999.0
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def test_save_state_merges_notified():
    real_state = scraper.STATE_FILE
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)
    try:
        scraper.STATE_FILE = state_tmp
        _k1, _k2 = scraper.dedup_key(FUTURE), scraper.dedup_key(FUTURE2)
        with open(state_tmp, 'w', encoding='utf-8') as f:
            json.dump({'notified': {_k1: 4000.0, _k2: 3500.0}}, f)
        scraper.save_state({'notified': {_k2: 3000.0}})
        with open(state_tmp, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['notified'][_k1] == 4000.0
        assert merged['notified'][_k2] == 3000.0
        assert merged['version'] == 2
    finally:
        scraper.STATE_FILE = real_state
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def test_run_scraper_dedups_notifications():
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_tmp
    try:
        scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1  # 第一次：發出通知
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1  # 同價：不重發
        scraper.query_one_resource = lambda date, rt: (True, 3000.0, None)
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 2  # 價格再跌：再發一次
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def _cheap_range_dates(count):
    start = datetime.now() + timedelta(days=30)
    dates = [(start + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(count)]
    return dates[0], dates[-1], dates


def _dates_in_message(text):
    return re.findall(r'日期: (\d{4}-\d{2}-\d{2})', text)


def _midnight_round(days, advance_after_send=False, messages=None):
    class Clock(datetime):
        current = datetime(2031, 1, 1, 23, 59, 59)

        @classmethod
        def now(cls, tz=None):
            return cls.current if tz is None else cls.current.astimezone(tz)

    sent = []
    output = io.StringIO()

    def query(date, resource):
        if not advance_after_send:
            Clock.current = datetime(2031, 1, 2, 0, 0, 1)
        return True, 3999.0, None

    def send(text, subject=None):
        sent.append(_dates_in_message(text))
        if messages is not None:
            messages.append(text)
        if advance_after_send:
            # Simulate a suspended process resuming after the next departure.
            Clock.current = datetime(2031, 1, 3, 0, 0, 1)
        return True

    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(scraper, 'datetime', Clock), \
            patch.object(scraper, 'STATE_FILE', os.path.join(tmp, 'state.json')), \
            patch.object(scraper, 'query_one_resource', side_effect=query), \
            patch.object(scraper, 'send_notification_text', side_effect=send), \
            patch.object(scraper, 'MAX_FLIGHTS_PER_MESSAGE', 1 if advance_after_send else 20), \
            contextlib.redirect_stdout(output):
        _, code = scraper.run_scraper('2031-01-01', f'2031-01-{days:02d}')
        assert code == scraper.EXIT_OK
        return sent, scraper.load_state().get('notified', {}), output.getvalue()


def test_midnight_mixed_dates_skip_expired_before_delivery():
    sent, notified, output = _midnight_round(2)
    assert sent == [['2031-01-02']]
    assert notified == {scraper.dedup_key('2031-01-02'): 3999.0}
    assert '已送達 1 件 / 未送達 0 件' in output


def test_midnight_all_expired_do_not_send_empty_notification():
    sent, notified, _ = _midnight_round(1)
    assert sent == [] and notified == {}


def test_midnight_recheck_between_notification_batches():
    messages = []
    sent, notified, output = _midnight_round(3, advance_after_send=True, messages=messages)
    assert "第 1 批" in messages[0] and "第 2 批" in messages[1]
    assert sent == [['2031-01-01'], ['2031-01-03']]
    # The first delivery is counted but its key ages out on persistence.
    assert notified == {scraper.dedup_key('2031-01-03'): 3999.0}
    assert '已送達 2 件 / 未送達 0 件' in output


def test_run_scraper_25_cheap_dates_two_batches_all_marked():
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    start, end, dates = _cheap_range_dates(25)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    fake_config.REQUEST_DELAY_SECONDS = 0  # N3：本測不驗延遲值，歸零避免 25 天 × 地板 sleep
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(start, end)
        assert len(sends) == 2
        assert all(len(s) <= 3800 for s in sends)
        seen = [d for s in sends for d in _dates_in_message(s)]
        assert seen == dates
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['version'] == 2
        assert set(state['notified']) == {scraper.dedup_key(d) for d in dates}
        assert all(v == 3999.0 for v in state['notified'].values())
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay


def test_round_rejects_recipient_change_during_query_or_between_batches():
    import sanitize_util
    from pathlib import Path

    start, end, dates = _cheap_range_dates(25)
    for change_during_query in (True, False):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, 'config.json')
            first, second = 'U' + '1' * 32, 'U' + '2' * 32
            sent = []

            def replace_config(recipient, destination):
                new = path.with_suffix('.new')
                new.write_text(json.dumps(dict(
                    FROM_CITY='TPE', TO_CITY=destination, START_DATE=start, END_DATE=end,
                    TARGET_PRICE=4000, RESOURCE_TYPES=['Ct'], REQUEST_DELAY_SECONDS=0,
                    LINE_CHANNEL_ACCESS_TOKEN='offline', LINE_USER_ID=recipient)))
                new.chmod(0o600)
                new.replace(path)

            def query(date, resource):
                if change_during_query and date.strftime('%Y-%m-%d') == end:
                    replace_config(second, 'LAX')
                return True, 100, None

            def deliver(*args, **kwargs):
                sent.append(kwargs['json']['to'])
                replace_config(second, 'LAX')
                return fake_resp({})

            replace_config(first, 'NRT')
            with patch.object(sanitize_util, '_json_path', str(path)), \
                    patch.object(sanitize_util, '_json_snapshot', (None, None)), \
                    patch.object(sanitize_util, '_last_good_config_module', None), \
                    patch.object(scraper, 'STATE_FILE', str(Path(tmp, 'state.json'))), \
                    patch.object(scraper, 'query_one_resource', side_effect=query), \
                    patch.object(notification_util, '_http_post', side_effect=deliver):
                assert scraper.main() == scraper.EXIT_CHEAP_UNDELIVERED
                assert sent == ([] if change_during_query else [first])
                expected_dates = [] if change_during_query else dates[:20]
                assert scraper.load_state().get('notified', {}) == {
                    f'TPE->NRT|{date}': 100 for date in expected_dates}


def test_run_scraper_second_batch_failure_marks_only_first_then_resends_rest():
    sends = []
    results = [True, False]
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    start, end, dates = _cheap_range_dates(25)

    def fake_send(text, subject=None):
        sends.append(text)
        return results.pop(0) if results else True

    scraper.send_notification_text = fake_send
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    fake_config.REQUEST_DELAY_SECONDS = 0  # N3：本測跑兩輪 25 天，不驗延遲值，歸零避免地板 sleep
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(start, end)
        assert len(sends) == 2  # 第二批失敗仍嘗試（且只有兩批）
        # 實際訊息內容須精確對應：第一批 exactly dates[:20]、第二批 exactly dates[20:]
        assert _dates_in_message(sends[0]) == dates[:20]
        assert sends[0].count('日期:') == 20
        assert _dates_in_message(sends[1]) == dates[20:]
        assert sends[1].count('日期:') == 5
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert set(state['notified']) == {scraper.dedup_key(d) for d in dates[:20]}
        # 重跑同價：只重送未標記的最後 5 筆
        sends.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(start, end)
        assert len(sends) == 1
        assert _dates_in_message(sends[0]) == dates[20:]
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert set(state['notified']) == {scraper.dedup_key(d) for d in dates}
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay


def test_run_scraper_oversized_single_flight_not_sent_not_marked():
    # 單筆即超限：不得截斷送出再標記已通知。城市碼異常（4000 字）使 link/標頭超限，
    # chunk 只能回單筆一批，送出迴圈守門須不呼叫送出、不寫入去重狀態，且不崩潰。
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), _override_settings(FROM_CITY='A' * 4000):
            result, _code = scraper.run_scraper(FUTURE, FUTURE)  # 不得拋例外
        assert [f['date'] for f in result] == [FUTURE]
        assert sends == []  # 超限批不得呼叫送出（更不得截斷後送出）
        out = buf.getvalue()
        assert '第 1/1 批' in out
        assert '超過' in out and str(scraper.MAX_MESSAGE_CHARS) in out
        notified = {}
        if os.path.exists(state_path):
            with open(state_path, 'r', encoding='utf-8') as f:
                notified = json.load(f).get('notified', {})
        assert scraper.dedup_key(FUTURE) not in notified
        assert all(not k.endswith(FUTURE) for k in notified)
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state


def test_run_scraper_batch_send_raises_first_unmarked_second_marked():
    attempts = []
    outcomes = [RuntimeError('boom'), True]
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    start, end, dates = _cheap_range_dates(25)

    def fake_send(text, subject=None):
        attempts.append(text)
        outcome = outcomes.pop(0) if outcomes else True
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    scraper.send_notification_text = fake_send
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    fake_config.REQUEST_DELAY_SECONDS = 0  # N3：本測不驗延遲值，歸零避免 25 天 × 地板 sleep
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result, _code = scraper.run_scraper(start, end)  # 例外不得逃出 run_scraper
        assert len(result) == 25
        assert len(attempts) == 2
        assert _dates_in_message(attempts[0]) == dates[:20]
        assert _dates_in_message(attempts[1]) == dates[20:]
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        # 第一批（拋例外）未標記、第二批已標記
        assert set(state['notified']) == {scraper.dedup_key(d) for d in dates[20:]}
        assert all(v == 3999.0 for v in state['notified'].values())
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay


def test_run_scraper_build_raises_first_batch_unmarked_second_marked():
    # build 移入每批 try：組訊息拋例外只讓該批未送達，後續批次照常送出並標記
    sends = []
    real_build = scraper.build_found_message
    real_chunk = scraper.chunk_found_flights
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    build_calls = []

    def flaky_build(batch, **kwargs):
        build_calls.append(1)
        if len(build_calls) == 1:
            raise RuntimeError('build boom secretmarker')
        return real_build(batch, **kwargs)

    scraper.build_found_message = flaky_build
    scraper.chunk_found_flights = lambda items, suffix='': [[f] for f in items]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scraper.run_scraper(FUTURE, FUTURE2)  # 不得因 build 例外崩潰
        assert len(sends) == 1
        assert _dates_in_message(sends[0]) == [FUTURE2]
        out = buf.getvalue()
        assert 'RuntimeError' in out  # 僅 class name
        assert 'secretmarker' not in out and 'build boom' not in out
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert set(state['notified']) == {scraper.dedup_key(FUTURE2)}
    finally:
        scraper.build_found_message = real_build
        scraper.chunk_found_flights = real_chunk
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state


def test_run_scraper_duplicate_delivered_keys_store_min_price():
    # delivered 含重複航線鍵時 delta 取 MIN：3500 在後寫若用 dict comprehension 會覆蓋低價 3000
    sends = []
    real_chunk = scraper.chunk_found_flights
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.chunk_found_flights = lambda items, suffix='': [[
        {'date': FUTURE, 'price': 3000.0, 'link': 'https://x'},
        {'date': FUTURE, 'price': 3500.0, 'link': 'https://x'},
    ]]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1
        assert sends[0].count(f'日期: {FUTURE}') == 2
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][scraper.dedup_key(FUTURE)] == 3000.0
    finally:
        scraper.chunk_found_flights = real_chunk
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state


def test_run_scraper_route_change_resends_same_route_suppresses():
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    real_to = fake_config.TO_CITY
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {f'SPK->TPE|{FUTURE}': 3999.0}}, f)
        fake_config.TO_CITY = 'OSA'  # 航線變更：同日期同價也須重發
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1
        assert 'SPK->OSA' in sends[0]
        # 新航線 delta 存入後，舊航線鍵仍須保留（聯集合併，不得被新航線快照蓋掉）
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][f'SPK->TPE|{FUTURE}'] == 3999.0
        assert state['notified'][scraper.dedup_key(FUTURE)] == 3999.0  # 此時 TO_CITY=OSA
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1  # 同航線同價：不再發
    finally:
        fake_config.TO_CITY = real_to
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state


def test_run_scraper_price_rise_no_send_then_drop_sends():
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {scraper.dedup_key(FUTURE): 3000.0}}, f)
        scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert sends == []  # 漲價：已通知的 3000 不重發
        scraper.query_one_resource = lambda date, rt: (True, 2999.0, None)
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1  # 跌破已通知價：再發
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][scraper.dedup_key(FUTURE)] == 2999.0
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state


def test_run_scraper_invalid_notified_values_treated_as_new_and_healed():
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    try:
        for bad in (True, 0, -5, 'abc'):
            sends = []
            scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump({'notified': {scraper.dedup_key(FUTURE): bad}}, f)
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(FUTURE, FUTURE)
            assert len(sends) == 1, bad
            with open(state_path, 'r', encoding='utf-8') as f:
                state = json.load(f)
            assert state['notified'][scraper.dedup_key(FUTURE)] == 3999.0, bad
            assert state['version'] == 2, bad
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state


def test_save_state_merge_min_price_wins_over_stale_snapshot():
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.STATE_FILE = state_path
    key = scraper.dedup_key(FUTURE)
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {key: 3000.0}}, f)
        scraper.save_state({'notified': {key: 3500.0}})  # 舊快照較高價不得抬高
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f)['notified'][key] == 3000.0
        scraper.save_state({'notified': {key: 2500.0}})  # 反向亦取 MIN
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f)['notified'][key] == 2500.0
    finally:
        scraper.STATE_FILE = real_state


def test_legacy_date_only_key_does_not_suppress_and_is_pruned():
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {FUTURE: 3999.0}}, f)  # legacy 無 '|' 鍵
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1  # 同價也不得被 legacy 抑制
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert FUTURE not in state['notified']  # save 後已 pruning
        assert state['notified'][scraper.dedup_key(FUTURE)] == 3999.0
        assert state['version'] == 2
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state


def test_send_notification_text_return_values():
    cfg = fake_config
    saved = {k: getattr(cfg, k, '') for k in (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')}
    try:
        # sub-case 1：預設 fake config（所有管道皆未設定）→ 回傳 False
        real = with_mocked_post({'ok': True}, 200)  # 防禦性 mock，確保不打網路
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert scraper.send_notification_text('測試') is False
            assert 'LINE 通知未設定' in buf.getvalue()
        finally:
            restore_post(real)

        # sub-case 2：Telegram 設定且 post 回 200 ok → True（GMAIL_USER 清空、GMAIL_PASSWORD 非 str 樣本 → Email 略過）
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = None  # 非 str 樣本（falsy，等同未設定），Email 管道不得送出
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        real = with_mocked_post({'ok': True, 'result': {}}, 200)
        try:
            assert scraper.send_notification_text('測試') is True
        finally:
            restore_post(real)

        # sub-case 3：Telegram post 回 500 ok=False → False
        real = with_mocked_post({'ok': False, 'description': 'x'}, 500)
        try:
            assert scraper.send_notification_text('測試') is False
        finally:
            restore_post(real)

        # sub-case 4：Telegram post 回 200 但非 dict JSON → False（isinstance 防護）
        real = with_mocked_post(['not', 'a', 'dict'], 200)
        try:
            assert scraper.send_notification_text('測試') is False
        finally:
            restore_post(real)

        # sub-case 5：LINE 設定（Telegram 清空）→ 200 回 True；401 回 False
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        real = with_mocked_post({'sentMessages': []}, 200)
        try:
            assert scraper.send_notification_text('測試') is True
        finally:
            restore_post(real)
        real = with_mocked_post({}, 401)
        try:
            assert scraper.send_notification_text('測試') is False
        finally:
            restore_post(real)

        # sub-case 6：LINE 為佔位符（YOUR_ 開頭，略過）＋ Telegram 正常 → True
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'YOUR_LINE_TOKEN'
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        real = with_mocked_post({'ok': True, 'result': {}}, 200)
        try:
            assert scraper.send_notification_text('測試') is True
        finally:
            restore_post(real)

        # sub-case 7：adapter 逸出非 KeyboardInterrupt 的 BaseException → 只印類別名
        # （不印例外原文）、無結果可保留時回 False
        real_send = notification_util.send_notification

        class Boom(BaseException):
            pass

        def raising_boom(*a, **k):
            raise Boom('boom-secret-detail')

        try:
            notification_util.send_notification = raising_boom
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert scraper.send_notification_text('測試') is False
            out = buf.getvalue()
            assert 'Boom' in out and 'boom-secret-detail' not in out, out
        finally:
            notification_util.send_notification = real_send

        # sub-case 8：已取得結果後（列印 adapter 訊息期間）逸出 BaseException →
        # 回 result.any_sent（已送達管道不得被回報為 False）
        delivered = notification_util.NotificationResult()
        delivered.line = notification_util.SENT

        class HostileMessages:
            def __iter__(self):
                raise Boom('boom-secret-detail')

        delivered.messages = HostileMessages()
        try:
            notification_util.send_notification = lambda *a, **k: delivered
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text_detailed('測試')
            assert result is delivered
            assert result.line == notification_util.SENT
            assert result.any_sent is True
            out = buf.getvalue()
            assert out == '通知發送發生未預期錯誤（Boom），停止後續通知發送\n'
            assert 'boom-secret-detail' not in out
        finally:
            notification_util.send_notification = real_send

        # sub-case 9：GeneratorExit 與 KeyboardInterrupt 仍向上拋（不得被轉成 False）
        for exc in (GeneratorExit(), KeyboardInterrupt()):
            def raising_interrupt(*a, _exc=exc, **k):
                raise _exc
            notification_util.send_notification = raising_interrupt
            try:
                try:
                    scraper.send_notification_text('測試')
                except BaseException as caught:
                    assert caught is exc
                else:
                    raise AssertionError(f'{exc.__class__.__name__} 應向上拋')
            finally:
                notification_util.send_notification = real_send
    finally:
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_send_notification_text_detailed_per_channel_results():
    # detailed 包裝：壞 LINE（HTTP 401）＋未設定 Email＋好 Telegram →
    # result 逐管道 failed/disabled/sent、any_sent True，bool 包裝同 config 仍 True；
    # detailed 不新增輸出（stdout 與既有路徑相同、不含任何憑證原值）。
    cfg = fake_config
    saved = {k: getattr(cfg, k, '') for k in (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')}
    real_post = scraper.requests.post
    env_var = scraper.NOTIFY_HTTP_DETAIL_ENV_VAR
    _env_missing = object()
    prev_env = os.environ.get(env_var, _env_missing)
    line_token = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
    tg_token = '123456789:AAFakeTokenForTests_0123456789'

    def routed_post(url, *a, **k):
        if 'api.line.me' in url:
            return fake_resp({}, 401)
        return fake_resp({'ok': True, 'result': {}}, 200)

    try:
        os.environ.pop(env_var, None)
        cfg.LINE_CHANNEL_ACCESS_TOKEN = line_token
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = tg_token
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = routed_post
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text_detailed('測試')
        out = buf.getvalue()
        assert isinstance(result, notification_util.NotificationResult)
        assert (result.line, result.email, result.telegram) == ('failed', 'disabled', 'sent')
        assert result.any_sent is True
        assert result.to_dict()['line'] == 'failed'
        assert result.to_dict()['email'] == 'disabled'
        assert result.to_dict()['telegram'] == 'sent'
        assert result.to_dict()['any_sent'] is True
        assert result.http_statuses == {'line': 401, 'telegram': 200}
        assert 'LINE notification' in out or 'Failed to send LINE' in out, out
        assert line_token not in out and tg_token not in out, out
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert scraper.send_notification_text('測試') is True
    finally:
        scraper.requests.post = real_post
        if prev_env is _env_missing:
            os.environ.pop(env_var, None)
        else:
            os.environ[env_var] = prev_env
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_send_notification_text_detailed_all_failed_and_all_disabled():
    # detailed 包裝：全管道失敗 → any_sent False、各管道 failed，bool 同為 False；
    # 全部未設定 → 各管道 disabled、any_sent False，bool 同為 False。
    cfg = fake_config
    saved = {k: getattr(cfg, k, '') for k in (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')}
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib
    real_send_notification = notification_util.send_notification
    env_var = scraper.NOTIFY_HTTP_DETAIL_ENV_VAR
    _env_missing = object()
    prev_env = os.environ.get(env_var, _env_missing)
    password = 'FAKE_GMAIL_PASSWORD_DETAILED_123456'

    def routed_post_fail(url, *a, **k):
        if 'api.line.me' in url:
            return fake_resp({}, 401)
        return fake_resp({'ok': False, 'description': 'x'}, 400)

    class RaisingSMTP:
        def __init__(self, *a, **k):
            raise RuntimeError('smtp-boom-secret-detail')

    def set_all_empty():
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''

    try:
        os.environ.pop(env_var, None)
        # 全部未設定 → 全部 disabled、any_sent False
        set_all_empty()
        scraper.requests.post = routed_post_fail
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text_detailed('測試')
        assert (result.line, result.email, result.telegram) == ('disabled', 'disabled', 'disabled')
        assert result.any_sent is False
        assert result.to_dict()['any_sent'] is False
        assert result.adapter_error_type is None
        assert result.delivery_unknown is False
        assert result.to_dict()['adapter_error_type'] is None
        assert result.to_dict()['delivery_unknown'] is False
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert scraper.send_notification_text('測試') is False

        # 全部設定但全部失敗（LINE 401／SMTP 建構拋錯／Telegram 400）→ 全部 failed
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = 'sender@gmail.com'
        cfg.GMAIL_PASSWORD = password
        cfg.TO_EMAIL = 'receiver12345@example.com'
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        notification_util.smtplib = types.SimpleNamespace(SMTP=RaisingSMTP)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text_detailed('測試')
        out = buf.getvalue()
        assert (result.line, result.email, result.telegram) == ('failed', 'failed', 'failed')
        assert result.any_sent is False
        assert result.error_types.get('email') == 'RuntimeError'
        assert 'smtp-boom-secret-detail' not in out and password not in out, out
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert scraper.send_notification_text('測試') is False

        # adapter 逸出未預期例外（尚未取得結果）→ detailed 回全 disabled 的新
        # NotificationResult（any_sent False），只印例外類別名不印原文，bool
        # 同為 False，兩者都不外拋
        def raising_send(*a, **k):
            raise RuntimeError('detailed-boom-secret')

        notification_util.send_notification = raising_send
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text_detailed('測試')
        out = buf.getvalue()
        assert isinstance(result, notification_util.NotificationResult)
        assert (result.line, result.email, result.telegram) == ('disabled', 'disabled', 'disabled')
        assert result.any_sent is False
        assert result.adapter_error_type == 'RuntimeError'
        assert result.delivery_unknown is True
        assert result.to_dict()['adapter_error_type'] == 'RuntimeError'
        assert result.to_dict()['delivery_unknown'] is True
        assert 'detailed-boom-secret' not in repr(result.to_dict())
        assert out == '通知發送發生未預期錯誤（RuntimeError），停止後續通知發送\n'
        assert 'detailed-boom-secret' not in out
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert scraper.send_notification_text('測試') is False
        assert buf.getvalue() == '通知發送發生未預期錯誤（RuntimeError），停止後續通知發送\n'

    finally:
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib
        notification_util.send_notification = real_send_notification
        if prev_env is _env_missing:
            os.environ.pop(env_var, None)
        else:
            os.environ[env_var] = prev_env
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_send_notification_text_detailed_invalid_adapter_returns():
    # Invalid adapter returns are isolated from the genuine all-disabled case, so
    # these assertions remain reachable even without newer default metadata fields.
    real_send_notification = notification_util.send_notification

    class InvalidResult:
        def __str__(self):
            return 'invalid-result-secret'

    try:
        for invalid_result, expected_type in ((None, 'NoneType'), (InvalidResult(), 'InvalidResult')):
            notification_util.send_notification = lambda *a, _result=invalid_result, **k: _result
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text_detailed('測試')
            out = buf.getvalue()
            assert result.adapter_error_type == expected_type
            assert result.delivery_unknown is True
            assert (result.line, result.email, result.telegram) == ('disabled', 'disabled', 'disabled')
            assert result.any_sent is False
            assert result.to_dict()['adapter_error_type'] == expected_type
            assert result.to_dict()['delivery_unknown'] is True
            assert out == f'通知發送發生未預期錯誤（{expected_type}），停止後續通知發送\n'
            assert 'invalid-result-secret' not in out

            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert scraper.send_notification_text('測試') is False
            assert buf.getvalue() == f'通知發送發生未預期錯誤（{expected_type}），停止後續通知發送\n'
    finally:
        notification_util.send_notification = real_send_notification


def test_send_notification_text_detailed_preserves_result_when_stdout_fails():
    delivered = notification_util.NotificationResult()
    delivered.line = notification_util.SENT
    delivered.messages = [('info', 'sent successfully')]
    real_send_notification = notification_util.send_notification

    class RaisingStdout:
        def __init__(self, error):
            self.error = error

        def write(self, _text):
            raise self.error

    try:
        notification_util.send_notification = lambda *a, **k: delivered

        # A normal stdout failure after adapter success cannot replace or roll back
        # the already-obtained result.
        with contextlib.redirect_stdout(RaisingStdout(RuntimeError('stdout failed'))):
            result = scraper.send_notification_text_detailed('測試')
        assert result is delivered
        assert result.line == notification_util.SENT
        assert result.any_sent is True

        # Output failures with process-control exceptions retain their propagation
        # semantics even though the valid result was already obtained.
        for exc in (KeyboardInterrupt(), GeneratorExit()):
            try:
                with contextlib.redirect_stdout(RaisingStdout(exc)):
                    scraper.send_notification_text_detailed('測試')
            except BaseException as caught:
                assert caught is exc
            else:
                raise AssertionError(f'{exc.__class__.__name__} 應向上拋')
    finally:
        notification_util.send_notification = real_send_notification


def test_send_notification_text_preserves_masked_http_summary():
    # P2：scraper wrapper 明確 opt-in masked_body——互動 stdout 保留脫敏後的
    # 良性錯誤摘要與狀態碼，已知憑證仍須遮蔽，wrapper 回 False（全管道失敗）。
    cfg = fake_config
    saved = {k: getattr(cfg, k, '') for k in (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')}
    line_token = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
    tg_token = '123456789:AAFakeTokenForTests_0123456789'
    real_post = scraper.requests.post
    line_canary = 'UNKNOWN_SCRAPER_CANARY_5c19'
    tg_canary = 'UNKNOWN_SCRAPER_TG_CANARY_81d0'
    env_var = scraper.NOTIFY_HTTP_DETAIL_ENV_VAR
    _env_missing = object()
    prev_env = os.environ.get(env_var, _env_missing)

    def routed_post(url, *a, **k):
        if 'api.line.me' in url:
            return fake_resp(
                f'upstream unavailable benign line summary {line_canary} for {line_token}', 503)
        return fake_resp(
            {'ok': False,
             'description': f'bad request benign tg summary {tg_canary} echo {tg_token}'}, 400)

    def run_once():
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('測試')
        return result, buf.getvalue()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = line_token
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = tg_token
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = routed_post

        # 未設定環境變數（手動互動執行）：masked_body 保留脫敏摘要（含未知
        # 片段——此為手動路徑既有取捨，排程器路徑由下方 'status' 降級關閉）
        os.environ.pop(env_var, None)
        result, out = run_once()
        assert result is False
        assert 'HTTP 503' in out
        assert 'HTTP 400' in out
        assert 'benign line summary' in out
        assert 'benign tg summary' in out
        assert line_canary in out and tg_canary in out
        assert '***' in out
        assert line_token not in out
        assert tg_token not in out
        assert '(response body omitted)' not in out

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            detailed = scraper.send_notification_text_detailed('測試')
        detailed_dict = detailed.to_dict()
        masked_diagnostics = '\n'.join(message for _, message in detailed.messages)
        serialized_masked_diagnostics = '\n'.join(
            message for _, message in detailed_dict['messages'])
        assert line_canary in masked_diagnostics and tg_canary in masked_diagnostics
        assert line_token not in masked_diagnostics
        assert tg_token not in masked_diagnostics
        assert line_canary in serialized_masked_diagnostics
        assert tg_canary in serialized_masked_diagnostics
        assert line_token not in serialized_masked_diagnostics
        assert tg_token not in serialized_masked_diagnostics
        assert detailed_dict['http_statuses'] == {'line': 503, 'telegram': 400}

        # 環境變數精確 'status'（排程器子程序）：降級為只留狀態碼，未知片段
        # 與良性摘要皆不得進 stdout（stdout 會被排程器寫入 schedule_log.log）
        os.environ[env_var] = 'status'
        result, out = run_once()
        assert result is False
        assert 'HTTP 503' in out
        assert 'HTTP 400' in out
        assert '(response body omitted)' in out
        assert line_canary not in out and tg_canary not in out
        assert 'benign line summary' not in out
        assert 'benign tg summary' not in out
        assert line_token not in out
        assert tg_token not in out

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            detailed = scraper.send_notification_text_detailed('測試')
        detailed_dict = detailed.to_dict()
        assert detailed_dict['http_statuses'] == {'line': 503, 'telegram': 400}
        diagnostics = '\n'.join(message for _, message in detailed_dict['messages'])
        assert 'HTTP 503' in diagnostics and 'HTTP 400' in diagnostics
        assert '(response body omitted)' in diagnostics
        assert line_canary not in diagnostics and tg_canary not in diagnostics
        assert 'benign line summary' not in diagnostics
        assert 'benign tg summary' not in diagnostics

        # 其他環境值（含 'masked_body' 本身）：降級專用，不得改變既有行為
        os.environ[env_var] = 'masked_body'
        result, out = run_once()
        assert result is False
        assert 'benign line summary' in out
        assert 'benign tg summary' in out
        assert line_canary in out and tg_canary in out
        assert '***' in out
        assert line_token not in out
        assert tg_token not in out
        assert '(response body omitted)' not in out
    finally:
        scraper.requests.post = real_post
        if prev_env is _env_missing:
            os.environ.pop(env_var, None)
        else:
            os.environ[env_var] = prev_env
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_notify_http_detail_env_var_mirrored_in_scraper_and_scheduler():
    # scraper 與 run_schedule 不得互相 import，故 NOTIFY_HTTP_DETAIL_ENV_VAR
    # 須兩處鏡像同一字面值；此 pin 防止單邊改名造成降級環境變數失效。
    # run_schedule 於函式內匯入：套件 fixture 已安裝假 config，頂層計算
    # timeout 等不依賴真實設定檔。
    import run_schedule
    assert scraper.NOTIFY_HTTP_DETAIL_ENV_VAR == run_schedule.NOTIFY_HTTP_DETAIL_ENV_VAR


def test_send_notification_text_flattens_forged_exception_class_name():
    # BaseException 邊界印出／回傳的類別名須經 one_line 壓成單行：惡意類別名
    # 含換行（FORGED_LINE）不得偽造出一行新日誌或結果欄位。
    real_send = notification_util.send_notification
    Forged = type('Bad\nFORGED_LINE', (RuntimeError,), {})

    def raising_forged(*a, **k):
        raise Forged('boom-secret-detail')

    try:
        notification_util.send_notification = raising_forged
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text_detailed('測試')
        out = buf.getvalue()
        assert result.adapter_error_type == 'Bad FORGED_LINE'
        assert result.delivery_unknown is True
        assert out.count('\n') == 1, out
        assert 'Bad\nFORGED_LINE' not in out, out
        assert '\nFORGED_LINE' not in out, out
        assert 'Bad FORGED_LINE' in out, out
        assert 'boom-secret-detail' not in out, out
    finally:
        notification_util.send_notification = real_send


def test_send_notification_text_uses_fixed_fallback_for_unprintable_type_names():
    # Error class names are normally plain strings, but a dynamically changed
    # __name__ can be a str subclass whose __str__ raises SystemExit. Formatting
    # diagnostics must fail closed without escaping the wrapper; process-control
    # exceptions raised during formatting must still propagate.
    real_send = notification_util.send_notification

    class UnprintableName(str):
        def __str__(self):
            raise SystemExit('class-name-formatting-secret')

    class ForgedError(RuntimeError):
        pass

    class InvalidResult:
        pass

    ForgedError.__name__ = UnprintableName('ForgedError')
    InvalidResult.__name__ = UnprintableName('InvalidResult')

    try:
        def raise_forged(*a, **k):
            raise ForgedError('exception-detail-secret')

        notification_util.send_notification = raise_forged
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text_detailed('測試')
        assert result.adapter_error_type == '***'
        assert result.delivery_unknown is True
        assert buf.getvalue() == '通知發送發生未預期錯誤（***），停止後續通知發送\n'
        assert 'class-name-formatting-secret' not in buf.getvalue()
        assert 'exception-detail-secret' not in buf.getvalue()

        # An invalid adapter return follows the same safe type-name path.
        notification_util.send_notification = lambda *a, **k: InvalidResult()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text_detailed('測試')
        assert result.adapter_error_type == '***'
        assert result.delivery_unknown is True
        assert buf.getvalue() == '通知發送發生未預期錯誤（***），停止後續通知發送\n'
        assert 'class-name-formatting-secret' not in buf.getvalue()

        # A valid result remains authoritative if formatting an iteration error
        # fails; only the fixed fallback diagnostic is emitted.
        delivered = notification_util.NotificationResult()
        delivered.line = notification_util.SENT

        def raising_messages():
            yield ('info', 'already delivered')
            raise ForgedError('iteration-detail-secret')

        delivered.messages = raising_messages()
        notification_util.send_notification = lambda *a, **k: delivered
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text_detailed('測試')
        assert result is delivered
        assert result.any_sent is True
        assert buf.getvalue() == (
            'already delivered\n'
            '通知發送發生未預期錯誤（***），停止後續通知發送\n')
        assert 'class-name-formatting-secret' not in buf.getvalue()
        assert 'iteration-detail-secret' not in buf.getvalue()

        # KeyboardInterrupt and GeneratorExit are never converted to fallback.
        for process_control in (KeyboardInterrupt(), GeneratorExit()):
            class InterruptingName(str):
                def __str__(self):
                    raise process_control

            class InterruptingError(RuntimeError):
                pass

            InterruptingError.__name__ = InterruptingName('InterruptingError')

            def raise_process_control(*a, **k):
                raise InterruptingError('detail')

            notification_util.send_notification = raise_process_control
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    scraper.send_notification_text_detailed('測試')
            except type(process_control) as caught:
                assert caught is process_control
            else:
                raise AssertionError(f'{type(process_control).__name__} 應向上拋')
    finally:
        notification_util.send_notification = real_send


def test_total_failure_alert_respects_send_success():
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)
    sends = []
    subjects = []
    ret = [False]
    scraper.query_one_resource = lambda date, rt: (False, None, 'boom')

    def fake_send(text, subject=None):
        sends.append(text)
        subjects.append(subject)
        return ret[0]

    scraper.send_notification_text = fake_send
    scraper.STATE_FILE = state_tmp
    try:
        # 第一次：全部查詢失敗，但通知送失敗 → 不寫入冷卻狀態
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1
        assert subjects == [scraper.FAILURE_ALERT_EMAIL_SUBJECT]  # 全滅告警使用專屬主旨
        state = {}
        if os.path.exists(state_tmp):
            with open(state_tmp, 'r', encoding='utf-8') as f:
                state = json.load(f)
        assert 'last_failure_alert' not in state
        # 第二次：通知送成功 → 寫入冷卻狀態
        ret[0] = True
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 2
        with open(state_tmp, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert 'last_failure_alert' in state
        # 第三次：冷卻期內，不再送出（狀態只有成功後才寫入）
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 2
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


# H3：test_sanitize_masks_secrets 不以 pytest.mark.parametrize 拆分——run_all() 以零參數直接呼叫 test_*（t()），parametrize 會破壞直接執行路徑；且各 sub-case 的 setup／assert 並不一致（改 config、link 保留、樣式遮蔽等）。
def test_sanitize_masks_secrets():
    real_line = getattr(fake_config, 'LINE_CHANNEL_ACCESS_TOKEN', '')
    real_tg = getattr(fake_config, 'TELEGRAM_BOT_TOKEN', '')
    try:
        _test_sanitize_masks_secrets_body()
    finally:
        fake_config.TELEGRAM_BOT_TOKEN = real_tg
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = real_line


def _test_sanitize_masks_secrets_body():
    fake_config.TELEGRAM_BOT_TOKEN = 'TOKEN_SECRET_123'
    fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'LINE_SECRET_ABCDEF'
    leaked = 'Error for https://api.telegram.org/botTOKEN_SECRET_123/sendMessage and line https://api.line.me/v2/bot/message/push TOKEN_SECRET_123 LINE_SECRET_ABCDEF proxy http://u:p@127.0.0.1:1/x'
    out = scraper.sanitize(leaked)
    assert 'TOKEN_SECRET_123' not in out
    assert 'LINE_SECRET_ABCDEF' not in out
    assert 'u:p@' not in out
    # 連結不可被誤傷
    link = '連結: https://flight.eztravel.com.tw/tickets-oneway-spk-tpe/?outbounddate=01%2F12%2F2026'
    assert scraper.sanitize(link) == link
    assert '2026-12-01' in scraper.sanitize('日期: 2026-12-01')
    # config 無法 import 的語法錯誤場景：用樣式遮蔽
    leaked2 = "  File \"config.py\", line 3\nLINE_CHANNEL_ACCESS_TOKEN = 'SYNTHETIC_FAKE_LINE_TOKEN_0123456789abcdefghijklmnopqrstuvwxyz'\n"
    out2 = scraper.sanitize(leaked2)
    assert 'SYNTHETIC_FAKE_LINE_TOKEN_0123456789abcdefghijklmnopqrstuvwxyz' not in out2
    # v1 引號未閉合
    out3 = scraper.sanitize("LINE_CHANNEL_ACCESS_TOKEN = 'SYNTHETIC_FAKE_LINE_TOKEN_0123456789abcdefghijklmnopqrstuvwxyz")
    assert 'SYNTHETIC_FAKE_LINE_TOKEN_0123456789abcdefghijklmnopqrstuvwxyz' not in out3
    # v2 裸貼無引號（BotFather 標準複製法）
    out4 = scraper.sanitize('TELEGRAM_BOT_TOKEN = FAKE_TELEGRAM_TOKEN_FOR_TESTS_0123456789abcdefGHIJKL')
    assert 'FAKE_TELEGRAM_TOKEN_FOR_TESTS_0123456789abcdefGHIJKL' not in out4
    # v6 NameError 內嵌 secret
    out5 = scraper.sanitize("NameError: name 'fakegmailapppassword0xDEADBEEF1234567890' is not defined")
    assert 'fakegmailapppassword0xDEADBEEF1234567890' not in out5


def test_sanitize_never_crashes_on_nul():
    # 惡意/損毀的上游回應含 NUL：sanitize 不得丟例外（曾導致排程器長駐進程死亡）
    out = scraper.sanitize('日期 2026-12-01 \x0012\x00 後續')
    # 不得整段 fail-safe 丟棄：非 NUL 內容與日期須保留，NUL 僅被清空
    assert isinstance(out, str)
    assert out != '***（脫敏失敗）'
    assert '\x00' not in out
    assert '日期' in out and '2026-12-01' in out and '12' in out and '後續' in out
    out2 = scraper.sanitize('\x00\x00\x00' + 'x' * 3000 + '\x00')
    assert isinstance(out2, str)
    assert out2 != '***（脫敏失敗）'
    # Phase 3：精確比對前控制字元以空字串清除（舊行為以空白取代），NUL 不再留下空格
    assert out2 == 'x' * 3000


def test_send_notification_text_tolerates_nonstr_config():
    # 非 str 的 config 值（int / bool / None）不得讓通知流程崩潰；並驗證略過訊息確實印出
    cfg = fake_config
    saved = {k: getattr(cfg, k, '') for k in (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')}
    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'YOUR_LINE_TOKEN'
        cfg.LINE_USER_ID = 12345
        cfg.GMAIL_USER = 'YOUR_EMAIL@gmail.com'
        cfg.GMAIL_PASSWORD = None
        cfg.TO_EMAIL = 'RECEIVER_EMAIL@gmail.com'
        cfg.TELEGRAM_BOT_TOKEN = 'YOUR_TELEGRAM_BOT_TOKEN'
        cfg.TELEGRAM_CHAT_ID = -1001234567890  # 未加引號的 int
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scraper.send_notification_text('測試')  # 不得拋出例外
        out = buf.getvalue()
        assert '未設定' in out or '佔位符' in out
        # 非 str 的 TELEGRAM_BOT_TOKEN（None）＋ int chat_id：也不得崩潰
        cfg.TELEGRAM_BOT_TOKEN = None
        cfg.TELEGRAM_CHAT_ID = -1001234567890
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scraper.send_notification_text('測試')
        assert 'TELEGRAM' in buf.getvalue() or 'Telegram' in buf.getvalue()
        # GMAIL_PASSWORD 用 True（bool 也是 int 子類別）當非 str 樣本：
        # GMAIL_USER 仍為 YOUR_ 佔位符、TO_EMAIL 仍為 RECEIVER_ 佔位符，
        # 故 Email 管道須被略過（印「未設定」）且所有管道皆略過 → 回 False
        cfg.GMAIL_PASSWORD = True
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('測試')
        assert result is False
        assert 'Email 通知未設定' in buf.getvalue()
    finally:
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_send_notification_text_gate_blocks_when_get_config_none():
    # Round-2 Phase 4：scraper 發送閘門——get_config() 回 None 時
    # send_notification_text 直接回 False，不得呼叫任何管道（post/SMTP）。
    cfg = fake_config
    saved = {k: getattr(cfg, k, '') for k in (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')}
    real_get_config = scraper.get_config
    real_post = scraper.requests.post
    real_smtp = notification_util.smtplib.SMTP
    post_calls = []
    smtp_calls = []

    def counting_post(*a, **k):
        post_calls.append((a, k))
        raise AssertionError('get_config 為 None 時不得呼叫 requests.post')

    def counting_smtp(*a, **k):
        smtp_calls.append((a, k))
        raise AssertionError('get_config 為 None 時不得呼叫 SMTP')

    try:
        # 三管道皆設為可送出值：若閘門失效必然會嘗試 post/SMTP
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = 'fake-user@example.com'
        cfg.GMAIL_PASSWORD = 'FAKE_GMAIL_PASSWORD_FOR_TESTS_1234567890'
        cfg.TO_EMAIL = 'target-recipient@example.com'
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.get_config = lambda: None
        scraper.requests.post = counting_post
        notification_util.smtplib.SMTP = counting_smtp
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('測試')
        assert result is False
        assert '通知設定無法使用' in buf.getvalue()
        # 真正的 config 遺失（非權限阻斷）不得出現 chmod 600 權限警告
        assert 'chmod 600' not in buf.getvalue()
        assert post_calls == []
        assert smtp_calls == []
    finally:
        scraper.get_config = real_get_config
        scraper.requests.post = real_post
        notification_util.smtplib.SMTP = real_smtp
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_send_notification_mid_send_config_loss_stops_remaining_channels():
    # OPTIONAL 3：LINE 已送達後 get_config() 再查回 None（config 中途失效）→
    # 印失效訊息並回傳目前 sent（True），不再嘗試 Email／Telegram 管道。
    cfg = fake_config
    saved = {k: getattr(cfg, k, '') for k in (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')}
    real_get_config = scraper.get_config
    real_post = scraper.requests.post
    captured = []

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        captured.append((url, k))
        return R()

    _values = iter([cfg, None])
    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.get_config = lambda: next(_values)
        scraper.requests.post = fake_post
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('測試')
        out = buf.getvalue()
        assert result is True
        assert '通知設定已失效（config 刪除/不可讀/內容無效），略過剩餘通知管道' in out
        assert 'Email 通知未設定' not in out
        assert len(captured) == 1
        assert 'api.line.me' in captured[0][0]
    finally:
        scraper.get_config = real_get_config
        scraper.requests.post = real_post
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_send_notification_mid_send_second_recheck_blocks_telegram():
    # Round-2 Phase 5 [BLOCKING]：第二道中途再查（Email 送出後）回 None →
    # Email 已送達（回 True、SMTP 一次）、失效訊息印出、Telegram 不得送
    # （requests.post 零呼叫）。若移除第二道再查，Telegram 將以 cfg 送出而失敗本測試。
    cfg = types.SimpleNamespace(
        LINE_CHANNEL_ACCESS_TOKEN='',
        LINE_USER_ID='',
        GMAIL_USER='sender@gmail.com',
        GMAIL_PASSWORD='fake_app_password_value_123456',
        TO_EMAIL='receiver12345@example.com',
        TELEGRAM_BOT_TOKEN='123456789:AAFakeTokenForTests_0123456789',
        TELEGRAM_CHAT_ID='123456789',
    )
    real_get_config = scraper.get_config
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib
    get_calls = []
    post_calls = []
    smtp_instances = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            smtp_instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def starttls(self, *a, **k):
            return None

        def login(self, *a, **k):
            return None

        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent = getattr(self, 'sent', 0) + 1
            return {}

        def quit(self):
            return None

        def close(self):
            return None

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        post_calls.append((url, k))
        return R()

    _seq = [cfg, cfg, None]

    def fake_get_config():
        get_calls.append(1)
        return _seq.pop(0) if _seq else None

    try:
        scraper.get_config = fake_get_config
        scraper.requests.post = fake_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('測試')
        out = buf.getvalue()
        assert result is True  # Email 已送達
        assert len(smtp_instances) == 1 and getattr(smtp_instances[0], 'sent', 0) == 1
        assert post_calls == []  # LINE 未設定不送、Telegram 被第二道再查擋下
        assert '通知設定已失效（config 刪除/不可讀/內容無效），略過剩餘通知管道' in out
        assert len(get_calls) == 3  # 入口 + LINE 後再查 + Email 後再查
    finally:
        scraper.get_config = real_get_config
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib


def test_query_one_resource_string_code_and_hostile_message():
    # head.code 為字串 '0' 時仍視為成功（fail-closed 比較）
    real = with_mocked_post({'head': {'code': '0'}, 'data': None})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok is True
    # 惡意 message：含換行與超長內容 → err 必須單行且長度受限
    hostile = 'boom\n\x1b[2026-11-17] FAKE\x9b LOG LINE\u2028FORGED' + 'x' * 500
    real = with_mocked_post({'head': {'code': '400405', 'message': hostile}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok is False
    assert err is not None
    assert '\n' not in err and '\r' not in err
    assert '\x1b' not in err and '\x9b' not in err
    assert '\u2028' not in err
    assert len(err) < 400


def test_parse_price_non_finite():
    assert scraper.parse_price(float('inf')) is None
    assert scraper.parse_price(float('nan')) is None
    assert scraper.parse_price('inf') is None
    assert scraper.parse_price('nan') is None
    # JSON 無法表示的超大整數：isinstance(int) 分支 float() 會丟 OverflowError，必須回傳 None 而非崩潰
    assert scraper.parse_price(10**400) is None
    # 400 位數字字串：float() 得 inf（不丟例外），isfinite 過濾後必須回傳 None
    assert scraper.parse_price('9' * 400) is None


def test_head_code_zero_float():
    real = with_mocked_post({'head': {'code': 0.0}, 'data': None})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok is True


def test_found_cheap_notification_failure_does_not_mark_notified():
    real_query = scraper.query_one_resource
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)
    sends = []
    ret = [False]
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), ret[0])[1]
    scraper.STATE_FILE = state_tmp
    try:
        # 第一次：找到便宜票但通知送失敗 → 不寫入去重狀態
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1
        state = {}
        if os.path.exists(state_tmp):
            with open(state_tmp, 'r', encoding='utf-8') as f:
                state = json.load(f)
        assert 'notified' not in state or scraper.dedup_key(FUTURE) not in state.get('notified', {})
        # 第二次：通知送成功 → 寫入去重狀態
        ret[0] = True
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 2
        with open(state_tmp, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][scraper.dedup_key(FUTURE)] == 3999.0
        assert state['version'] == 2
        # 第三次：去重生效，不重發
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 2
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def test_request_delay_applies_except_final_request():
    real_time = scraper.time
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)
    sleeps = []
    scraper.time = types.SimpleNamespace(sleep=lambda s: sleeps.append(s), time=lambda: 1e12)
    scraper.query_one_resource = lambda date, rt: (True, 9999.0, None)  # 高於門檻，不會觸發通知
    scraper.STATE_FILE = state_tmp
    try:
        # 釘選實際 delay 值有被傳入 time.sleep（不只驗次數）
        fake_config.REQUEST_DELAY_SECONDS = 0.7
        scraper.run_scraper(FUTURE, FUTURE2)  # 2 日期 × 2 種 resourceType = 4 次請求
        assert sleeps == [0.7, 0.7, 0.7]  # 除了流程最後一次請求外，每次請求後都要延遲
        sleeps.clear()
        scraper.run_scraper(FUTURE, FUTURE)  # 1 日期 × 2 種 resourceType = 2 次請求
        assert sleeps == [0.7]
    finally:
        scraper.time = real_time
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def test_date_range_over_62_days_refuses_to_run():
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    env_backup = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    bomb_called = []

    def bomb(*a, **k):
        bomb_called.append(True)
        raise AssertionError('must not be called')

    try:
        os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        scraper.query_one_resource = bomb
        scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
        buf = io.StringIO()
        end = (datetime.now() + timedelta(days=29 + 70)).strftime('%Y-%m-%d')
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper(FUTURE, end)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
        out = buf.getvalue()
        assert '62' in out
        assert not bomb_called
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)
        if env_backup is None:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        else:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_backup


def test_date_range_over_400_days_refused_even_with_override():
    # >400 天：即使 EZTRAVEL_ALLOW_LONG_RANGE=1 也拒絕，且不得打任何 API
    real_post = scraper.requests.post
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    env_backup = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return fake_resp({'head': {'code': 0}, 'data': None})

    try:
        os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = '1'
        scraper.requests.post = counting_post
        scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
        now = datetime.now()
        start = (now + timedelta(days=30)).strftime('%Y-%m-%d')
        end = (now + timedelta(days=30 + 400)).strftime('%Y-%m-%d')  # 含首尾共 401 天
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper(start, end)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
        out = buf.getvalue()
        assert '400' in out
        assert calls == []
    finally:
        scraper.requests.post = real_post
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)
        if env_backup is None:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        else:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_backup


def test_date_range_exactly_400_days_allowed_with_override():
    # 恰好 400 天＋override：允許執行（mock 回無票成功）
    # N3：import 地板使 REQUEST_DELAY 為 0.3，本測以既有慣例直接歸零保持快速（不驗延遲值）
    real_post = scraper.requests.post
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    env_backup = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = '1'
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)
    calls = []

    def counting_post(*a, **k):
        calls.append((a, k))
        return fake_resp({'head': {'code': 0}, 'data': None})

    scraper.requests.post = counting_post
    scraper.STATE_FILE = state_tmp
    fake_config.REQUEST_DELAY_SECONDS = 0
    try:
        import request_ledger
        request_ledger.update_policy(
            scraper._request_ledger_path(), version=0, daily_limit=800,
            warning_percent=80, reserve_percent=0,
        )
        now = datetime.now()
        start = (now + timedelta(days=30)).strftime('%Y-%m-%d')
        end = (now + timedelta(days=30 + 399)).strftime('%Y-%m-%d')  # 含首尾共 400 天
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result, _code = scraper.run_scraper(start, end)
        assert result == []
        assert len(calls) == 400 * len(fake_config.RESOURCE_TYPES)
        assert '400' in buf.getvalue()
    finally:
        scraper.requests.post = real_post
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        if env_backup is None:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        else:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_backup
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def test_sanitize_util_single_source():
    import ast
    import sanitize_util
    assert scraper.sanitize is sanitize_util.sanitize
    run_schedule_path = os.path.join(ROOT, 'run_schedule.py')
    with open(run_schedule_path, 'r', encoding='utf-8') as f:
        schedule_source = f.read()
    # run_schedule 不應再 import sanitize 本體（僅 import sanitize_truncated 等）：
    # 以 AST 走訪 ImportFrom 節點涵蓋多行括號／順序／alias 變體，以原名
    # （alias.name）判斷，避免字串 regex 在多行寫法下逃逸或被
    # sanitize_truncated 前綴真空通過。
    schedule_tree = ast.parse(schedule_source, filename=run_schedule_path)
    sanitize_util_imports = [
        alias.name
        for node in ast.walk(schedule_tree)
        if isinstance(node, ast.ImportFrom) and node.module == 'sanitize_util'
        for alias in node.names
    ]
    assert 'sanitize' not in sanitize_util_imports, (
        'run_schedule 不得自 sanitize_util import sanitize 本體'
        f'（僅 sanitize_truncated 等）: {sanitize_util_imports}'
    )
    assert 'sanitize_truncated' in sanitize_util_imports, (
        'run_schedule 應自 sanitize_util import sanitize_truncated'
        f': {sanitize_util_imports}'
    )
    assert 'def _sanitize_impl' not in schedule_source
    assert 'def sanitize(' not in schedule_source
    scraper_path = os.path.join(ROOT, 'scraper.py')
    with open(scraper_path, 'r', encoding='utf-8') as f:
        scraper_source = f.read()
    assert 'def _sanitize_impl' not in scraper_source
    notification_path = os.path.join(ROOT, 'notification_util.py')
    with open(notification_path, 'r', encoding='utf-8') as f:
        notification_source = f.read()
    assert 'from sanitize_util import' in notification_source
    assert 'def _sanitize_impl' not in notification_source
    assert 'def sanitize(' not in notification_source
    assert '_PROVIDER_SECRET_ATTRS' not in notification_source
    assert '_mask_provider_cfg_secrets' not in notification_source


def test_sanitize_config_broken_fallback():
    import sanitize_util
    _absent = object()
    saved_config_module = sys.modules.get('config', _absent)
    # config 無法 import（例如 config.py 語法錯誤，這裡以 sys.modules['config'] = None 模擬）→ 退回樣式遮蔽
    sys.modules['config'] = None
    try:
        out = sanitize_util.sanitize(
            "LINE_CHANNEL_ACCESS_TOKEN = 'SYNTHETIC_FAKE_LINE_TOKEN_0123456789abcdefghijklmnopqrstuvwxyz'")
        assert 'SYNTHETIC_FAKE_LINE_TOKEN_0123456789abcdefghijklmnopqrstuvwxyz' not in out
        out2 = sanitize_util.sanitize('日期 2026-12-01')
        assert '2026-12-01' in out2
    finally:
        if saved_config_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_config_module


def _save_config_values(keys):
    return {k: getattr(fake_config, k, '') for k in keys}


def _restore_config_values(saved):
    for k, v in saved.items():
        setattr(fake_config, k, v)


def _set_config_module_none():
    _absent = object()
    saved = sys.modules.get('config', _absent)
    sys.modules['config'] = None
    return saved, _absent


def _restore_config_module(saved, absent):
    if saved is absent:
        sys.modules.pop('config', None)
    else:
        sys.modules['config'] = saved


def test_sanitize_padded_secret_masked():
    # 1. 設定值帶前後空白（發送端 strip 後使用）→ 精確遮蔽須比對 strip 後的值
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = '  TOKEN_SECRET_123  '
        out = scraper.sanitize('https://api.telegram.org/botTOKEN_SECRET_123/sendMessage')
        assert 'TOKEN_SECRET_123' not in out
    finally:
        _restore_config_values(saved)


def test_sanitize_non_str_token_masked():
    # 2. 非 str 設定值（int）：發送端以 str(value).strip() 使用，遮蔽須用同一正規化
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = 123456789012
        out = scraper.sanitize('leaked 123456789012 here')
        assert '123456789012' not in out
    finally:
        _restore_config_values(saved)


def test_sanitize_short_secret_masked():
    # 3. 短機密（5 碼）：長度門檻放寬至 >=3，短於舊門檻 6 的值亦遮
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = 'abc12'
        out = scraper.sanitize('leaked abc12 here')
        assert 'abc12' not in out
    finally:
        _restore_config_values(saved)


def test_sanitize_nested_secrets_longest_first():
    # 4. 短機密為長機密的前綴：須最長優先替換，否則短者先換會留下長者後綴
    saved = _save_config_values(('LINE_CHANNEL_ACCESS_TOKEN', 'TELEGRAM_BOT_TOKEN'))
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'NESTEDSECRETAAA111'
        fake_config.TELEGRAM_BOT_TOKEN = 'NESTEDSECRETAAA111SUFFIXZZZ999'
        out = scraper.sanitize('leaked NESTEDSECRETAAA111SUFFIXZZZ999 end')
        assert 'NESTEDSECRETAAA111SUFFIXZZZ999' not in out
        assert 'SUFFIXZZZ999' not in out
    finally:
        _restore_config_values(saved)


def test_sanitize_percent_encoded_secret_masked():
    # 5. 含 ':' 的機密以百分號編碼形式 (%3A) 出現時亦須遮蔽
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:ABCdefSECRET123xyz'
        out = scraper.sanitize('leaked 123456789%3AABCdefSECRET123xyz end')
        assert '123456789%3AABCdefSECRET123xyz' not in out
        assert '123456789:ABCdefSECRET123xyz' not in out
    finally:
        _restore_config_values(saved)


def test_sanitize_telegram_url_masked_with_broken_config():
    # 6. config 損毀（sys.modules['config'] = None）時，bot<TOKEN> URL 仍須遮蔽
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('https://api.telegram.org/bot82491357:AAABBBCCCDDD/sendMessage blah')
        assert '82491357' not in out
        assert 'AAABBBCCCDDD' not in out
        assert 'bot***' in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_date_split_token_masked_with_broken_config():
    # 7. 值內含 YYYY-MM-DD 子字串的 token：情境遮蔽須在日期暫存前整段遮蔽
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('SOME_TOKEN=AAAAAAAAAA2026-12-01BBBBBBBBBBBBBBBBBB')
        assert 'AAAAAAAAAA' not in out
        assert 'BBBBBBBBBBBBBBBBBB' not in out
        assert '***' in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_bearer_with_plus_slash_fully_masked():
    # 8. Bearer 值含 +/ 字元：須完整遮蔽，不得只遮到 + 為止而留下後綴
    out = scraper.sanitize('Authorization: Bearer abcDEF123+/xyzSECRET_SUFFIX_999')
    assert 'abcDEF123' not in out
    assert 'xyzSECRET_SUFFIX_999' not in out


def test_sanitize_spaced_password_masked_with_broken_config():
    # 9. 未加引號含空格的密碼（4 組）：config 損毀時亦不得漏出任一組
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('GMAIL_PASSWORD=abcd efgh ijkl mnop')
        for group in ('abcd', 'efgh', 'ijkl', 'mnop'):
            assert group not in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_strips_bidi_and_format_chars_keeps_lf():
    # 10. bidi/格式字元（U+200E/U+202E/U+2066/U+FEFF）須剝除，LF 保留
    out = scraper.sanitize('a\u200eb\u202ec\u2066d\ufeffe\nf')
    for ch in ('\u200e', '\u202e', '\u2066', '\ufeff'):
        assert ch not in out
    assert '\n' in out
    one_line_out = scraper._one_line('a\u200eb\u202ec\u2066d\ufeff')
    for ch in ('\u200e', '\u202e', '\u2066', '\ufeff'):
        assert ch not in one_line_out


def test_sanitize_long_input_timing():
    # 11. ReDoS：40000 字元長字串須快速完成（舊實作約 11 秒）
    import time
    import sanitize_util
    start = time.monotonic()
    out = sanitize_util.sanitize('x' * 40000)
    elapsed = time.monotonic() - start
    assert elapsed < 3, f'sanitize too slow: {elapsed:.2f}s'
    assert out == 'x' * 40000


def test_sanitize_broken_config_import_cached_once():
    # 12. 損毀 config.py 只執行一次：import 失敗結果以檔案 stat 為鍵快取；
    # 檔案變更（size 改變）後須重試，計數再 +1。
    tmp = tempfile.mkdtemp()
    counter_path = os.path.join(tmp, 'counter.txt')
    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write("with open(%r, 'a', encoding='utf-8') as _f:\n"
                "    _f.write('x\\n')\n"
                "raise RuntimeError('broken config boom')\n" % (counter_path,))
    script = r"""
import sanitize_util
counter_path = __COUNTER_REPR__
for _ in range(3):
    sanitize_util.sanitize('hello')
print('after3', len(open(counter_path, encoding='utf-8').read().splitlines()))
with open('config.py', 'a', encoding='utf-8') as _f:
    _f.write('\n# changed marker\n')
sanitize_util.sanitize('hello again')
print('after_change', len(open(counter_path, encoding='utf-8').read().splitlines()))
"""
    script_path = os.path.join(tmp, 'run_sanitize.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script.replace('__COUNTER_REPR__', repr(counter_path)))
    r = subprocess.run([sys.executable, script_path],
                       cwd=tmp, env={**os.environ, 'PYTHONPATH': child_root()},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'after3 1' in r.stdout
    assert 'after_change 2' in r.stdout
    with open(counter_path, encoding='utf-8') as f:
        assert len(f.read().splitlines()) == 2


def test_sanitize_identifiers_masked():
    # 13. 識別欄位（LINE_USER_ID / TELEGRAM_CHAT_ID）的值亦不得出現在脫敏輸出中
    saved = _save_config_values(('LINE_USER_ID', 'TELEGRAM_CHAT_ID'))
    try:
        fake_config.LINE_USER_ID = 'U1234567890abcdefghijklmnopqrstuv'
        fake_config.TELEGRAM_CHAT_ID = '-1009876543210'
        out = scraper.sanitize('user U1234567890abcdefghijklmnopqrstuv chat -1009876543210 end')
        assert 'U1234567890abcdefghijklmnopqrstuv' not in out
        assert '-1009876543210' not in out
    finally:
        _restore_config_values(saved)


def test_email_placeholder_to_address_never_reaches_smtp():
    cfg = fake_config
    saved = {k: getattr(cfg, k, '') for k in (
        'GMAIL_USER', 'GMAIL_PASSWORD', 'TO_EMAIL',
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID',
        'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')}
    saved_smtplib = notification_util.smtplib
    try:
        cfg.GMAIL_USER = 'someone@gmail.com'
        cfg.GMAIL_PASSWORD = 'abcd efgh ijkl mnop'  # 非 YOUR_ 開頭，Email 設定完整
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''

        calls = []

        class Bomb:
            def __init__(self, *args, **kwargs):
                calls.append((args, kwargs))
                raise AssertionError('SMTP 不應被呼叫')

        notification_util.smtplib = types.SimpleNamespace(SMTP=Bomb)

        # sub-case 1：TO_EMAIL 為範本預設佔位符（RECEIVER_ 開頭）→ Email 略過，不得觸碰 SMTP
        cfg.TO_EMAIL = 'RECEIVER_EMAIL@gmail.com'
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x') is False
        assert calls == []

        # sub-case 2：TO_EMAIL 為空字串 → Email 略過，不得觸碰 SMTP
        cfg.TO_EMAIL = ''
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x') is False
        assert calls == []

        # sub-case 3：TO_EMAIL 正常 → SMTP 恰好被建構一次（證明前兩個 sub-case 真的是被 guard 擋下）
        cfg.TO_EMAIL = 'real@example.com'
        good_calls = []

        class GoodSMTP:
            def __init__(self, *args, **kwargs):
                good_calls.append((args, kwargs))

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_val, exc_tb):
                return None

            def starttls(self, *args, **kwargs):
                return None

            def login(self, *args, **kwargs):
                return None

            def send_message(self, *args, **kwargs):
                return {}

            def quit(self):
                return None

            def close(self):
                return None

        notification_util.smtplib = types.SimpleNamespace(SMTP=GoodSMTP)
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x') is True
        assert len(good_calls) == 1
    finally:
        notification_util.smtplib = saved_smtplib
        for k, v in saved.items():
            setattr(cfg, k, v)


def test_end_to_end_unparseable_prices_fire_total_failure_alert():
    """真實 query_one_resource 路徑：ezTravel 回 code:0 但價格全滅 → 全掛告警必須發出。"""
    sends = []
    real_post = scraper.requests.post
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)

    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 'abc'}, {'price': None}]}]}}

    def unparseable_body(*a, **k):
        class R:
            status_code = 200
            text = json.dumps(body, ensure_ascii=False)
            def json(self):
                return body
        return R()

    scraper.requests.post = unparseable_body
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_tmp
    try:
        scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1
        assert '全部查詢失敗' in sends[0]
    finally:
        scraper.requests.post = real_post
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def test_end_to_end_malformed_low_currency_token_does_not_trigger_target_notification():
    """真實 query 路徑：無效低價標記不得壓過合法價格或觸發門檻通知。"""
    sends = []
    real_post = scraper.requests.post
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_target = fake_config.TARGET_PRICE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    body = {
        'head': {'code': 0},
        'data': {'routings': [{'prices': [
            {'price': '1NT234'},
            {'price': '4500'},
        ]}]},
    }
    tmpdir = tempfile.mkdtemp()
    scraper.requests.post = lambda *a, **k: fake_resp(body)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
    fake_config.TARGET_PRICE = 4000
    fake_config.REQUEST_DELAY_SECONDS = 0
    try:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            found, exit_code = scraper.run_scraper(FUTURE, FUTURE)

        assert exit_code == 0
        assert found == []
        assert '最低可比較價: NT$ 4,500' in output.getvalue()
        assert sends == []
    finally:
        scraper.requests.post = real_post
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        fake_config.TARGET_PRICE = real_target
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_query_one_resource_malformed_currency_markers_are_parse_failures():
    """無效的 NT/TWD 字串標記只有價格解析原因，不是幣別排除或成功無票。"""
    body = {
        'head': {'code': 0},
        'data': {'routings': [{'prices': [
            {'price': token}
            for token in (
                '4NT518', '1NT$234', '12$34', 'NT$12NT34',
                '12TWD34', 'NT$4NT518', '4,NT518',
                'NT$NT$4500', '$$4500', '4500TWD',
                'TWD$4500', '$NT$4500',
            )
        ]}]},
    }
    real = with_mocked_post(body)
    try:
        result = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)

    ok, price, error = result
    assert ok is False
    assert price is None
    assert error is not None and '價格全部解析失敗' in error
    assert result.causes == frozenset({scraper._CAUSE_PARSE})


def test_partial_failure_counts_day_as_partial_with_warning():
    """部分來源失敗（B2 改分類＋B3 P3 字面）：當日計 partial（非 success）、摘要呈現四類天數、
    印出覆蓋不足警告與限定句、且單輪 streak=1 未達門檻不發告警（無票價）。"""
    import io
    import contextlib
    sends = []
    calls = []
    real_post = scraper.requests.post
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    state_tmp = os.path.join(ROOT, '.test_scraper_state.json')
    if os.path.exists(state_tmp):
        os.remove(state_tmp)

    def alternating(*a, **k):
        calls.append(1)
        n = len(calls)

        class R:
            status_code = 200
            text = ''
            def json(self):
                # Ct：價格全滅 → 查詢失敗；EzTravel：data:null → 無票（ok 但無價）
                if n % 2 == 1:
                    return {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 'abc'}]}]}}
                return {'head': {'code': 0}, 'data': None}
        return R()

    scraper.requests.post = alternating
    scraper.send_notification_text = lambda text, subject=None: sends.append(text)
    scraper.STATE_FILE = state_tmp
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            _found, _code = scraper._run_scraper_core(FUTURE, FUTURE)
        out = buf.getvalue()
        assert _code == 0
        assert '部分來源失敗（失敗來源無可比較票價，覆蓋不足）' in out
        assert f"已抓取 {FUTURE} 票價，當日僅就已成功且可比較的來源資料無可比較票價（部分來源失敗，覆蓋不足，無法判斷所有航班）" in out
        assert '當日無票價資訊' not in out
        assert '當日依成功來源判無票' not in out
        assert '已成功來源中無低於目標價的可比較票價；部分日期覆蓋不足，無法判斷所有航班。' in out
        assert 'No flights under target price.' not in out
        assert '部分失敗 1 天' in out and '成功 0 天' in out  # B2：結構化涵蓋分類計 partial
        assert sends == []                     # 無票 → 不進通知流程
    finally:
        scraper.requests.post = real_post
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        if os.path.exists(state_tmp):
            os.remove(state_tmp)


def test_head_code_nonzero_underflow_does_not_count_as_success():
    # An unquoted number can underflow before head.code validation.
    response = scraper.requests.Response()
    response.status_code = 200
    response._content = b'{"head":{"code":1e-500},"data":{"routings":[]}}'
    with patch.object(scraper.requests, 'post', return_value=response):
        ok, price, error = scraper.query_one_resource(FakeDate(), 'Ct')
    assert not ok and price is None and 'head.code=' in error

    for code in ('1e-500', '-1e-500', 'Infinity', False, '0e-500'):
        body = {'head': {'code': code}, 'data': {'routings': []}}
        with patch.object(scraper.requests, 'post', return_value=fake_resp(body)):
            ok, price, error = scraper.query_one_resource(FakeDate(), 'Ct')
        assert price is None
        if code == '0e-500':
            assert ok and error is None
        else:
            assert not ok and 'head.code=' in error, code


def test_head_code_string_zero_float_and_nan():
    real = with_mocked_post({'head': {'code': '0.0'}, 'data': {'routings': [{'prices': [{'price': 4200}]}]}})
    ok, p, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok and p == 4200.0
    real = with_mocked_post({'head': {'code': float('nan')}, 'data': {}})
    ok, p, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert not ok and p is None and err is not None and 'head.code=nan' in err


def test_sanitize_strips_cr_and_control_keeps_lf_and_date():
    out = scraper.sanitize('行一\r\n行二\t後\x0b\x7f\x85\u2028\n2026-12-01')
    for ch in ('\r', '\t', '\x0b', '\x7f', '\x85', '\u2028'):
        assert ch not in out, repr(ch)
    assert '\n' in out and '2026-12-01' in out
    assert '行一' in out and '行二' in out and '後' in out


def test_state_file_written_0600():
    real_state = scraper.STATE_FILE
    tmp_state = os.path.join(ROOT, '.test_perm_state.json')
    scraper.STATE_FILE = tmp_state
    try:
        scraper.save_state({'notified': {scraper.dedup_key(FUTURE2): 4000}})
        assert stat.S_IMODE(os.stat(tmp_state).st_mode) == 0o600
    finally:
        if os.path.exists(tmp_state):
            os.remove(tmp_state)
        scraper.STATE_FILE = real_state


def test_nul_placeholder_does_not_leak():
    # 輸入含字面 NUL：sanitize 不得崩潰，且不得產生偽造日期
    out = scraper.sanitize('pre\x000\x00post 2026-12-01')
    assert '\x00' not in out
    assert '2026-12-01' in out


def test_config_nan_target_price_exits():
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write("TARGET_PRICE = float('nan')\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n")
    r = subprocess.run([sys.executable, '-c', 'import scraper; raise SystemExit(scraper.main())'],
                       cwd=tmp, env={**os.environ, 'PYTHONPATH': child_root()},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 1
    assert 'TARGET_PRICE' in (r.stdout + r.stderr)


def test_city_codes_are_upper_str():
    # 子行程以小寫城市碼匯入：須 strip 後 upper（舊版僅斷言常數本身已大寫，無判別力；
    # Phase-4 的 RESOURCE_TYPES 子行程測試雖含 ' tpe '→'TPE'，此處改以雙向小寫專測取代）
    r = _subprocess_load_scraper(
        "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
        "FROM_CITY = ' spk '\nTO_CITY = ' tpe '\n",
        _LOAD_SETTINGS + "print(settings.FROM_CITY, settings.TO_CITY)\n")
    assert r.returncode == 0, r.stderr
    assert 'SPK TPE' in r.stdout
    assert 'FROM_CITY 格式' not in r.stdout and 'TO_CITY 格式' not in r.stdout


def test_line_message_truncated_over_4500():
    real_post = scraper.requests.post
    captured = []

    class R:
        status_code = 200
        def json(self):
            return {}

    def fake_post(url, json=None, headers=None, timeout=None, **kwargs):
        captured.append((url, json, headers))
        return R()

    scraper.requests.post = fake_post
    real_token, real_id = fake_config.LINE_CHANNEL_ACCESS_TOKEN, fake_config.LINE_USER_ID
    fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'fake_line_token_value_0123456789'
    fake_config.LINE_USER_ID = 'U' + '0' * 32
    try:
        scraper.send_notification_text('x' * 6000)
        assert captured, '應該要發出 LINE 請求'
        text = captured[0][1]['messages'][0]['text']
        assert len(text) <= 4516 and '…(訊息過長已截斷)' in text
    finally:
        scraper.requests.post = real_post
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = real_token
        fake_config.LINE_USER_ID = real_id


def test_target_price_bad_value_not_leaked():
    tmp = tempfile.mkdtemp()
    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write("TARGET_PRICE = 'mysecret_target_value_xyz'\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n")
    r = subprocess.run([sys.executable, '-c', 'import scraper; raise SystemExit(scraper.main())'],
                       cwd=tmp, env={**os.environ, 'PYTHONPATH': child_root()},
                       capture_output=True, text=True, timeout=30)
    out = r.stdout + r.stderr
    assert r.returncode == 1
    assert 'TARGET_PRICE' in out and 'mysecret_target_value_xyz' not in out


def test_line_non_200_no_token_leak():
    real_token = fake_config.LINE_CHANNEL_ACCESS_TOKEN
    real_id = fake_config.LINE_USER_ID
    real_post = scraper.requests.post
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = 'SUPERSECRET_LINE_TOKEN_0123456789'
        fake_config.LINE_USER_ID = 'U' + '0' * 32

        class R:
            status_code = 401
            text = '{"message":"authorization failed for SUPERSECRET_LINE_TOKEN_0123456789"}'
            def json(self):
                return {}

        scraper.requests.post = lambda *a, **k: R()
        import io, contextlib
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scraper.send_notification_text('x')
        out = buf.getvalue()
        assert 'SUPERSECRET_LINE_TOKEN_0123456789' not in out
    finally:
        scraper.requests.post = real_post
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = real_token
        fake_config.LINE_USER_ID = real_id


def test_sanitize_truncated_straddle_unit():
    # R1: secret starting before limit and ending after it must not leak its prefix
    import sanitize_util
    secret = 'STRADDLESECRET' + 'X' * 40
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = secret
        text = 'x' * 490 + secret + 'y' * 100
        out = sanitize_util.sanitize_truncated(text, 500)
        assert len(out) <= 500
        assert secret not in out
        assert secret[:10] not in out
        assert secret[:20] not in out
    finally:
        _restore_config_values(saved)


def test_line_failure_straddle_500_no_leak():
    # R1 integration: token straddling char 500 in LINE exception message
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    secret = 'LINE_STRADDLE_SECRET_' + 'Z' * 30
    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = secret
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''

        def boom(*a, **k):
            raise RuntimeError('x' * 490 + secret + ' trailing')

        scraper.requests.post = boom
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scraper.send_notification_text('x')
        out = buf.getvalue()
        assert 'Failed to send LINE' in out
        assert secret not in out
        assert secret[:10] not in out
        assert secret[:20] not in out
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_send_notification_raising_str_exception_still_attempts_other_channels():
    # R2: exception whose __str__ raises must not abort Email/Telegram channels
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib

    class BadStrError(Exception):
        def __str__(self):
            raise RuntimeError('str boom')

    telegram_calls = []

    class TGResp:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        if 'api.line.me' in url:
            raise BadStrError()
        if 'api.telegram.org' in url:
            telegram_calls.append((url, k))
            return TGResp()
        raise AssertionError(url)

    smtp_instances = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            smtp_instances.append(self)
            self.sent = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def starttls(self, *a, **k):
            return None

        def login(self, *a, **k):
            return None

        def send_message(self, *a, **k):
            self.sent += 1
            return {}

        def quit(self):
            return None

        def close(self):
            return None

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_RAISING_STR_TEST_0123456789'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = 'sender@gmail.com'
        cfg.GMAIL_PASSWORD = 'fake_app_password_value_123456'
        cfg.TO_EMAIL = 'receiver12345@example.com'
        cfg.TELEGRAM_BOT_TOKEN = '123456789:FAKETELEGRAMTOKENFORTESTSABCDEF'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = fake_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')
        out = buf.getvalue()
        assert result is True
        assert len(telegram_calls) == 1
        assert len(smtp_instances) == 1
        assert smtp_instances[0].sent == 1
        assert 'Failed to send LINE' in out
        assert 'Telegram notification sent successfully' in out
        assert 'Email notification sent successfully' in out
    finally:
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib
        _restore_config_values(saved)


def test_sanitize_to_email_masked():
    # L1
    value = 'hidden_receiver_98765@example.com'
    saved = _save_config_values(('TO_EMAIL',))
    try:
        fake_config.TO_EMAIL = value
        out = scraper.sanitize(f'leaked {value} end')
        assert value not in out
        assert '***' in out
    finally:
        _restore_config_values(saved)


def test_sanitize_lowercase_percent3a_masked():
    # L3: lowercase %3a variant
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:ABCdefSECRET123xyz'
        out = scraper.sanitize('leaked 123456789%3aABCdefSECRET123xyz end')
        assert '123456789%3aABCdefSECRET123xyz' not in out
        assert '123456789:ABCdefSECRET123xyz' not in out
    finally:
        _restore_config_values(saved)


def test_sanitize_double_encoded_secret_masked():
    # L3: double-encoded variant
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:ABCdefSECRET123xyz'
        out = scraper.sanitize('leaked 123456789%253AABCdefSECRET123xyz end')
        assert '123456789%253AABCdefSECRET123xyz' not in out
    finally:
        _restore_config_values(saved)


def test_sanitize_dash_key_contextual_masked_broken_config():
    # L2: dash in key, config None
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('X-Secret-Key: abcdefghij')
        assert 'abcdefghij' not in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_bracket_token_contextual_masked_broken_config():
    # L2: [token]=...
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('[token]=abcdefghij123456')
        assert 'abcdefghij123456' not in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_five_word_password_fully_masked_broken_config():
    # L2: 5-word unquoted password
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('GMAIL_PASSWORD=correct horse battery staple extra')
        for word in ('correct', 'horse', 'battery', 'staple', 'extra'):
            assert word not in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_bearer_comma_secret_masked():
    # L2: Bearer secret containing comma
    out = scraper.sanitize('Authorization: Bearer abcDEF123,xyzSECRET_SUFFIX_999')
    assert 'abcDEF123' not in out
    assert 'xyzSECRET_SUFFIX_999' not in out
    assert 'Bearer ***' in out


def test_sanitize_bidi_inserted_secret_reassembled_masked():
    # L5
    secret = 'BIDISECRETVALUE99887766'
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = secret
        out = scraper.sanitize('leaked BIDISECRET\u202eVALUE99887766 end')
        assert secret not in out
        assert 'BIDISECRET' not in out
        assert 'VALUE99887766' not in out
    finally:
        _restore_config_values(saved)


def test_sanitize_telegram_url_uppercase_broken_config():
    # L4
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('https://API.TELEGRAM.ORG/BOT82491357:AAABBBCCCDDD/sendMessage blah')
        assert '82491357' not in out
        assert 'AAABBBCCCDDD' not in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_quoted_value_with_newline_masked_broken_config():
    # L6
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('MY_TOKEN="firstline\nsecondlineSECRETvalue"')
        assert 'firstline' not in out
        assert 'secondlineSECRETvalue' not in out
    finally:
        _restore_config_module(saved_module, absent)


def test_query_one_resource_http500_with_code0_is_failure():
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 4500}]}]}}
    real = with_mocked_post(body, status=500)
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert not ok and price is None and err is not None and '500' in err


def test_query_one_resource_missing_data_failure_but_explicit_null_success():
    real = with_mocked_post({'head': {'code': 0}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert not ok and price is None and err is not None and 'data' in err

    real = with_mocked_post({'head': {'code': 0}, 'data': None})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok and price is None and err is None


def test_query_one_resource_missing_or_bad_routings_is_failure():
    bodies = [
        {'head': {'code': 0}, 'data': {}},
        {'head': {'code': 0}, 'data': {'routings': 'oops'}},
        {'head': {'code': 0}, 'data': {'routings': {'x': 1}}},
    ]
    for body in bodies:
        real = with_mocked_post(body)
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
        restore_post(real)
        assert not ok and price is None and err is not None and 'routings' in err, body


def test_query_one_resource_routings_null_is_empty_success():
    # 線上驗證（2026-12-15）：code=0 且 data 存在、routings 為 null 係該來源無航班的合法空回應
    body = {'head': {'code': 0}, 'data': {'searchKey': 'x', 'routings': None, 'filterOptions': {'a': 1}}}
    real = with_mocked_post(body)
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok and price is None and err is None


def test_query_one_resource_renamed_prices_key_is_failure():
    real = with_mocked_post({'head': {'code': 0}, 'data': {'routings': [{'fares': [{'price': 4500}]}]}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert not ok and price is None and err is not None and 'prices' in err


def test_query_one_resource_head_non_dict_is_failure():
    real = with_mocked_post({'head': 'oops', 'data': None})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert not ok and price is None and err is not None and 'head' in err and '型別' in err


def test_query_one_resource_post_value_error_returns_failure_tuple():
    def boom(*a, **k):
        raise ValueError('invalid header value')

    real_post = scraper.requests.post
    scraper.requests.post = boom
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        scraper.requests.post = real_post
    assert not ok and price is None and err is not None and 'ValueError' in err


def test_query_one_resource_json_generic_exception_returns_failure_tuple():
    class DeepBoom(Exception):
        pass

    class R:
        status_code = 200
        text = 'deep'
        def json(self):
            raise DeepBoom('too deep')

    real_post = scraper.requests.post
    scraper.requests.post = lambda *a, **k: R()
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        scraper.requests.post = real_post
    assert not ok and price is None and err is not None and 'DeepBoom' in err

    class R2:
        status_code = 200
        text = 'deep'
        def json(self):
            raise RecursionError('deep nesting')

    scraper.requests.post = lambda *a, **k: R2()
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        scraper.requests.post = real_post
    assert not ok and price is None and err is not None and 'RecursionError' in err


def test_parse_price_strict_types_and_formats():
    assert scraper.parse_price({'price': 4500}) is None
    assert scraper.parse_price([4500]) is None
    assert scraper.parse_price(True) is None
    assert scraper.parse_price(False) is None
    assert scraper.parse_price(None) is None
    assert scraper.parse_price('4.518,00') is None
    assert scraper.parse_price('4,500') == 4500.0
    assert scraper.parse_price('1.2.3') is None
    assert scraper.parse_price('NT$4,500') == 4500.0
    assert scraper.parse_price('4500') == 4500.0
    assert scraper.parse_price('4518.00') == 4518.0
    assert scraper.parse_price(4500.5) == 4500.5


def test_query_one_resource_fresh_transaction_ids_per_call():
    import re

    captured = []

    class R:
        status_code = 200
        text = '{}'
        def json(self):
            return {'head': {'code': 0}, 'data': None}

    def fake_post(*a, **k):
        captured.append(k)
        return R()

    real_post = scraper.requests.post
    scraper.requests.post = fake_post
    try:
        ok1, _, _ = scraper.query_one_resource(FakeDate(), 'Ct')
        ok2, _, _ = scraper.query_one_resource(FakeDate(), 'EzTravel')
    finally:
        scraper.requests.post = real_post
    assert ok1 and ok2
    assert len(captured) == 2
    tids = [k['headers']['transactionid'] for k in captured]
    cids = [k['headers']['clientid'] for k in captured]
    assert tids[0] != tids[1]
    assert re.fullmatch(r'[a-z0-9]{16}', tids[0])
    assert re.fullmatch(r'[a-z0-9]{16}', tids[1])
    assert re.fullmatch(r'0317\d{16}', cids[0])
    for k in captured:
        assert k['json']['head']['transactionID'] == k['headers']['transactionid']
        assert k.get('allow_redirects') is False


def test_telegram_invalid_token_formats_skip_post():
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    calls = []

    class R:
        status_code = 200
        text = '{"ok": true}'
        def json(self):
            return {'ok': True}

    def fake_post(*a, **k):
        calls.append((a, k))
        return R()

    invalid_tokens = (
        'abc',
        '123456789:AA../sendMessage',
        '123456789:AAFakeToken123?a=1',
        '123456789:AAshort',
        '123:AAAAAAAAAA',
        '١٢٣٤٥٦٧٨٩:AAFakeTokenForTests_0123456789',  # I1: Arabic-Indic digits must not match [0-9]
    )
    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = fake_post
        for token in invalid_tokens:
            cfg.TELEGRAM_BOT_TOKEN = token
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text('x')
            assert result is False, token
            assert 'TELEGRAM_BOT_TOKEN' in buf.getvalue() and '格式' in buf.getvalue(), token
        assert calls == []
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x') is True
        assert len(calls) == 1
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_line_token_with_internal_whitespace_skipped():
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    calls = []

    class R:
        status_code = 200
        text = '{}'
        def json(self):
            return {}

    def fake_post(*a, **k):
        calls.append((a, k))
        return R()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE LINE TOKEN WITH SPACE VALUE'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        scraper.requests.post = fake_post
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')
        assert result is False
        assert calls == []
        assert 'LINE_CHANNEL_ACCESS_TOKEN' in buf.getvalue() and '空白' in buf.getvalue()
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_notification_posts_disable_redirects():
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    captured = []

    class R:
        status_code = 200
        text = '{"ok": true}'
        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        captured.append((url, k))
        return R()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = fake_post
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x') is True
        assert len(captured) == 2
        assert all(k.get('allow_redirects') is False for _, k in captured)
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


_LOAD_SETTINGS = """import scraper
try:
    settings = scraper.load_cli_settings()
except scraper.ConfigError as exc:
    raise SystemExit(str(exc))
"""


def _subprocess_load_scraper(config_text, script, env_overrides=None):
    with tempfile.TemporaryDirectory() as tmp:
        with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
            f.write(config_text)
        env = {**os.environ, 'PYTHONPATH': child_root()}
        for _key, _value in (env_overrides or {}).items():
            if _value is None:
                env.pop(_key, None)
            else:
                env[_key] = _value
        return subprocess.run([sys.executable, '-c', script],
                              cwd=tmp, env=env,
                              capture_output=True, text=True, timeout=30)


def test_config_resource_types_filtered_and_deduped():
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    # N3 白名單：格式合法但白名單外（HK）→ exit 1 並印出不合法項目名稱；
    # 格式非法項（''／Bad1／Ez Travel）仍先被格式過濾，不在此路上
    r = _subprocess_load_scraper(
        base + "RESOURCE_TYPES = [' Ct ', 'Ct', '', 'Bad1', 'EzTravel', 'Ez Travel', 'HK', 'EzTravel']\n",
        _LOAD_SETTINGS + "print(list(settings.RESOURCE_TYPES))\n")
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert 'HK' in (r.stdout + r.stderr)
    r = _subprocess_load_scraper(
        base + "RESOURCE_TYPES = ['', 'Bad-Type', '123']\n",
        _LOAD_SETTINGS + "print(list(settings.RESOURCE_TYPES))\n")
    assert r.returncode == 0, r.stderr
    assert "['Ct', 'EzTravel']" in r.stdout
    # R-B：非 str 項目（123／None／True）不得經 str() 變成 '123'／'None'／'True' 繞過檢查；
    # N3：格式合法的 'OK' 不在白名單 → exit 1 並印出名稱
    r = _subprocess_load_scraper(
        base + "RESOURCE_TYPES = [123, ' Ct ', None, 'Ct', 'OK', True]\n",
        _LOAD_SETTINGS + "print(list(settings.RESOURCE_TYPES))\n")
    assert r.returncode == 1, (r.returncode, r.stdout, r.stderr)
    assert 'OK' in (r.stdout + r.stderr)
    # O1：FROM_CITY／TO_CITY 先 strip 再 upper，' SPK ' 不應觸發格式警告
    r = _subprocess_load_scraper(
        base + "FROM_CITY = ' SPK '\nTO_CITY = ' tpe '\n",
        _LOAD_SETTINGS + "print(settings.FROM_CITY, settings.TO_CITY)\n")
    assert r.returncode == 0, r.stderr
    assert 'SPK TPE' in r.stdout
    assert 'FROM_CITY 格式' not in r.stdout and 'TO_CITY 格式' not in r.stdout


def test_city_config_rejects_non_string_values_before_queries():
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    script = (
        "import atexit\n"
        "query_calls = []\n"
        "atexit.register(lambda: print('QUERY_COUNT', len(query_calls)))\n"
        + _LOAD_SETTINGS +
        "print('LOADED')\n"
        "import os\n"
        "from datetime import datetime\n"
        "scraper.STATE_FILE = os.path.join(os.getcwd(), '.test_state.json')\n"
        "scraper.query_one_resource = lambda date, rt: (query_calls.append(rt) or (True, 9999.0, None))\n"
        "_today = datetime.now().strftime('%Y-%m-%d')\n"
        "scraper.run_scraper(_today, _today)\n")
    long_sentinel = 'CITY_CONFIG_SENTINEL_' + 'x' * 10000
    long_non_string_value = f"['{long_sentinel}']"
    invalid_values = (
        'False', '0', 'True', '17', "['SPK']", "{'city': 'SPK'}",
        long_non_string_value,
    )

    for field in ('FROM_CITY', 'TO_CITY'):
        other_field = 'TO_CITY' if field == 'FROM_CITY' else 'FROM_CITY'
        for invalid_value in invalid_values:
            config_text = base + f"{field} = {invalid_value}\n{other_field} = 'OSA'\n"
            result = _subprocess_load_scraper(config_text, script)
            output = result.stdout + result.stderr

            assert result.returncode == 1, (field, len(output))
            assert 'LOADED' not in output, (field, len(output))
            assert 'QUERY_COUNT 0' in output, (field, len(output))
            assert field in output and '必須是字串' in output, (field, len(output))
            assert 'Traceback' not in output, (field, len(output))
            assert len(output) < 2000, (field, len(output))
            if invalid_value == long_non_string_value:
                assert invalid_value not in output, (field, len(output))
                assert long_sentinel not in output, (field, len(output))
                assert 'CITY_CONFIG_SENTINEL_' not in output, (field, len(output))


def test_city_config_defaults_for_missing_none_and_blank_strings():
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    script = _LOAD_SETTINGS + "print('CITIES', settings.FROM_CITY, settings.TO_CITY)\n"
    cases = (
        ("TO_CITY = 'OSA'\n", 'SPK', 'OSA'),
        ("FROM_CITY = 'OSA'\n", 'OSA', 'TPE'),
    )
    for config, expected_from, expected_to in cases:
        result = _subprocess_load_scraper(base + config, script)
        assert result.returncode == 0, (config, result.stdout, result.stderr)
        assert f'CITIES {expected_from} {expected_to}' in result.stdout

    for field, other_field, expected in (
            ('FROM_CITY', 'TO_CITY', ('SPK', 'OSA')),
            ('TO_CITY', 'FROM_CITY', ('OSA', 'TPE'))):
        for empty_value in ('None', "''", repr(' \t\n')):
            config = base + f"{field} = {empty_value}\n{other_field} = 'OSA'\n"
            result = _subprocess_load_scraper(config, script)
            assert result.returncode == 0, (field, empty_value, result.stdout, result.stderr)
            assert f'CITIES {expected[0]} {expected[1]}' in result.stdout, (
                field, empty_value, result.stdout)


def test_city_config_keeps_string_normalization_and_ascii_length_rule():
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    script = _LOAD_SETTINGS + "print('CITIES', settings.FROM_CITY, settings.TO_CITY)\n"
    for field in ('FROM_CITY', 'TO_CITY'):
        other_field = 'TO_CITY' if field == 'FROM_CITY' else 'FROM_CITY'
        for invalid_city in ('AB', 'ABCDE'):
            config = base + f"{field} = '{invalid_city}'\n{other_field} = 'OSA'\n"
            result = _subprocess_load_scraper(config, script)
            output = result.stdout + result.stderr
            assert result.returncode == 1, (field, invalid_city, output)
            assert f'{field} 格式' in output and '已拒絕執行' in output, output
            assert 'CITIES' not in output

        config = base + f"{field} = ' abcd '\n{other_field} = 'OSA'\n"
        result = _subprocess_load_scraper(config, script)
        assert result.returncode == 0, (field, result.stdout, result.stderr)
        expected = 'CITIES ABCD OSA' if field == 'FROM_CITY' else 'CITIES OSA ABCD'
        assert expected in result.stdout


def test_config_request_delay_clamped_to_60():
    r = _subprocess_load_scraper(
        "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\nREQUEST_DELAY_SECONDS = 9999\n",
        _LOAD_SETTINGS + "print(settings.REQUEST_DELAY)\n")
    assert r.returncode == 0, r.stderr
    assert '60.0' in r.stdout


def test_config_request_delay_floor_03_and_override():
    # N3：未設 override 時 delay 0／負值／0.1 一律夾至下限 0.3；高於下限不變
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    for raw, expected in (
            ('0', 0.3), ('-5', 0.3), ('0.1', 0.3), ('0.29', 0.3), ('0.5', 0.5),
            # edge cases：bool 是 int 子類；-0.0 夾至地板；極大 int 使 float() OverflowError → fallback 0.7
            ('False', 0.3), ('True', 1.0), ('-0.0', 0.3), ('10**400', 0.7)):
        r = _subprocess_load_scraper(
            base + f"REQUEST_DELAY_SECONDS = {raw}\n",
            _LOAD_SETTINGS + "print('REQUEST_DELAY', settings.REQUEST_DELAY)\n",
            env_overrides={'EZTRAVEL_ALLOW_SHORT_DELAY': None})
        assert r.returncode == 0, (raw, r.stdout, r.stderr)
        _m = re.search(r'(?m)^REQUEST_DELAY\s+(\S+)\s*$', r.stdout)
        assert _m is not None and float(_m.group(1)) == expected, (raw, r.stdout)
    # override 僅精確 '1'：維持原 0 下限夾限（0→0、負值→0、0.1→0.1）
    for raw, expected in (
            ('0', 0.0), ('-5', 0.0), ('0.1', 0.1),
            ('False', 0.0), ('True', 1.0), ('-0.0', 0.0), ('10**400', 0.7)):
        r = _subprocess_load_scraper(
            base + f"REQUEST_DELAY_SECONDS = {raw}\n",
            _LOAD_SETTINGS + "print('REQUEST_DELAY', settings.REQUEST_DELAY)\n",
            env_overrides={'EZTRAVEL_ALLOW_SHORT_DELAY': '1'})
        assert r.returncode == 0, (raw, r.stdout, r.stderr)
        _m = re.search(r'(?m)^REQUEST_DELAY\s+(\S+)\s*$', r.stdout)
        assert _m is not None and float(_m.group(1)) == expected, (raw, r.stdout)
    # 非精確 '1'（'true'／含空白 ' 1'）不啟用 override，仍套 0.3 地板
    for _override_value in ('true', ' 1'):
        r = _subprocess_load_scraper(
            base + "REQUEST_DELAY_SECONDS = 0\n",
            _LOAD_SETTINGS + "print('REQUEST_DELAY', settings.REQUEST_DELAY)\n",
            env_overrides={'EZTRAVEL_ALLOW_SHORT_DELAY': _override_value})
        assert r.returncode == 0, (_override_value, r.stdout, r.stderr)
        _m = re.search(r'(?m)^REQUEST_DELAY\s+(\S+)\s*$', r.stdout)
        assert _m is not None and float(_m.group(1)) == 0.3, (_override_value, r.stdout)


def test_config_resource_types_allowlist_rejects_and_empty_fallback():
    # N3 白名單：僅 {'Ct', 'EzTravel'} 精確比對；格式合法但白名單外 → exit 1、印名稱、零查詢（載入設定即中止）
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    for config_value, invalid_names in (
            ("['HK', 'BadResource', 'Ct']", ('HK', 'BadResource')),
            ("['ct']", ('ct',)),
            ("['EzTravel', 'OK']", ('OK',))):
        r = _subprocess_load_scraper(
            base + f"RESOURCE_TYPES = {config_value}\n",
            _LOAD_SETTINGS + "print('LOADED_OK')\n")
        out = r.stdout + r.stderr
        assert r.returncode == 1, (config_value, r.returncode, out)
        assert 'LOADED_OK' not in out, config_value
        assert 'Traceback' not in out, config_value
        for _name in invalid_names:
            assert _name in out, (config_value, _name, out)
    # 重複的不合法名稱：仍 exit 1、印出名稱、不 crash
    r = _subprocess_load_scraper(
        base + "RESOURCE_TYPES = ['HK', 'HK', 'Ct']\n",
        _LOAD_SETTINGS + "print('LOADED_OK')\n")
    out = r.stdout + r.stderr
    assert r.returncode == 1, (r.returncode, out)
    assert 'LOADED_OK' not in out, out
    assert 'Traceback' not in out, out
    assert 'HK' in out, out
    # 超長（format-valid 但不在白名單）名稱：拒絕、無 Traceback、輸出截斷不洩漏完整 token
    _long_name = 'A' * 500
    r = _subprocess_load_scraper(
        base + f"RESOURCE_TYPES = ['{_long_name}']\n",
        _LOAD_SETTINGS + "print('LOADED_OK')\n")
    out = r.stdout + r.stderr
    assert r.returncode == 1, (r.returncode, len(out))
    assert 'LOADED_OK' not in out, out
    assert 'Traceback' not in out, out
    assert _long_name not in out, 'full 500-char token must be truncated'
    # sanitizer may mask/repr-truncate the token (e.g. ['***']); accept prefix or sanitized evidence
    assert (('A' * 50) in out) or ('***' in out) or ("['" in out), (
        'should include recognizable truncated/sanitized evidence', out)
    assert len(out) < 5000, ('output should be bounded', len(out))
    # 白名單內（含 strip 後比對）正常通過
    r = _subprocess_load_scraper(
        base + "RESOURCE_TYPES = [' Ct ', 'EzTravel', 'Ct']\n",
        _LOAD_SETTINGS + "print(list(settings.RESOURCE_TYPES))\n")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "['Ct', 'EzTravel']" in r.stdout
    # 空清單維持既有行為：警告並退回預設（不 exit）
    r = _subprocess_load_scraper(
        base + "RESOURCE_TYPES = []\n",
        _LOAD_SETTINGS + "print(list(settings.RESOURCE_TYPES))\n")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "['Ct', 'EzTravel']" in r.stdout
    # 格式驗證順序：格式非法項先被過濾、不觸發白名單錯誤
    r = _subprocess_load_scraper(
        base + "RESOURCE_TYPES = ['Ct', 'Bad1', 'Ez Travel']\n",
        _LOAD_SETTINGS + "print(list(settings.RESOURCE_TYPES))\n")
    assert r.returncode == 0, (r.stdout, r.stderr)
    assert "['Ct']" in r.stdout


def test_config_bad_city_code_fail_closed_exits_without_querying():
    # 城市碼 fail-closed（比照 RESOURCE_TYPES 白名單 exit）：格式不像 3-4 碼
    # 大寫英文字母時 config 錯誤 exit 1、零查詢（載入設定時拒絕，腳本的
    # 查詢回呼永不執行）。舊版 warn-continue 釘選已隨此決策更新：不合法城市碼
    # 會流入 Referer 標頭／訂票連結／通知航線，繼續使用只會產生壞請求。
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    script = (
        "import os\n"
        "from datetime import datetime, timedelta\n"
        + _LOAD_SETTINGS +
        "print('CITIES', settings.FROM_CITY, settings.TO_CITY)\n"
        "scraper.STATE_FILE = os.path.join(os.getcwd(), '.test_state.json')\n"
        "calls = []\n"
        "scraper.query_one_resource = lambda date, rt: (calls.append(rt), (True, 9999.0, None))[1]\n"
        "_d = (datetime.now() + timedelta(days=30)).strftime('%Y-%m-%d')\n"
        "scraper.run_scraper(_d, _d)\n"
        "print('QUERIED', calls)\n")
    # FROM 不合法（TO 合法）：exit 1、印 FROM_CITY、且 載入設定未完成故無查詢痕跡
    r = _subprocess_load_scraper(
        base + "FROM_CITY = 'S1'\nTO_CITY = 'TPE'\n",
        script)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert 'FROM_CITY 格式' in out and '已拒絕執行' in out, out
    assert 'CITIES' not in r.stdout and 'QUERIED' not in r.stdout, out
    # TO 不合法（FROM 合法）：exit 1、印 TO_CITY、同樣零查詢
    r = _subprocess_load_scraper(
        base + "FROM_CITY = 'SPK'\nTO_CITY = 'TPE99'\n",
        script)
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert 'TO_CITY 格式' in out and '已拒絕執行' in out, out
    assert 'CITIES' not in r.stdout and 'QUERIED' not in r.stdout, out


def test_config_non_ascii_city_codes_fail_closed_before_querying():
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    script = (
        "import atexit\n"
        "query_calls = []\n"
        "atexit.register(lambda: print('QUERY_COUNT', len(query_calls)))\n"
        + _LOAD_SETTINGS +
        "print('LOAD_COMPLETE')\n"
        "import os\n"
        "from datetime import datetime\n"
        "scraper.STATE_FILE = os.path.join(os.getcwd(), '.test_state.json')\n"
        "scraper.query_one_resource = lambda date, rt: (query_calls.append(rt) or (True, 9999.0, None))\n"
        "_today = datetime.now().strftime('%Y-%m-%d')\n"
        "scraper.run_scraper(_today, _today)\n")

    for field in ('FROM_CITY', 'TO_CITY'):
        other_field = 'TO_CITY' if field == 'FROM_CITY' else 'FROM_CITY'
        for invalid_city in ('ＡＢＣ', 'ＡＢＣＤ', 'ßPK', 'ıPK'):
            config = base + f"{field} = {invalid_city!r}\n{other_field} = 'OSA'\n"
            result = _subprocess_load_scraper(config, script)
            output = result.stdout + result.stderr

            assert result.returncode == 1, (field, invalid_city, output)
            assert f'{field} 格式' in output and '已拒絕執行' in output, output
            assert 'LOAD_COMPLETE' not in output, output
            assert 'QUERY_COUNT 0' in output, output
            assert 'Traceback' not in output, output


def test_config_target_price_bool_or_nonpositive_warns():
    for raw in ('0', '-5', 'True'):
        r = _subprocess_load_scraper(
            f"TARGET_PRICE = {raw}\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n",
            _LOAD_SETTINGS + "print('ok')\n")
        out = r.stdout + r.stderr
        assert r.returncode == 0, out
        assert 'TARGET_PRICE' in out and '永遠不會觸發' in out, raw


def test_query_one_resource_json_value_error_without_status_code():
    # R-A：response 缺 status_code 屬性且 json() 丟 ValueError → 不得冒出 AttributeError
    def _bad_json():
        raise ValueError('not json')

    resp = types.SimpleNamespace(text='not json body', json=_bad_json)
    assert not hasattr(resp, 'status_code')
    real_post = scraper.requests.post
    scraper.requests.post = lambda *a, **k: resp
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        scraper.requests.post = real_post
    assert ok is False and price is None and err is not None
    assert 'HTTP ?' in err


def test_telegram_failure_description_does_not_forge_log_line():
    # L1：Telegram 400 description 含換行 → 不得偽造一整行 log
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        real = with_mocked_post({'ok': False, 'description': 'Bad\nFAKE LOG LINE'}, 400)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text('x')
        finally:
            restore_post(real)
        out = buf.getvalue()
        assert result is False
        assert not any(line.startswith('FAKE LOG LINE') for line in out.splitlines())
        assert 'Bad FAKE LOG LINE' in out
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_line_token_non_ascii_skipped():
    # L2：LINE token 含零寬字元（U+200B）或非 ASCII（é）→ 略過，不得嘗試 post
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    calls = []

    class R:
        status_code = 200
        text = '{}'

        def json(self):
            return {}

    def fake_post(*a, **k):
        calls.append((a, k))
        return R()

    try:
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        scraper.requests.post = fake_post
        for token in ('FAKE\u200bTOKEN_FOR_TESTS_0123456789', 'FAKEéTOKEN_FOR_TESTS_0123456789'):
            cfg.LINE_CHANNEL_ACCESS_TOKEN = token
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text('x')
            assert result is False, repr(token)
            assert 'LINE_CHANNEL_ACCESS_TOKEN' in buf.getvalue(), repr(token)
        assert calls == []
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_telegram_post_raising_swallowed_after_email_attempted():
    # B：Telegram post 拋 RuntimeError → 吞下不崩潰；Email 管道在 Telegram 之前已送出，
    # 故回傳仍為 True（至少一個管道成功）
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib
    post_calls = []
    smtp_sent = []

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def starttls(self, *a, **k):
            return None

        def login(self, *a, **k):
            return None

        def send_message(self, msg, to_addrs=None, *a, **k):
            smtp_sent.append(msg)
            return {}

        def quit(self):
            return None

        def close(self):
            return None

    def boom_post(url, *a, **k):
        post_calls.append(url)
        raise RuntimeError('telegram post boom')

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = 'sender@gmail.com'
        cfg.GMAIL_PASSWORD = 'fake_app_password_value_123456'
        cfg.TO_EMAIL = 'receiver12345@example.com'
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = boom_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')
        out = buf.getvalue()
        assert result is True
        assert len(smtp_sent) == 1
        assert len(post_calls) == 1 and 'api.telegram.org' in post_calls[0]
        assert 'Email notification sent successfully' in out
        assert 'Failed to send Telegram' in out and 'RuntimeError' in out
    finally:
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib
        _restore_config_values(saved)


def test_telegram_response_json_value_error_returns_false():
    # B：scraper Telegram 路徑 resp.json() 拋 ValueError → body={}、回 False、不崩潰
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post

    class BadJsonResp:
        status_code = 200
        text = 'not json body'

        def json(self):
            raise ValueError('no json here')

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = lambda *a, **k: BadJsonResp()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')
        assert result is False
        assert 'Failed to send Telegram' in buf.getvalue()
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_smtp_send_raising_is_swallowed():
    # B：SMTP send_message 真正被呼叫並拋錯 → 吞下回 False，且錯誤輸出不洩漏密碼原值
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_smtplib = notification_util.smtplib
    password = 'FAKE_GMAIL_PASSWORD_SMTP_RAISE_123456'
    send_attempts = []

    class RaisingSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def starttls(self, *a, **k):
            return None

        def login(self, *a, **k):
            return None

        def send_message(self, msg, to_addrs=None, *a, **k):
            send_attempts.append(msg)
            raise RuntimeError(f'smtp send boom {password}')

        def quit(self):
            return None

        def close(self):
            return None

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = 'sender@gmail.com'
        cfg.GMAIL_PASSWORD = password
        cfg.TO_EMAIL = 'receiver12345@example.com'
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        notification_util.smtplib = types.SimpleNamespace(SMTP=RaisingSMTP)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')
        out = buf.getvalue()
        assert result is False
        assert len(send_attempts) == 1  # 確認失敗的 double 確實被實際呼叫
        assert 'Failed to send Email' in out and 'RuntimeError' in out
        assert password not in out
    finally:
        notification_util.smtplib = real_smtplib
        _restore_config_values(saved)


def test_telegram_message_truncated_over_4000():
    # B：Telegram 訊息 >4000 字須截斷並加截斷標記（payload 長度精確斷言）
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    captured = []

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        captured.append((url, k))
        return R()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = fake_post
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x' * 6000) is True
        assert len(captured) == 1
        text = captured[0][1]['json']['text']
        assert len(text) == 4000 + len('\n…(訊息過長已截斷)')
        assert text.endswith('…(訊息過長已截斷)')
        assert text.startswith('x' * 100)
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_line_exactly_one_of_token_user_warns_and_skips():
    # B：LINE token/user 只設定其中一個 → 警告且略過（不打網路、回 False）
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    calls = []

    class R:
        status_code = 200
        text = '{}'

        def json(self):
            return {}

    def fake_post(*a, **k):
        calls.append((a, k))
        return R()

    try:
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        scraper.requests.post = fake_post
        for token, user_id in (
                ('FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef', ''),
                ('', 'U' + '0' * 32)):
            cfg.LINE_CHANNEL_ACCESS_TOKEN = token
            cfg.LINE_USER_ID = user_id
            calls.clear()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text('x')
            assert result is False, (token, user_id)
            assert calls == []
            assert '只設定了其中一個' in buf.getvalue()
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_line_cr_prefixed_ids_accepted_and_malformed_warns_but_sends():
    # B：C 群組／R 房間前綴 ID 為合法格式（不警告、照常送）；畸形格式 ID 僅警告仍送出
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    calls = []

    class R:
        status_code = 200
        text = '{}'

        def json(self):
            return {}

    def fake_post(*a, **k):
        calls.append((a, k))
        return R()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        scraper.requests.post = fake_post
        for user_id in ('C' + '0' * 32, 'R' + '1' * 32):
            cfg.LINE_USER_ID = user_id
            calls.clear()
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text('x')
            assert result is True, user_id
            assert len(calls) == 1
            assert 'LINE_USER_ID 格式看起來不對' not in buf.getvalue()
        cfg.LINE_USER_ID = 'BAD-ID-FORMAT'
        calls.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')
        assert result is True
        assert len(calls) == 1  # 畸形格式仍嘗試送出
        assert 'LINE_USER_ID 格式看起來不對' in buf.getvalue()
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_telegram_int_chat_id_payload_is_str():
    # B：TELEGRAM_CHAT_ID 為未加引號 int（-100…）→ payload chat_id 須為其字串形式
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    captured = []

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        captured.append((url, k))
        return R()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = ''
        cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = -1001234567890  # 未加引號的 int
        scraper.requests.post = fake_post
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x') is True
        assert len(captured) == 1
        payload_chat_id = captured[0][1]['json']['chat_id']
        assert isinstance(payload_chat_id, str)
        assert payload_chat_id == '-1001234567890'
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_line_request_url_auth_header_and_to_payload():
    # B：單一擷取測試：LINE 請求 URL、Authorization 標頭（Bearer 前綴＋假 token 值）、payload 'to'
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    captured = []
    token = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
    user_id = 'U' + '0' * 32

    class R:
        status_code = 200
        text = '{}'

        def json(self):
            return {}

    def fake_post(url, *a, **k):
        captured.append((url, k))
        return R()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = token
        cfg.LINE_USER_ID = user_id
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = ''
        cfg.TELEGRAM_CHAT_ID = ''
        scraper.requests.post = fake_post
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('hello-line-capture') is True
        assert len(captured) == 1
        url, kwargs = captured[0]
        assert url == 'https://api.line.me/v2/bot/message/push'
        auth = kwargs['headers']['Authorization']
        assert auth.startswith('Bearer ')
        assert auth == f'Bearer {token}'
        assert kwargs['json']['to'] == user_id
        assert kwargs['json']['messages'][0] == {'type': 'text', 'text': 'hello-line-capture'}
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_query_one_resource_request_exception_is_failure():
    # C：post 拋 requests.RequestException（與泛型 Exception 分支區分）→ failure tuple
    def boom(*a, **k):
        raise scraper.requests.RequestException('connection refused marker')

    real_post = scraper.requests.post
    scraper.requests.post = boom
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        scraper.requests.post = real_post
    assert ok is False and price is None
    assert err is not None and 'RequestException' in err and 'connection refused marker' in err


def test_query_one_resource_non_json_body_value_error_status_snippet():
    # C：非 JSON body（json() ValueError）→ failure 且錯誤含 HTTP 狀態與 body 片段
    class R:
        status_code = 502
        text = 'NOT_JSON_BODY_SNIPPET_12345 trailing text'

        def json(self):
            raise ValueError('no json here')

    real_post = scraper.requests.post
    scraper.requests.post = lambda *a, **k: R()
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        scraper.requests.post = real_post
    assert ok is False and price is None and err is not None
    assert '502' in err and '不是 JSON' in err
    assert 'NOT_JSON_BODY_SNIPPET_12345' in err


def test_query_one_resource_unparseable_head_code_string_is_failure():
    # C：head.code 為無法解析成數字的字串 → float() ValueError 分支 → failure（含原始 code 顯示）
    real = with_mocked_post({'head': {'code': 'not-a-number', 'message': 'badcode marker'}, 'data': {}})
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None and err is not None
    assert 'head.code=not-a-number' in err and 'badcode marker' in err


def test_query_one_resource_data_non_dict_is_failure():
    # C：data 為非 dict（字串）→ failure，不得當無票成功
    real = with_mocked_post({'head': {'code': 0}, 'data': 'oops'})
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None and err is not None
    assert 'data' in err and '型別 str' in err


def test_load_state_rejects_corrupt_and_non_dict_json_but_keeps_valid_state_sanitizing():
    # Existing malformed/non-object state is unverifiable, while valid snapshots still
    # discard transient intent keys as before.
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    try:
        scraper.STATE_FILE = state_path
        for content in ('{not valid json', '[1,2]'):
            with open(state_path, 'w', encoding='utf-8') as f:
                f.write(content)
            try:
                scraper.load_state()
                raise AssertionError('existing invalid state must not be reset')
            except scraper.StateFileUnverifiableError:
                pass
        # 檔內殘留 intent 鍵（手工植入／舊快照）載入時剔除，其餘欄位保留
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2,
                        '_partial_failure_streak_absolute': 999,
                        '_partial_failure_alert_absolute': 1234567890}, f)
        assert scraper.load_state() == {'partial_failure_streak': 2}
    finally:
        scraper.STATE_FILE = real_state


def test_missing_state_file_allows_first_run_initialization():
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    try:
        scraper.STATE_FILE = state_path
        assert scraper.load_state() == {}
        assert not os.path.exists(state_path)
        assert scraper.save_state({'version': 2}) is True
        with open(state_path, 'r', encoding='utf-8') as f:
            assert json.load(f) == {'version': 2}
    finally:
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_existing_dangling_state_symlink_is_not_first_run_or_replaced():
    now = 1_700_000_000.0
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    try:
        os.symlink(os.path.join(tmpdir, 'missing-target'), state_path)
        stderr = []
        code, _sends, queries, _state = _main_exit_case(
            (True, 9999.0, None), True, fixed_time=now,
            shared_state_path=state_path, stderr_out=stderr)
        assert code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert queries == []
        assert stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
        assert os.path.islink(state_path)
        assert not os.path.exists(os.path.join(tmpdir, 'missing-target'))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_existing_regular_state_symlink_stops_without_following_or_mutating_target():
    now = 1_700_000_000.0
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    target_path = os.path.join(tmpdir, 'target.json')
    raw = b'{}'
    try:
        with open(target_path, 'wb') as f:
            f.write(raw)
        os.symlink(target_path, state_path)
        snapshots, stderr = [], []
        code, _sends, queries, _state = _main_exit_case(
            (True, 9999.0, None), True, fixed_time=now,
            shared_state_path=state_path, state_snapshot_out=snapshots,
            stderr_out=stderr)
        assert code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert queries == []
        assert stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
        assert os.path.islink(state_path)
        assert snapshots[0]['raw'] == snapshots[0]['initial_raw']
        with open(target_path, 'rb') as f:
            assert f.read() == raw
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _load_scraper_state_in_child(path, result_pipe):
    try:
        scraper.STATE_FILE = path
        scraper.load_state()
    except BaseException as exc:
        result_pipe.send(('error', type(exc).__name__))
    else:
        result_pipe.send(('loaded', None))
    finally:
        result_pipe.close()


def test_fifo_state_preflight_fails_without_blocking():
    if not hasattr(os, 'mkfifo'):
        return
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.fifo')
    process = None
    recv_pipe = send_pipe = None
    try:
        os.mkfifo(state_path)
        ctx = multiprocessing.get_context('fork')
        recv_pipe, send_pipe = ctx.Pipe(duplex=False)
        process = ctx.Process(target=_load_scraper_state_in_child,
                              args=(state_path, send_pipe))
        process.start()
        send_pipe.close()
        send_pipe = None
        process.join(timeout=2)
        assert not process.is_alive(), 'state preflight blocked opening a FIFO'
        assert recv_pipe.poll(), 'state preflight exited without reporting its result'
        outcome, detail = recv_pipe.recv()
        assert outcome == 'error', (outcome, detail)
        assert detail == 'StateFileUnverifiableError'
        assert os.path.exists(state_path) and stat.S_ISFIFO(os.stat(state_path).st_mode)
    finally:
        if process is not None and process.is_alive():
            process.terminate()
            process.join(timeout=2)
        if recv_pipe is not None:
            recv_pipe.close()
        if send_pipe is not None:
            send_pipe.close()
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_existing_malformed_or_non_object_state_stops_before_queries_and_preserves_bytes():
    now = 1_700_000_000.0
    for raw in (b'{not valid json', b'[1, 2]'):
        tmpdir = tempfile.mkdtemp()
        state_path = os.path.join(tmpdir, 'state.json')
        try:
            with open(state_path, 'wb') as f:
                f.write(raw)
            snapshots, stderr = [], []
            code, _sends, queries, _state = _main_exit_case(
                (True, 9999.0, None), True, fixed_time=now,
                shared_state_path=state_path, state_snapshot_out=snapshots,
                stderr_out=stderr)
            assert code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
            assert queries == []
            assert stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
            assert snapshots[0]['initial_raw'].encode() == raw
            assert snapshots[0]['raw'].encode() == raw
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def test_existing_unreadable_state_stops_before_queries_and_preserves_bytes():
    real_open = builtins.open
    now = 1_700_000_000.0
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    raw = b'{"request_blocked":"http_403"}'
    try:
        with real_open(state_path, 'wb') as f:
            f.write(raw)
        reads = {'count': 0}

        def unreadable_open(path, *args, **kwargs):
            if os.fspath(path) == state_path:
                reads['count'] += 1
                if reads['count'] > 1:
                    raise PermissionError('simulated unreadable state')
            return real_open(path, *args, **kwargs)

        builtins.open = unreadable_open
        try:
            stderr = []
            code, _sends, queries, _state = _main_exit_case(
                (True, 9999.0, None), True, fixed_time=now,
                shared_state_path=state_path, stderr_out=stderr)
        finally:
            builtins.open = real_open

        assert code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert queries == []
        assert stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
        with real_open(state_path, 'rb') as f:
            assert f.read() == raw
    finally:
        builtins.open = real_open
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_active_extended_cooldown_requires_consistent_marker_and_pair():
    now = 1_700_000_000.0
    invalid_states = (
        # Marker missing, malformed, or false while pair duration requires extended mode.
        {'rate_limit_until': now + 7200, 'rate_limit_issued_at': now},
        {'rate_limit_until': now + 7200, 'rate_limit_issued_at': now,
         'rate_limit_extended': 'true'},
        {'rate_limit_until': now + 7200, 'rate_limit_issued_at': now,
         'rate_limit_extended': False},
        # Extended marker without a complete deadline pair must not be reinterpreted as legacy.
        {'rate_limit_until': now + 7200, 'rate_limit_extended': True},
        {'rate_limit_extended': True},
        # A complete pair can still be contradictory or exceed the supported maximum.
        {'rate_limit_until': now + 3600, 'rate_limit_issued_at': now + 7200,
         'rate_limit_extended': True},
        {'rate_limit_until': now + scraper.RATE_LIMIT_MAX_COOLDOWN_SECONDS + 1,
         'rate_limit_issued_at': now, 'rate_limit_extended': True},
    )
    for seed in invalid_states:
        tmpdir = tempfile.mkdtemp()
        state_path = os.path.join(tmpdir, 'state.json')
        try:
            snapshots, stderr = [], []
            code, _sends, queries, _state = _main_exit_case(
                (True, 9999.0, None), True, fixed_time=now, seed_state=seed,
                shared_state_path=state_path, state_snapshot_out=snapshots,
                stderr_out=stderr)
            assert code == scraper.EXIT_RATE_LIMITED_INCOMPLETE, seed
            assert queries == [], seed
            assert stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
            assert snapshots[0]['raw'] == snapshots[0]['initial_raw'], seed
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def test_expired_contradictory_cooldown_pairs_stop_and_preserve_original_bytes():
    now = 1_700_000_000.0
    invalid_states = (
        {'rate_limit_until': now - 100, 'rate_limit_issued_at': now,
         'rate_limit_extended': True},
        {'rate_limit_until': now - 100,
         'rate_limit_issued_at': now - 100 - scraper.RATE_LIMIT_MAX_COOLDOWN_SECONDS - 1,
         'rate_limit_extended': True},
        {'rate_limit_until': now - 100, 'rate_limit_issued_at': now - 50,
         'rate_limit_extended': True},
    )
    for seed in invalid_states:
        tmpdir = tempfile.mkdtemp()
        state_path = os.path.join(tmpdir, 'state.json')
        raw = json.dumps(seed, separators=(',', ':')).encode('utf-8')
        try:
            with open(state_path, 'wb') as f:
                f.write(raw)
            snapshots, stderr = [], []
            code, _sends, queries, _state = _main_exit_case(
                (True, 9999.0, None), True, fixed_time=now,
                shared_state_path=state_path, state_snapshot_out=snapshots,
                stderr_out=stderr)
            assert code == scraper.EXIT_RATE_LIMITED_INCOMPLETE, seed
            assert queries == [], seed
            assert stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
            assert snapshots[0]['raw'].encode('utf-8') == raw, seed
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def test_duplicate_cooldown_json_stops_before_queries_and_preserves_bytes():
    now = 1_700_000_000.0
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    raw = (f'{{"rate_limit_until":{now + 300},"rate_limit_until":{now - 100}}}'
           .encode('ascii'))
    try:
        with open(state_path, 'wb') as f:
            f.write(raw)
        snapshots, stderr = [], []
        code, _sends, queries, _state = _main_exit_case(
            (True, 9999.0, None), True, fixed_time=now,
            shared_state_path=state_path, state_snapshot_out=snapshots,
            stderr_out=stderr)
        assert code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert queries == []
        assert stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
        assert snapshots[0]['raw'].encode('ascii') == raw
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_save_state_refuses_to_merge_over_active_inconsistent_cooldown():
    now = 1_700_000_000.0
    real_state, real_time = scraper.STATE_FILE, scraper.time
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    raw = json.dumps({'rate_limit_until': now + 7200,
                      'rate_limit_issued_at': now}).encode()
    try:
        scraper.STATE_FILE = state_path
        scraper.time = types.SimpleNamespace(time=lambda: now, sleep=lambda _seconds: None)
        for original in (raw, b'{broken json', b'[1, 2]'):
            with open(state_path, 'wb') as f:
                f.write(original)
            assert scraper.save_state(
                {'notified': {scraper.dedup_key(FUTURE): 3000}}) is False
            with open(state_path, 'rb') as f:
                assert f.read() == original
    finally:
        scraper.STATE_FILE, scraper.time = real_state, real_time
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_save_state_refuses_to_erase_expired_contradictory_cooldown_pair():
    now = 1_700_000_000.0
    real_state, real_time = scraper.STATE_FILE, scraper.time
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    raw = (f'{{"rate_limit_until":{now - 100},"rate_limit_issued_at":{now},'
           '"rate_limit_extended":true}').encode('ascii')
    try:
        with open(state_path, 'wb') as f:
            f.write(raw)
        scraper.STATE_FILE = state_path
        scraper.time = types.SimpleNamespace(time=lambda: now, sleep=lambda _seconds: None)
        assert scraper.save_state(
            {'notified': {scraper.dedup_key(FUTURE): 3000}}) is False
        with open(state_path, 'rb') as f:
            assert f.read() == raw
    finally:
        scraper.STATE_FILE, scraper.time = real_state, real_time
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_removing_request_blocked_keeps_positive_retry_after_cooldown_until_expiry():
    now = 1_700_000_000.0
    blocked = _main_http_case({'Retry-After': '7200'}, fixed_time=now,
                              status_code=403, suppress_failure_alert=False)
    state = dict(blocked['first_state'])
    assert state['request_blocked'] == 'http_403'
    assert state['rate_limit_until'] == now + 7200
    assert state['rate_limit_issued_at'] == now
    assert state['rate_limit_extended'] is True

    del state['request_blocked']  # operator removes only the manual block marker
    code, sends, queries, _ = _main_exit_case(
        (True, 9999.0, None), True, fixed_time=now + 7199, seed_state=state)
    assert (code, sends, queries) == (scraper.EXIT_RATE_LIMITED_INCOMPLETE, [], [])

    code, sends, queries, _ = _main_exit_case(
        (True, 9999.0, None), True, fixed_time=now + 7200, seed_state=state)
    assert code == scraper.EXIT_OK
    assert sends == []
    assert len(queries) == 2


def test_save_state_write_failure_warns_sanitized():
    # D：save_state 寫入失敗 → 印警告、不拋例外；警告僅印 basename 與例外類別（不印絕對路徑/例外訊息，無機密原值）
    cfg = fake_config
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    real_state = scraper.STATE_FILE
    real_update = scraper.update_state
    tmpdir = tempfile.mkdtemp()
    secret = 'TOPSECRET_SAVE_STATE_TOKEN_123456'
    try:
        # 子案例 1（真實路徑）：STATE_FILE 指向目錄 → 原子取代失敗 → 警告且不崩潰
        dir_path = os.path.join(tmpdir, 'state_is_dir')
        os.mkdir(dir_path)
        scraper.STATE_FILE = dir_path
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert scraper.save_state({'notified': {scraper.dedup_key(FUTURE): 4000}}) is False
        assert '無法寫入狀態檔' in buf.getvalue()
        assert 'state_is_dir' in buf.getvalue()
        assert dir_path not in buf.getvalue()

        # 子案例 2：update_state 拋含機密的例外 → 警告僅印 basename 與例外類別（不印例外訊息內文）
        cfg.TELEGRAM_BOT_TOKEN = secret
        scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')

        def boom(path, mutator, indent=None, **kwargs):
            raise RuntimeError(f'write failed {secret}')

        scraper.update_state = boom
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert scraper.save_state({'notified': {scraper.dedup_key(FUTURE): 4000}}) is False
        out = buf.getvalue()
        assert '無法寫入狀態檔' in out
        assert 'state.json' in out
        assert scraper.STATE_FILE not in out
        assert 'RuntimeError' in out
        assert secret not in out
        assert 'write failed' not in out
    finally:
        scraper.update_state = real_update
        scraper.STATE_FILE = real_state
        _restore_config_values(saved)


def test_run_scraper_bad_date_format_returns_config_error():
    # E：日期格式錯誤（2026/01/01）→ 回 ([], 1) 非 SystemExit、印日期格式錯誤、不打任何查詢
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    calls = []

    def bomb(*a, **k):
        calls.append((a, k))
        raise AssertionError('query 不應被呼叫')

    try:
        scraper.query_one_resource = bomb
        scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper('2026/01/01', FUTURE)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
        assert '日期格式錯誤' in buf.getvalue()
        assert calls == []
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_reversed_range_returns_config_error():
    # E：END < START → 拒絕執行（回 ([], 1) 非 SystemExit），不打任何查詢
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    calls = []

    def bomb(*a, **k):
        calls.append((a, k))
        raise AssertionError('query 不應被呼叫')

    try:
        scraper.query_one_resource = bomb
        scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper(FUTURE2, FUTURE)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
        assert '晚於 END_DATE' in buf.getvalue()
        assert calls == []
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_fully_past_range_returns_config_error():
    # E：整段日期皆在過去（動態過去日期）→ 回 ([], 1) 拒絕執行，不打任何查詢
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    calls = []

    def bomb(*a, **k):
        calls.append((a, k))
        raise AssertionError('query 不應被呼叫')

    try:
        scraper.query_one_resource = bomb
        scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
        today = datetime.now().date()
        start = (today - timedelta(days=10)).strftime('%Y-%m-%d')
        end = (today - timedelta(days=5)).strftime('%Y-%m-%d')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper(start, end)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
        out = buf.getvalue()
        assert '已過期' in out
        assert calls == []
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_past_start_clipped_to_today():
    # E：START 在過去 → 裁切至今天才開始查詢；被查日期不得早於今天
    real_query = scraper.query_one_resource
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    queried = []
    sends = []

    def fake_query(date, rt):
        queried.append(date.strftime('%Y-%m-%d'))
        return (True, 9999.0, None)  # 高於門檻，不觸發通知

    try:
        # 種入空狀態檔：確保讀的是暫存狀態而非真實檔（真實檔若有跨輪冷卻會
        # 使本測假查詢被冷卻短路、次數斷言失敗）
        with open(state_path, 'w', encoding='utf-8') as f:
            f.write('{}')
        scraper.query_one_resource = fake_query
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
        scraper.STATE_FILE = state_path
        # Production re-reads datetime.now().date() internally: a midnight rollover
        # during the call would shrink the clipped range (the end date is fixed),
        # so retry once with a fresh snapshot rather than loosening the
        # exactly-two-days assertions below.
        for _attempt in range(2):
            today_at_setup = datetime.now().date()
            today_str = today_at_setup.strftime('%Y-%m-%d')
            tomorrow_str = (today_at_setup + timedelta(days=1)).strftime('%Y-%m-%d')
            start = (today_at_setup - timedelta(days=5)).strftime('%Y-%m-%d')
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result, _code = scraper.run_scraper(start, tomorrow_str)
            if datetime.now().date() == today_at_setup:
                break
            queried.clear()
            sends.clear()
        out = buf.getvalue()
        assert result == []
        assert len(set(queried)) == 2
        assert all(
            today_at_setup.strftime('%Y-%m-%d') <= d <= (today_at_setup + timedelta(days=2)).strftime('%Y-%m-%d')
            for d in queried
        )
        assert min(queried) >= today_at_setup.strftime('%Y-%m-%d')
        assert len(queried) == 2 * len(fake_config.RESOURCE_TYPES)
        assert all(d >= today_str for d in queried)
        assert '已自動裁切至今天' in out and today_str in out
        assert sends == []
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_partial_failure_with_price_warns():
    # E（Med-1）：一種來源失敗、另一種有價格 → 印「部分查詢失敗」警告並依成功來源取價，
    # 不得誤報全部失敗（既有部分失敗測試覆蓋的是另一來源無票的分支）
    real_query = scraper.query_one_resource
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    calls = []
    sends = []

    def fake_query(date, rt):
        calls.append(rt)
        if rt == 'Ct':
            return (False, None, 'ct boom')
        return (True, 4500.0, None)

    scraper.query_one_resource = fake_query
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    # B2：部分失敗輪會落盤 streak；隔離狀態檔避免污染共用預設狀態檔（累積達門檻誤發告警）
    scraper.STATE_FILE = state_path
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result, _code = scraper.run_scraper(FUTURE, FUTURE)
        out = buf.getvalue()
        assert result == []  # 4500 高於門檻 4000，無便宜票
        assert sorted(calls) == sorted(fake_config.RESOURCE_TYPES)
        assert '部分查詢失敗' in out and '僅依未失敗的來源取價' in out
        assert '部分失敗 1 天' in out  # B2：有價+單源失敗計 partial（非 success）
        assert '當日最低可比較價' in out and '4,500' in out
        assert '全部查詢失敗' not in out
        assert sends == []
        with open(state_path, 'r', encoding='utf-8') as _f:
            assert json.load(_f).get('partial_failure_streak') == 1
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_future_last_failure_alert_treated_as_zero():
    # E：state 內 last_failure_alert 為未來時間戳（時鐘跳躍/快照還原）→ 視為 0，
    # 全滅告警照常送出（若未重置，未來的 ts 會讓冷卻判斷誤判為冷卻中而抑制）
    import time as _time
    real_query = scraper.query_one_resource
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    sends = []
    scraper.query_one_resource = lambda date, rt: (False, None, 'boom')
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'last_failure_alert': _time.time() + 100000}, f)
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        ts = state['last_failure_alert']
        assert _time.time() - 60 < ts <= _time.time() + 1
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state


def test_run_scraper_mixed_new_and_already_notified_skip_message():
    # E：新日期＋已通知同價日期並存 → 只送新日期，並加「其餘已通知未重發」註記
    real_query = scraper.query_one_resource
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    sends = []
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {scraper.dedup_key(FUTURE): 3999.0}}, f)
        with contextlib.redirect_stdout(io.StringIO()):
            result, _code = scraper.run_scraper(FUTURE, FUTURE2)
        assert len(result) == 2  # 當日找齊兩天（found 清單含兩天，與通知去重無關）
        assert len(sends) == 1
        assert f'日期: {FUTURE2}' in sends[0]
        assert f'日期: {FUTURE}\n' not in sends[0]
        assert '其餘 1 筆價格未再下跌，已通知過，未重發' in sends[0]
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][scraper.dedup_key(FUTURE)] == 3999.0
        assert state['notified'][scraper.dedup_key(FUTURE2)] == 3999.0
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state


def test_config_missing_start_date_exits_without_leak():
    # G：config 缺 START_DATE 欄位 → 非零退出、不印 traceback、不洩漏 token 原值
    secret = 'TOPSECRET_MISSING_FIELD_CHECK_123456'
    r = _subprocess_load_scraper(
        f"TARGET_PRICE = 4000\nEND_DATE='2027-01-01'\nLINE_CHANNEL_ACCESS_TOKEN = '{secret}'\n",
        "import scraper; raise SystemExit(scraper.main())")
    out = r.stdout + r.stderr
    assert r.returncode == 1
    assert '缺少必要欄位: START_DATE' in out
    assert 'Traceback' not in out
    assert secret not in out


def test_config_syntax_error_exits_without_leak():
    # G：config.py 語法錯誤 → 非零退出、不印 traceback、不洩漏 token 原值
    secret = 'TOPSECRET_SYNTAX_ERROR_CHECK_123456'
    r = _subprocess_load_scraper(
        f"LINE_CHANNEL_ACCESS_TOKEN = '{secret}'\nTARGET_PRICE = (\n",
        "import scraper; raise SystemExit(scraper.main())")
    out = r.stdout + r.stderr
    assert r.returncode == 1
    assert '無法載入' in out and 'SyntaxError' in out
    assert 'Traceback' not in out
    assert secret not in out


def test_config_request_delay_non_numeric_and_non_finite_defaults_07():
    # G：REQUEST_DELAY_SECONDS 為 'abc' / inf / nan → 有效值回退 0.7（子行程印常數驗證）
    base = "TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    for raw in ("'abc'", "float('inf')", "float('nan')"):
        r = _subprocess_load_scraper(
            base + f"REQUEST_DELAY_SECONDS = {raw}\n",
            _LOAD_SETTINGS + "print('REQUEST_DELAY', settings.REQUEST_DELAY)\n")
        assert r.returncode == 0, (raw, r.stderr)
        _m = re.search(r'(?m)^REQUEST_DELAY\s+(\S+)\s*$', r.stdout)
        assert _m is not None, (raw, r.stdout)
        assert float(_m.group(1)) == 0.7, raw


def test_sanitize_direct_non_string_inputs():
    # H：直接以非字串輸入呼叫 sanitize（str 轉換與 fail-safe 的實際邊界）
    import sanitize_util
    assert sanitize_util.sanitize(123) == '123'
    assert sanitize_util.sanitize(None) == 'None'
    out_bytes = sanitize_util.sanitize(b'SUPERSECRETBYTESVALUE123456')
    assert 'SUPERSECRETBYTESVALUE123456' not in out_bytes
    assert out_bytes == "b'***'"
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        secret = 'DIRECT_SANITIZE_SECRET_123456'
        fake_config.TELEGRAM_BOT_TOKEN = secret
        assert sanitize_util.sanitize(RuntimeError(f'boom {secret} end')) == 'boom *** end'
    finally:
        _restore_config_values(saved)

    class BadStr:
        def __str__(self):
            raise RuntimeError('str boom')

    assert sanitize_util.sanitize(BadStr()) == '***（脫敏失敗）'
    assert sanitize_util.sanitize_truncated(BadStr(), 100) == '***（脫敏失敗）'


def test_config_unpinned_first_sight_rewrite_loads_b_subprocess():
    # 未釘選首次見到：子行程僅 `import config`（A，未呼叫 pin、未 import scraper/run_schedule）後改寫為 B，
    # 首次 get_config() 須 reload 對齊 B（殺 _config_ok_key 為 None 時僅記錄鍵的 mutant），且 sanitize 須遮 B。
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'
    token_b = token_a.replace('A', 'B').replace('1', '2')  # 等長 → size 不變（同秒同 size）
    assert len(token_a) == len(token_b)
    _base_ns = 1700000000100000000  # 1700000000.1s

    def cfg_text(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_text(token_a))
    os.utime(os.path.join(tmp, 'config.py'), ns=(_base_ns, _base_ns))
    script = r"""
import os
import config
assert config.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A__
cfg_path = os.path.join(os.getcwd(), 'config.py')
import importlib.util as _ilu
print('PYC_EXISTS', os.path.exists(_ilu.cache_from_source(cfg_path)))
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__TOKEN_B_CFG__)
os.utime(cfg_path, ns=(1700000000500000000, 1700000000500000000))  # 同整數秒 +0.4s
import sanitize_util
_cfg = sanitize_util.get_config()
print('TOKEN', _cfg.LINE_CHANNEL_ACCESS_TOKEN if _cfg is not None else 'NONE')
print('SANITIZED', sanitize_util.sanitize('leaked ' + __TOKEN_B__ + ' end'))
"""
    script = (script.replace('__TOKEN_A__', repr(token_a))
                    .replace('__TOKEN_B_CFG__', repr(cfg_text(token_b)))
                    .replace('__TOKEN_B__', repr(token_b)))
    _env = {**os.environ, 'PYTHONPATH': child_root()}
    _env.pop('PYTHONDONTWRITEBYTECODE', None)
    _env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, '-c', script], cwd=tmp,
                       env=_env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'PYC_EXISTS True' in r.stdout, r.stdout
    token_line = next(line for line in r.stdout.splitlines() if line.startswith('TOKEN'))
    assert token_b in token_line and token_a not in token_line, token_line
    sanitized_line = next(line for line in r.stdout.splitlines() if line.startswith('SANITIZED'))
    assert token_b not in sanitized_line and '***' in sanitized_line, sanitized_line


def test_sanitize_exact_secret_length_threshold_boundary():
    # H：精確遮蔽長度門檻的刻意邊界（_MIN_EXACT_LEN=3）：len 2 不遮、len 3 遮
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = 'ab'
        assert scraper.sanitize('leaked ab here') == 'leaked ab here'
        fake_config.TELEGRAM_BOT_TOKEN = 'abc'
        assert scraper.sanitize('leaked abc here') == 'leaked *** here'
    finally:
        _restore_config_values(saved)


def test_sanitize_bare_unknown_token_preserved_with_broken_config():
    # H：config 損毀（None）時，裸貼的短未知 token 無脈絡可遮 → 原樣保留（接受的邊界，僅樣式遮蔽）
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        assert sanitize_util.sanitize('bare UNKNOWNTOKEN123 end') == 'bare UNKNOWNTOKEN123 end'
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_invisible_split_secret_masked():
    # S1：U+2060（WORD JOINER）與 U+00AD（SOFT HYPHEN）切開的裸機密，剝除後重組遮蔽
    secret = 'WORDJOINERSECRET123456'
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = secret
        for ch in ('\u2060', '\u00ad'):
            out = scraper.sanitize(f'leaked {secret[:9]}{ch}{secret[9:]} end')
            assert secret not in out, repr(ch)
            assert secret[:9] not in out, repr(ch)
            assert ch not in out, repr(ch)
            assert '***' in out, repr(ch)
    finally:
        _restore_config_values(saved)


def test_sanitize_mixed_case_percent_encoded_secret_masked():
    # S2：百分號編碼後字母大小寫任意混合（非整段小寫、非僅 %xx 大小寫）亦須遮蔽
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = '123456789:ABCdefSECRET123xyz'
        out = scraper.sanitize('leaked 123456789%3aabcDEFsecret123XYZ end')
        assert '123456789%3aabcDEFsecret123XYZ' not in out
        assert '123456789:ABCdefSECRET123xyz' not in out
        assert '***' in out
    finally:
        _restore_config_values(saved)


def test_sanitize_uppercased_to_email_masked():
    # S3：識別欄位 TO_EMAIL 的整段大寫變體亦須遮蔽
    value = 'hidden_receiver_98765@example.com'
    saved = _save_config_values(('TO_EMAIL',))
    try:
        fake_config.TO_EMAIL = value
        out = scraper.sanitize(f'leaked {value.upper()} end')
        assert value.upper() not in out
        assert '***' in out
    finally:
        _restore_config_values(saved)


def test_sanitize_contextual_caps_cover_long_values_broken_config():
    # S4：未加引號 8 詞密碼（新上限 12 tokens）與引號內 2400 字尾段值（新上限 8000）
    # 在 config 損毀（None）時仍須整段遮蔽，不得漏出尾段
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('GMAIL_PASSWORD=alpha bravo charlie delta echo foxtrot golf hotel')
        for word in ('alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot', 'golf', 'hotel'):
            assert word not in out, word
        quoted_value = 'A' * 2400 + ' TAILSECRET999'
        out2 = sanitize_util.sanitize(f'MY_TOKEN="{quoted_value}"')
        assert 'TAILSECRET999' not in out2
        assert 'A' * 100 not in out2
        assert '***' in out2
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_truncated_oversized_secret_straddling_limit_masked():
    # S5：9000 字機密跨越 limit 500 邊界，headroom 須延伸至完整機密長度，不得漏出任一片段
    import sanitize_util
    secret = 'S3cr3tK3y!' * 900
    assert len(secret) == 9000
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = secret
        text = 'x' * 490 + secret + 'y' * 100
        out = sanitize_util.sanitize_truncated(text, 500)
        assert len(out) <= 500
        assert secret not in out
        assert secret[:10] not in out
        assert secret[:20] not in out
        assert out == 'x' * 490 + '***' + 'y' * 7
    finally:
        _restore_config_values(saved)


def test_startup_unsafe_repr_and_huge_int_no_traceback():
    # I1：repr 會拋例外的物件與超大整數（10**5000）作 TARGET_PRICE／RESOURCE_TYPES
    # 進入啟動時警告路徑，不得崩潰成 traceback，須走既有 fail-closed 訊息／預設值
    base = "START_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n"
    bad_repr_cls = (
        "class BadRepr:\n"
        "    def __repr__(self):\n"
        "        raise RuntimeError('repr boom')\n"
    )
    # TARGET_PRICE = 10**5000：float() OverflowError 已攔截，但 repr() 本身因
    # 整數位數上限（4300）拋 ValueError——須經 _safe_repr 退回乾淨訊息並 exit(1)
    r = _subprocess_load_scraper(
        "TARGET_PRICE = 10**5000\n" + base,
        _LOAD_SETTINGS + "print('ok')\n")
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert 'TARGET_PRICE' in out and '必須是數字' in out
    assert 'Traceback' not in out

    # TARGET_PRICE 為 __repr__ 拋例外的物件：同樣 exit(1) 且無 traceback
    r = _subprocess_load_scraper(
        bad_repr_cls + "TARGET_PRICE = BadRepr()\n" + base,
        _LOAD_SETTINGS + "print('ok')\n")
    out = r.stdout + r.stderr
    assert r.returncode == 1, out
    assert 'TARGET_PRICE' in out
    assert 'Traceback' not in out

    # RESOURCE_TYPES 項目為 __repr__ 拋例外的物件：警告後退回預設，載入設定成功
    r = _subprocess_load_scraper(
        bad_repr_cls + "TARGET_PRICE = 4000\n" + base + "RESOURCE_TYPES = [BadRepr()]\n",
        _LOAD_SETTINGS + "print(list(settings.RESOURCE_TYPES))\n")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert 'Traceback' not in out
    assert 'RESOURCE_TYPES 沒有合法項目' in out
    assert "['Ct', 'EzTravel']" in r.stdout

    # RESOURCE_TYPES = [10**5000]：警告後退回預設，載入設定成功、無 traceback
    r = _subprocess_load_scraper(
        "TARGET_PRICE = 4000\n" + base + "RESOURCE_TYPES = [10**5000]\n",
        _LOAD_SETTINGS + "print(list(settings.RESOURCE_TYPES))\n")
    out = r.stdout + r.stderr
    assert r.returncode == 0, out
    assert 'Traceback' not in out
    assert "['Ct', 'EzTravel']" in r.stdout


def test_query_one_resource_malformed_classification():
    # 混合空 prices + 畸形 routing（無 prices 鍵）→ 結構異常失敗
    real = with_mocked_post({'head': {'code': 0}, 'data': {'routings': [{'prices': []}, {'fares': [{'price': 4500}]}]}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok is False and price is None and '回應結構異常' in err
    # 全部畸形 → 失敗
    real = with_mocked_post({'head': {'code': 0}, 'data': {'routings': ['oops', {'prices': 'oops'}, None]}})
    ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok is False and price is None and err is not None
    # 合法價格 + 畸形 routing → 成功取最低價並警告
    real = with_mocked_post({'head': {'code': 0}, 'data': {'routings': ['oops', {'prices': [{'price': 4500}, {'price': 5000}]}]}})
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    restore_post(real)
    assert ok is True and price == 4500.0 and err is None
    assert '結構異常' in buf.getvalue()
    # routings=[] 與全部 prices=[] → 無票成功
    for body in ({'head': {'code': 0}, 'data': {'routings': []}},
                 {'head': {'code': 0}, 'data': {'routings': [{'prices': []}, {'prices': []}]}}):
        real = with_mocked_post(body)
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
        restore_post(real)
        assert ok is True and price is None and err is None, body


def test_query_one_resource_routing_get_exception_is_malformed():
    # dict 子類別覆寫 get 拋 RuntimeError → 計為結構異常 malformed，不崩
    # （routing 的 prices 內容合法亦不可達：get 直接拋例外）
    class _ExplodingRouting(dict):
        def get(self, *args, **kwargs):
            raise RuntimeError('boom-get')

    routing = _ExplodingRouting({'prices': [{'price': 4500, 'currency': 'TWD'}]})
    body = {'head': {'code': 0}, 'data': {'routings': [routing]}}
    real = with_mocked_post(body)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None
    assert err is not None and '結構異常' in err


def _main_exit_case(query_result, send_result, seed_last_alert=False, save_result=None,
                    seed_notified=None, seed_state=None, start_date=None, end_date=None,
                    fixed_time=None, lock_oserror=False, from_city=None, state_snapshot_out=None,
                    shared_state_path=None, reuse_state_path=None, stdout_out=None, stderr_out=None,
                    save_calls_out=None, save_raises=False,
                    time_raises=False, clock_box=None):
    """以 main() 跑單一情境，回傳 (code, sends, queries, state)。

    query_result：單一 (ok, price, err) tuple 常數 | list 序列（依呼叫順序逐筆取用，
    耗盡後重用最後一筆；元素可為 tuple、callable(date, rt) 或 Exception 實例——
    呼叫時拋出，如 _RateLimitedError）| callable(date, rt)（回傳值若為 Exception
    實例亦拋出）。
    send_result：bool 常數 | list/tuple 序列（逐次取用，元素可為 bool 或 Exception
    實例——呼叫時拋出）| callable(text)（回傳值為 bool 或 Exception 實例）。
    seed_state：初始狀態 dict；seed_notified：初始 notified dict（與 seed_state 合併，
    notified 鍵以此為準）；seed_last_alert：True 時種入「現在」（有 fixed_time 則為
    fixed_time），數值時種入該時間戳。fixed_time 凍結 scraper.time.time 回傳值（供
    冷卻恰好到期等邊界測試精確控制 elapsed）。lock_oserror：stub try_acquire_lock
    拋 OSError。from_city：暫時覆寫 fake_config.FROM_CITY（供超限連結情境）。
    main() 直接回傳 code（如日期範圍拒絕回 1，不經 SystemExit），本 helper 不吞 SystemExit。
    state 為執行後狀態檔內容（不存在時 {}）；save_result 非 None 時 save_state 被
    stub（不落盤），state 僅反映種入值，不得用於斷言持久化結果。
    state_snapshot_out 為 list 時，附加執行前後狀態檔快照 dict
    （initial_exists/initial_raw/exists/raw），供斷言未寫狀態或未建立狀態檔。
    shared_state_path 非 None 時使用該狀態檔路徑（呼叫端須先建好目錄），
    未給 seed 時不覆寫既有檔案，供「同狀態檔第二輪」情境使用。
    stdout_out 為 list 時附加 main 的 stdout 全文，供斷言冷卻剩餘秒數等輸出。
    save_calls_out 為 list 時，每次 save_state 呼叫都 append 一份深拷貝（供斷言存檔 payload）；
    save_result 非 None 時仍僅回傳常數不落盤，否則呼叫真實原函式。
    save_raises 為 True 時將 scraper.update_state patch 為拋
    OSError('simulated write failure') 的函式（save_state 內部會攔截回 False 並印既有警告），
    執行後還原；與 save_result／save_calls_out 同時使用時以 update_state 拋錯為準
    （save_raises 優先於 save_result 的 stub 回傳路徑，save_calls_out 仍會記錄呼叫）。
    time_raises 為 True 時將 scraper.time 換為 sleep=noop、time 恆拋 RuntimeError 的
    SimpleNamespace（優先於 fixed_time），執行後還原 scraper.time 屬性。
    clock_box 為 dict 時 time() 取 box['now']（若為 BaseException 實例則拋出），
    優先順序 time_raises > clock_box > fixed_time，執行後還原 scraper.time 屬性。
    """
    import time as _time_mod
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_time, real_state = scraper.time, scraper.STATE_FILE
    real_save = scraper.save_state
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    real_rt = fake_config.RESOURCE_TYPES
    real_lock = scraper.try_acquire_lock
    real_update = scraper.update_state
    tmpdir = tempfile.mkdtemp()
    state_path = shared_state_path or reuse_state_path or os.path.join(tmpdir, 'state.json')
    initial_state = dict(seed_state) if seed_state else {}
    if seed_notified is not None:
        initial_state['notified'] = dict(seed_notified)
    if seed_last_alert is True:
        initial_state['last_failure_alert'] = fixed_time if fixed_time is not None else _time_mod.time()
    elif isinstance(seed_last_alert, (int, float)) and not isinstance(seed_last_alert, bool):
        initial_state['last_failure_alert'] = seed_last_alert
    if initial_state:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(initial_state, f)
    _initial_exists = os.path.exists(state_path)
    _initial_raw = None
    if _initial_exists:
        with open(state_path, 'r', encoding='utf-8') as f:
            _initial_raw = f.read()
    scraper.STATE_FILE = state_path
    fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
    fake_config.START_DATE = start_date if start_date is not None else FUTURE
    fake_config.END_DATE = end_date if end_date is not None else FUTURE
    route = _override_settings(FROM_CITY=from_city) if from_city is not None else contextlib.nullcontext()
    if lock_oserror:
        def _raising_lock(_path):
            raise OSError('lock boom')
        scraper.try_acquire_lock = _raising_lock

    _query_seq = list(query_result) if isinstance(query_result, list) else None
    _query_last = [None]

    def fake_query(date, rt):
        queries.append((date, rt))
        if callable(query_result):
            result = query_result(date, rt)
            if isinstance(result, Exception):
                raise result
            return result
        if _query_seq is not None:
            if _query_seq:
                _query_last[0] = _query_seq.pop(0)
            item = _query_last[0]
            if isinstance(item, Exception):
                raise item
            if callable(item):
                result = item(date, rt)
                if isinstance(result, Exception):
                    raise result
                return result
            return item
        if isinstance(query_result, Exception):
            raise query_result
        return query_result

    _send_seq = list(send_result) if isinstance(send_result, (list, tuple)) else None
    _send_last = [True]

    def fake_send(text, subject=None):
        sends.append(text)
        if callable(send_result) and not isinstance(send_result, (list, tuple)):
            result = send_result(text)
            if isinstance(result, Exception):
                raise result
            return result
        if _send_seq is not None:
            if _send_seq:
                _send_last[0] = _send_seq.pop(0)
            item = _send_last[0]
            if isinstance(item, Exception):
                raise item
            return item
        if isinstance(send_result, Exception):
            raise send_result
        return send_result

    scraper.query_one_resource = fake_query
    scraper.send_notification_text = fake_send
    if time_raises:
        def _raising_time():
            raise RuntimeError('time boom')
        scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=_raising_time)
    elif clock_box is not None:
        def _clock():
            _now = clock_box['now']
            if isinstance(_now, BaseException):
                raise _now
            return _now
        scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=_clock)
    else:
        scraper.time = types.SimpleNamespace(
            sleep=lambda s: None,
            time=(lambda: fixed_time) if fixed_time is not None else _time_mod.time)
    if save_raises:
        def _raising_update(*_a, **_k):
            raise OSError('simulated write failure')
        scraper.update_state = _raising_update
    if save_calls_out is not None:
        def _recording_save(state):
            save_calls_out.append(copy.deepcopy(state))
            if save_result is not None and not save_raises:
                return save_result
            return real_save(state)
        scraper.save_state = _recording_save
    elif save_result is not None and not save_raises:
        scraper.save_state = lambda state: save_result
    _stdout_buf = io.StringIO()
    _stderr_buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(_stdout_buf), route:
            if stderr_out is None:
                code = scraper.main()
            else:
                with contextlib.redirect_stderr(_stderr_buf):
                    code = scraper.main()
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.time = real_time
        scraper.STATE_FILE = real_state
        scraper.save_state = real_save
        scraper.update_state = real_update
        scraper.try_acquire_lock = real_lock
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        fake_config.RESOURCE_TYPES = real_rt
    state = {}
    if os.path.exists(state_path):
        try:
            with open(state_path, 'r', encoding='utf-8') as f:
                _loaded = json.load(f)
            state = _loaded if isinstance(_loaded, dict) else {}
        except Exception:
            state = {}
    if state_snapshot_out is not None:
        _exists = os.path.exists(state_path)
        _raw = None
        if _exists:
            with open(state_path, 'r', encoding='utf-8') as f:
                _raw = f.read()
        state_snapshot_out.append({
            'initial_exists': _initial_exists,
            'initial_raw': _initial_raw,
            'exists': _exists,
            'raw': _raw,
        })
    if stdout_out is not None:
        stdout_out.append(_stdout_buf.getvalue())
    if stderr_out is not None:
        stderr_out.append(_stderr_buf.getvalue())
    return code, sends, queries, state


def _main_http_case(retry_after_headers, *, fixed_time, fail_first_time_call=False,
                    body_text='limited', status_code=429,
                    suppress_failure_alert=True, send_result=False, body_unreadable=False):
    """真實查詢路徑（不替換 query_one_resource）兩輪案例，回傳 dict。

    第一輪：stub requests.post 計數並回 status_code（預設 429，headers=
    retry_after_headers，值可為 int/bool 字串或 requests CaseInsensitiveDict，
    body 文字為 body_text），由真實 query_one_resource 拋出
    _RateLimitedError；第二輪：同一共享狀態檔、同一固定時間，post 改回
    200 code:0 空 routings——冷卻未到期時應零 post，到期（0 秒）時應恢復
    1 天×2 來源共 2 post。send_notification_text 被 stub 並記錄於 sends，
    回傳值為 send_result。
    scraper.time 凍結於 fixed_time（sleep no-op）；suppress_failure_alert
    為 True（預設）時種入 last_failure_alert=fixed_time 抑制首輪全滅告警，
    使 sends==[] 可作嚴格斷言；為 False 時不種入，使首輪全滅告警經
    fake_send 記錄（send_result=True 時首輪 exit 應為 2、sends 恰 1）。
    fail_first_time_call=True 時 time() 首次呼叫拋錯、其後回 fixed_time
    （第一輪首個 time() 取樣點即 query 端的 issued_at 取樣）。
    finally 還原 post/send/time/STATE_FILE/config 日期/RESOURCE_TYPES（與既有
    autouse post-restore fixture 相容），暫存目錄於讀妥狀態後清除。
    回傳 keys：first_code/first_posts/first_state/second_code/second_posts/
    sends/state（第二輪後）/stdout（兩輪合併）/state_raw（第二輪後原始文字）。
    """
    real_post, real_send = scraper.requests.post, scraper.send_notification_text
    real_time, real_state = scraper.time, scraper.STATE_FILE
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    real_rt = fake_config.RESOURCE_TYPES
    posts, sends = [], []
    stream_flags, _closed_flags, _body_accesses = [], [], []
    _mode = {}
    _no_body = object()
    _success_body = {'head': {'code': 0}, 'data': {'routings': []}}

    class _FakeHttpResponse:
        def __init__(self, status_code, headers, text, body=_no_body):
            self.status_code = status_code
            self.headers = headers
            self._text_value = text
            self._body = body
            self._tripwire = bool(body_unreadable and _mode.get('round') == 1)
            self.closed = False

        @property
        def text(self):
            if self._tripwire:
                _body_accesses.append('text')
                raise AssertionError('body不應被讀')
            return self._text_value

        @property
        def content(self):
            if self._tripwire:
                _body_accesses.append('content')
                raise AssertionError('body不應被讀')
            return self._text_value.encode('utf-8') if isinstance(self._text_value, str) else self._text_value

        def close(self):
            self.closed = True
            _closed_flags.append(True)

        def json(self):
            if self._tripwire:
                _body_accesses.append('json')
                raise AssertionError('body不應被讀')
            if self._body is _no_body:
                raise ValueError('not json')
            if isinstance(self._body, Exception):
                raise self._body
            return self._body

    def _fake_post(*args, **kwargs):
        posts.append((args, kwargs))
        stream_flags.append(kwargs.get('stream'))
        if body_unreadable and kwargs.get('stream') is not True:
            raise scraper.requests.exceptions.ChunkedEncodingError(
                'simulated transport body consume')
        if _mode.get('round') == 2:
            return _FakeHttpResponse(200, {}, json.dumps(_success_body), _success_body)
        return _FakeHttpResponse(
            status_code, retry_after_headers if retry_after_headers is not None else {}, body_text)

    def _fake_send(text, subject=None):
        sends.append(text)
        return send_result

    def _read_state(path):
        raw = ''
        if os.path.exists(path):
            with open(path, 'r', encoding='utf-8') as f:
                raw = f.read()
        try:
            loaded = json.loads(raw) if raw else {}
        except Exception:
            loaded = {}
        return (loaded if isinstance(loaded, dict) else {}), raw

    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    with open(state_path, 'w', encoding='utf-8') as f:
        json.dump({'last_failure_alert': float(fixed_time)} if suppress_failure_alert else {}, f)
    scraper.STATE_FILE = state_path
    fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
    fake_config.START_DATE = fake_config.END_DATE = FUTURE
    scraper.requests.post = _fake_post
    scraper.send_notification_text = _fake_send
    _time_calls = {'count': 0}

    def _http_time():
        _time_calls['count'] += 1
        if fail_first_time_call and _time_calls['count'] == 1:
            raise RuntimeError('clock boom first call')
        return fixed_time

    scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=_http_time)

    def _run_round(round_no):
        _mode['round'] = round_no
        del posts[:]
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = scraper.main()
        state, raw = _read_state(state_path)
        return code, len(posts), state, raw, buf.getvalue()

    try:
        code1, count1, state1, _raw1, out1 = _run_round(1)
        code2, count2, state2, raw2, out2 = _run_round(2)
        result = {
            'first_code': code1, 'first_posts': count1, 'first_state': state1,
            'second_code': code2, 'second_posts': count2, 'sends': list(sends),
            'state': state2, 'stdout': out1 + out2, 'state_raw': raw2,
            'stream_flags': list(stream_flags), 'closed_count': len(_closed_flags),
            'body_accesses': list(_body_accesses),
        }
    finally:
        scraper.requests.post = real_post
        scraper.send_notification_text = real_send
        scraper.time = real_time
        scraper.STATE_FILE = real_state
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        fake_config.RESOURCE_TYPES = real_rt
        shutil.rmtree(tmpdir, ignore_errors=True)
    return result
def _coverage_tuple(out):
    m = re.search(r'涵蓋統計：成功 (\d+) 天 / 部分失敗 (\d+) 天 / 失敗 (\d+) 天 / 未完成 (\d+) 天', out)
    assert m, '涵蓋統計行不存在'
    return tuple(map(int, m.groups()))


def test_main_exit_codes_total_failure_and_success():
    assert _main_exit_case((False, None, 'boom'), True)[0] == 2
    assert _main_exit_case((False, None, 'boom'), False)[0] == 3
    code, sends, _q, _state = _main_exit_case((False, None, 'boom'), True, seed_last_alert=True)
    assert code == 2 and sends == []  # 冷卻抑制也算 alert handled
    assert _main_exit_case((True, 3999.0, None), True)[0] == 0
    assert _main_exit_case((True, 3999.0, None), False)[0] == 4
    assert _main_exit_case((True, 9999.0, None), True)[0] == 0


def test_main_exit_cheap_delivered_but_persist_failed_is_4():
    out = []
    code, _sends, _q, _state = _main_exit_case(
        (True, 3999.0, None), True, save_result=False, stdout_out=out)
    assert code == 4
    assert '通知送達統計：已送達 1 件 / 未送達 0 件 / 已送達但去重寫入失敗 1 件' in out[0]


def _run_two_batch_case(send_results, save_results=None, stdout_out=None):
    """25 天便宜票兩批經 main() 執行；save_results 非 None 時逐次回傳並記錄 payload。

    回傳 (code, exc, sends, save_calls, state, dates)；exc 捕捉逸出的 BaseException（如 KeyboardInterrupt）。
    stdout_out 為 list 時，將該次完整 stdout append 一次（不給定時回傳 tuple 不變）。
    """
    sends, save_calls = [], []
    real_send, real_query, real_save = scraper.send_notification_text, scraper.query_one_resource, scraper.save_state
    real_state = scraper.STATE_FILE
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    real_rt = fake_config.RESOURCE_TYPES
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    start, end, dates = _cheap_range_dates(25)
    _send_seq = list(send_results)

    def fake_send(text, subject=None):
        sends.append(text)
        item = _send_seq.pop(0) if _send_seq else True
        if isinstance(item, BaseException):
            raise item
        return item

    if save_results is not None:
        _save_seq = list(save_results)

        def fake_save(state):
            save_calls.append({'version': state.get('version'), 'notified': dict(state.get('notified', {}))})
            return _save_seq.pop(0) if _save_seq else True

        scraper.save_state = fake_save
    scraper.send_notification_text = fake_send
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.STATE_FILE = state_path
    fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
    fake_config.REQUEST_DELAY_SECONDS = 0  # N3：25 天兩批情境不驗延遲值，歸零避免地板 sleep
    fake_config.START_DATE, fake_config.END_DATE = start, end
    code, exc = None, None
    _buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(_buf):
            try:
                code = scraper.main()
            except BaseException as e:
                exc = e
        state = {}
        if os.path.exists(state_path):
            with open(state_path, 'r', encoding='utf-8') as f:
                _loaded = json.load(f)
            state = _loaded if isinstance(_loaded, dict) else {}
    finally:
        if stdout_out is not None:
            stdout_out.append(_buf.getvalue())
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.save_state = real_save
        scraper.STATE_FILE = real_state
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        fake_config.RESOURCE_TYPES = real_rt
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        shutil.rmtree(tmpdir, ignore_errors=True)
    return code, exc, sends, save_calls, state, dates


def test_main_two_batches_persist_per_batch_second_save_failed_is_4():
    # 每批送達即存該批 delta；第二批存檔失敗（雖已送達）→ exit 4
    out = []
    code, exc, sends, save_calls, state, dates = _run_two_batch_case(
        [True, True], [True, False], stdout_out=out)
    assert exc is None and code == 4
    assert len(sends) == 2
    assert save_calls == [
        {'version': 2, 'notified': {scraper.dedup_key(d): 3999.0 for d in dates[:20]}},
        {'version': 2, 'notified': {scraper.dedup_key(d): 3999.0 for d in dates[20:]}},
    ]
    assert state == {}  # save 被 stub 取代，不落盤
    # 聚合行：25 件全送達、未送達 0；第二批 5 件去重寫入失敗另加一段（其子集仍計已送達）
    assert '通知送達統計：已送達 25 件 / 未送達 0 件 / 已送達但去重寫入失敗 5 件' in out[0]
    assert '未送達 5 件' not in out[0]


def test_main_keyboard_interrupt_after_first_batch_first_batch_persisted():
    # 中斷代理：第二批送出時 KeyboardInterrupt（BaseException 不被攔截）逸出，第一批已逐批落盤
    code, exc, sends, save_calls, state, dates = _run_two_batch_case([True, KeyboardInterrupt()], None)
    assert isinstance(exc, KeyboardInterrupt)
    assert len(sends) == 2
    assert set(state.get('notified', {})) == {scraper.dedup_key(d) for d in dates[:20]}


def test_main_exit_partial_batch_delivery_first_20_marked_code_4():
    # a（B2/F5 改語意）：25 天便宜票分兩批，第一批送達、第二批失敗且 save ok →
    # undelivered_items=5>0 → exit 4（無更高優先序 2/3 時）；已送達的第一批 20 筆仍照常標記。
    # 舊語意「有送達即 exit 0」會讓長期第二批失敗靜默，故改釘新語意。
    start, end, dates = _cheap_range_dates(25)
    out = []
    code, sends, queries, state = _main_exit_case(
        (True, 3999.0, None), [True, False], start_date=start, end_date=end, stdout_out=out)
    assert code == 4 == scraper.EXIT_CHEAP_UNDELIVERED
    assert len(queries) == 25 * 2
    assert len(sends) == 2
    assert _dates_in_message(sends[0]) == dates[:20]
    assert _dates_in_message(sends[1]) == dates[20:]
    assert set(state.get('notified', {})) == {scraper.dedup_key(d) for d in dates[:20]}
    assert '通知送達統計：已送達 20 件 / 未送達 5 件' in out[0]


def test_main_exit_oversized_only_is_4_and_never_sends():
    # b：單筆超限（FROM_CITY 4000 字使連結/標頭超限）→ 不呼叫送出、exit 4、不標記
    code, sends, queries, state = _main_exit_case(
        (True, 3999.0, None), True, from_city='A' * 4000)
    assert code == 4
    assert sends == []
    assert len(queries) == 2
    assert not any(k.endswith(FUTURE) for k in state.get('notified', {}))


def test_main_exit_no_new_items_code_0_no_send():
    # c：種入同航線/日期/價格的已通知狀態 → 無新項目，exit 0 且不送出
    code, sends, queries, state = _main_exit_case(
        (True, 3999.0, None), True,
        seed_notified={scraper.dedup_key(FUTURE): 3999.0})
    assert code == 0
    assert sends == []
    assert len(queries) == 2


def test_main_exit_partial_day_failures_code_0():
    # d：一日全部來源失敗、另一日成功但無票 → 非全滅（有成功請求），exit 0、不送警告
    def _query(date, rt):
        if date.strftime('%Y-%m-%d') == FUTURE:
            return (False, None, 'boom')
        return (True, None, None)

    code, sends, queries, state = _main_exit_case(
        _query, True, start_date=FUTURE, end_date=FUTURE2)
    assert code == 0
    assert sends == []
    assert len(queries) == 4


def test_main_exit_total_failure_alert_sent_save_failed_still_2():
    # e：全滅告警已送達但 save_state 回 False → 仍 exit 2（僅冷卻未落盤）
    code, sends, queries, state = _main_exit_case(
        (False, None, 'boom'), True, save_result=False)
    assert code == 2
    assert len(sends) == 1


def test_main_exit_total_failure_send_raises_maps_to_3():
    # 全滅告警 send 拋例外 → 吞下視為未送出，exit 3（不得逸出）
    code, sends, queries, state = _main_exit_case(
        (False, None, 'boom'), [RuntimeError('boom secretmarker')])
    assert code == 3
    assert len(sends) == 1


def test_main_exit_lock_oserror_stops_without_queries_sends_or_state_writes():
    # f：try_acquire_lock 拋 OSError → fail-closed 停止（exit 6），不查詢、不通知、不寫狀態
    seeded = {'notified': {f'SPK->TPE|{FUTURE}': 3999.0}, 'last_failure_alert': 1_700_000_000.0}
    snapshot = []
    code, sends, queries, state = _main_exit_case(
        [(True, 9999.0, None), (True, 9999.0, None)], True, lock_oserror=True,
        seed_state=seeded, state_snapshot_out=snapshot)
    assert code == scraper.EXIT_LOCK_ERROR == 6
    assert queries == []
    assert sends == []
    assert state == seeded
    assert len(snapshot) == 1
    assert snapshot[0]['initial_exists'] is True
    assert snapshot[0]['exists'] is True
    assert snapshot[0]['raw'] == snapshot[0]['initial_raw']

    snapshot = []
    code, sends, queries, state = _main_exit_case(
        [(True, 9999.0, None), (True, 9999.0, None)], True, lock_oserror=True,
        state_snapshot_out=snapshot)
    assert code == scraper.EXIT_LOCK_ERROR == 6
    assert queries == []
    assert sends == []
    assert state == {}
    assert len(snapshot) == 1
    assert snapshot[0]['initial_exists'] is False
    assert snapshot[0]['exists'] is False
    assert snapshot[0]['raw'] is None


def test_main_clipping_guard_62_days_after_clip_allowed():
    # g：START 100 天前、END 今天+61 → 裁切至今天後恰 62 天，queries 照常執行、exit 0
    env_backup = os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
    try:
        for _attempt in range(2):
            setup_date = datetime.now().date()
            start = (setup_date - timedelta(days=100)).strftime('%Y-%m-%d')
            end = (setup_date + timedelta(days=61)).strftime('%Y-%m-%d')
            code, sends, queries, state = _main_exit_case(
                (True, 9999.0, None), True, start_date=start, end_date=end)
            if datetime.now().date() == setup_date:  # 跨午夜時以新快照重試，避免恰 62 天斷言過期
                break
        assert code == 0, code
        assert sends == []
        assert len(queries) == 62 * 2
    finally:
        if env_backup is not None:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_backup


def test_main_clipping_guard_63_days_after_clip_refused_pre_query():
    # g：START 100 天前、END 今天+62 → 裁切後 63 天 >62 上限，pre-query 拒絕 exit 1（回 ([], 1) 非 SystemExit）
    env_backup = os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    queries = []
    scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
    scraper.STATE_FILE = os.path.join(tempfile.mkdtemp(), 'state.json')
    try:
        for _attempt in range(2):
            setup_date = datetime.now().date()
            start = (setup_date - timedelta(days=100)).strftime('%Y-%m-%d')
            end = (setup_date + timedelta(days=62)).strftime('%Y-%m-%d')
            queries.clear()
            with contextlib.redirect_stdout(io.StringIO()):
                _found, code = scraper.run_scraper(start, end)
            if datetime.now().date() == setup_date:  # 跨午夜時以新快照重試，避免裁切後天數變動
                break
        assert code == 1 == scraper.EXIT_CONFIG_ERROR
        assert _found == []
        assert queries == []
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        if env_backup is not None:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_backup


def test_main_total_failure_cooldown_exact_boundary_sends():
    # i：elapsed 恰 == 冷卻秒數 → 送出（>=）；僅差 1 秒未到期 → 抑制（exit 仍 2）
    fixed = 1_700_000_000.0
    cooldown = scraper.FAILURE_ALERT_COOLDOWN_SECONDS
    code, sends, queries, state = _main_exit_case(
        (False, None, 'boom'), True,
        seed_state={'last_failure_alert': fixed - cooldown}, fixed_time=fixed)
    assert code == 2
    assert len(sends) == 1
    assert state.get('last_failure_alert') == fixed
    code, sends, queries, state = _main_exit_case(
        (False, None, 'boom'), True,
        seed_state={'last_failure_alert': fixed - cooldown + 1}, fixed_time=fixed)
    assert code == 2
    assert sends == []


def test_main_exit_lock_contended_is_5_and_queries_nothing():
    import state_util
    if state_util.fcntl is None:
        if os.environ.get('PYTEST_CURRENT_TEST'):
            import pytest
            pytest.skip('無 fcntl（不支援 flock）平台退化為無互斥，略過需真實 flock 的 busy 斷言')
        return
    real_state = scraper.STATE_FILE
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    queries, sends = [], []
    holder_fd = None
    try:
        scraper.STATE_FILE = state_path
        fake_config.START_DATE = FUTURE
        fake_config.END_DATE = FUTURE
        scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
        with open(state_path, 'wb') as f:
            f.write(b'{"partial_failure_streak": 2, "sentinel": "keep"}\n')
        with open(state_path, 'rb') as f:
            _seed_bytes = f.read()
        holder_fd = state_util.try_acquire_lock(state_path)
        assert holder_fd is not None
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = scraper.main()
        assert code == 5
        assert queries == [] and sends == []
        with open(state_path, 'rb') as f:
            assert f.read() == _seed_bytes
        assert '跳過' in buf.getvalue()
    finally:
        if holder_fd is not None:
            try:
                os.close(holder_fd)
            except OSError:
                pass
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        shutil.rmtree(tmpdir, ignore_errors=True)


def _date_range_strs(n_days):
    start = datetime.now() + timedelta(days=30)
    end = start + timedelta(days=n_days - 1)
    return start.strftime('%Y-%m-%d'), end.strftime('%Y-%m-%d')


def _run_range_expecting_refusal(n_days, env_value, resource_types=None):
    real_query = scraper.query_one_resource
    real_rt = fake_config.RESOURCE_TYPES
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    env_backup = os.environ.get('EZTRAVEL_ALLOW_LONG_RANGE')
    calls = []
    try:
        scraper.query_one_resource = lambda date, rt: (calls.append((date, rt)), (True, 9999.0, None))[1]
        scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
        sources = _override_settings(RESOURCE_TYPES=tuple(resource_types)) if resource_types is not None else contextlib.nullcontext()
        if env_value is None:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        else:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_value
        start, end = _date_range_strs(n_days)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), sources:
            result = scraper.run_scraper(start, end)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)
        fake_config.RESOURCE_TYPES = real_rt
        if env_backup is None:
            os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
        else:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_backup
    return buf.getvalue(), calls


def test_date_range_exactly_62_days_allowed():
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    env_backup = os.environ.pop('EZTRAVEL_ALLOW_LONG_RANGE', None)
    tmpdir = tempfile.mkdtemp()
    calls = []
    scraper.query_one_resource = lambda date, rt: (calls.append((date, rt)), (True, 9999.0, None))[1]
    scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
    fake_config.REQUEST_DELAY_SECONDS = 0  # N3：本測不驗延遲值，歸零避免 62 天 × 地板 sleep
    start, end = _date_range_strs(62)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result, _code = scraper.run_scraper(start, end)
        assert result == []
        assert len(calls) == 62 * len(fake_config.RESOURCE_TYPES)
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        if env_backup is not None:
            os.environ['EZTRAVEL_ALLOW_LONG_RANGE'] = env_backup


def test_date_range_63_days_and_env_zero_refused():
    out, calls = _run_range_expecting_refusal(63, None)
    assert '62' in out and calls == []
    out, calls = _run_range_expecting_refusal(63, '0')
    assert '62' in out and calls == []


def test_request_budget_over_800_refused_pre_query():
    out, calls = _run_range_expecting_refusal(62, None, resource_types=[f'Rt{i}' for i in range(14)])
    assert '800' in out and calls == []
    out, calls = _run_range_expecting_refusal(400, '1', resource_types=['Ct', 'EzTravel', 'HK'])
    assert '800' in out and calls == []


class _BadStrValue:
    """str() 拋 RuntimeError 的 config 值（Phase 3 通道隔離測試用）。"""

    def __str__(self):
        raise RuntimeError('config str boom')


class _FakeSMTPOk:
    instances = []

    def __init__(self, *a, **k):
        self.sent = 0
        self.sent_to_addrs = []
        _FakeSMTPOk.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return None

    def starttls(self, *a, **k):
        return None

    def login(self, *a, **k):
        return None

    def send_message(self, msg, to_addrs=None, *a, **k):
        self.sent += 1
        self.sent_to_addrs.append(to_addrs)
        return {}

    def quit(self):
        return None

    def close(self):
        return None


def test_send_notification_badstr_config_isolated_per_channel():
    # Phase 3 A：任一管道的設定值 str() 拋例外不得逸出或阻斷其他管道
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib
    calls = []

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        calls.append(url)
        return R()

    def set_valid_all():
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = 'sender@gmail.com'
        cfg.GMAIL_PASSWORD = 'fake_app_password_value_123456'
        cfg.TO_EMAIL = 'receiver12345@example.com'
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'

    try:
        scraper.requests.post = fake_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=_FakeSMTPOk)

        set_valid_all()
        cfg.LINE_CHANNEL_ACCESS_TOKEN = _BadStrValue()
        calls.clear(); _FakeSMTPOk.instances.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')  # 不得拋出
        assert result is True
        assert '設定值轉型失敗' in buf.getvalue() and 'RuntimeError' in buf.getvalue()
        assert not any('api.line.me' in u for u in calls)
        assert any('api.telegram.org' in u for u in calls)
        assert len(_FakeSMTPOk.instances) == 1 and _FakeSMTPOk.instances[0].sent == 1

        set_valid_all()
        cfg.GMAIL_PASSWORD = _BadStrValue()
        calls.clear(); _FakeSMTPOk.instances.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')
        assert result is True
        assert '設定值轉型失敗' in buf.getvalue() and 'RuntimeError' in buf.getvalue()
        assert any('api.line.me' in u for u in calls)
        assert any('api.telegram.org' in u for u in calls)
        assert _FakeSMTPOk.instances == []

        set_valid_all()
        cfg.TELEGRAM_BOT_TOKEN = _BadStrValue()
        calls.clear(); _FakeSMTPOk.instances.clear()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')
        assert result is True
        assert '設定值轉型失敗' in buf.getvalue() and 'RuntimeError' in buf.getvalue()
        assert any('api.line.me' in u for u in calls)
        assert not any('api.telegram.org' in u for u in calls)
        assert len(_FakeSMTPOk.instances) == 1 and _FakeSMTPOk.instances[0].sent == 1
    finally:
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib
        _restore_config_values(saved)


def test_sanitize_userinfo_variants_masked():
    # Phase 3 D1：標準／@ 在密碼內（last-@）／僅 token／//相對／裸露 五種皆遮，host 與 path 保留
    cases = [
        ('http://user:passw0rd@127.0.0.1:1/x', 'http://***@127.0.0.1:1/x'),
        ('https://user:p@ssw0rd@host.example/path', 'https://***@host.example/path'),
        ('https://tokonly123@host.example/path', 'https://***@host.example/path'),
        ('//user:passw0rd@host.example/path', '//***@host.example/path'),
        ('creds user:passw0rd@host.example/path end', '***@host.example/path'),
    ]
    for leaked, expected_fragment in cases:
        out = scraper.sanitize(leaked)
        assert expected_fragment in out, (leaked, out)
        assert 'passw0rd' not in out and 'tokonly123' not in out, (leaked, out)


def test_sanitize_basic_and_bearer_semicolon_masked():
    # Phase 3 D2：Basic 遮蔽；Bearer 值以 \S+ 遮到空白（含 ; 尾段）
    out = scraper.sanitize('Authorization: Basic dXNlcjpwYXNzd29yZA== tail')
    assert 'dXNlcjpwYXNzd29yZA==' not in out
    assert 'Basic ***' in out
    out2 = scraper.sanitize('Bearer abcDEF123;tailSECRET999 end')
    assert 'abcDEF123' not in out2 and 'tailSECRET999' not in out2
    assert ';tailSECRET999' not in out2 and 'Bearer ***' in out2
    out3 = scraper.sanitize('note "longbaretokentext12345" end')
    assert 'longbaretokentext12345' not in out3 and '"***"' in out3


def test_sanitize_quote_plus_and_safe_slash_forms_masked():
    # Phase 3 D3：quote_plus 與 quote(safe='/') 形式（含雙重編碼）皆遮
    import urllib.parse
    secret = 'my secret/pass phrase SECRET999'
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = secret
        forms = [
            urllib.parse.quote_plus(secret),
            urllib.parse.quote(secret, safe='/'),
            urllib.parse.quote_plus(urllib.parse.quote_plus(secret)),
        ]
        for form in forms:
            assert form != secret
            out = scraper.sanitize(f'leaked {form} end')
            assert form not in out, form
            assert 'SECRET999' not in out, form
    finally:
        _restore_config_values(saved)


def test_sanitize_nfd_unicode_secret_masked():
    # Phase 3 D4：NFC 正規化後，NFD 形式的 unicode 機密亦能精確遮蔽（雙向）
    import unicodedata
    secret = 'caf\u00e9SECRETvalue123'
    nfd = unicodedata.normalize('NFD', secret)
    assert nfd != secret
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = secret
        out = scraper.sanitize(f'leaked {nfd} end')
        assert secret not in out and nfd not in out and 'SECRETvalue123' not in out
        fake_config.TELEGRAM_BOT_TOKEN = nfd
        out2 = scraper.sanitize(f'leaked {secret} end')
        assert secret not in out2 and nfd not in out2 and 'SECRETvalue123' not in out2
    finally:
        _restore_config_values(saved)


def test_sanitize_control_split_secret_masked():
    # Phase 3 D5：NUL／SOH／NBSP 切開的完整 token，先清除切字後重組遮蔽
    secret = 'SPLITSECRETvalue123456'
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    try:
        fake_config.TELEGRAM_BOT_TOKEN = secret
        for ch in ('\x00', '\x01', '\u00a0'):
            out = scraper.sanitize(f'leaked {secret[:9]}{ch}{secret[9:]} end')
            assert secret not in out, repr(ch)
            assert secret[:9] not in out and secret[9:] not in out, repr(ch)
            assert '***' in out, repr(ch)
    finally:
        _restore_config_values(saved)


def test_sanitize_kv_semicolon_value_fully_masked_broken_config():
    # Phase 3 D6：未加引號值以 [^\s] 遮蔽，; 之後段落一併遮掉
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        out = sanitize_util.sanitize('PASSWORD=abc;def')
        assert 'abc;def' not in out
        assert 'def' not in out
        assert '***' in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_truncated_timing_bounded_kv():
    # Phase 3 D6：鍵名前綴/後綴有界 + 無提示詞跳過 KV，兩種高回溯 payload 皆須 <0.5s
    import time
    import sanitize_util
    for payload in ('TOKENT' * 1450, '2026-01-01' * 870):
        start = time.monotonic()
        out = sanitize_util.sanitize_truncated(payload, 5000)
        elapsed = time.monotonic() - start
        assert elapsed < 0.5, (payload[:12], elapsed)
        assert len(out) <= 5000


def test_config_permission_warning_helper():
    # Phase 3 C：0644 → 警告（含 octal 與 chmod 600、僅 basename）；0600 與 fake config → None
    import sanitize_util
    from unittest.mock import patch
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'config.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('X = 1\n')
    os.chmod(path, 0o644)
    fake_spec = types.SimpleNamespace(origin=path)
    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    try:
        # 新契約：find_spec fallback 僅在無 in-memory 模組或已記錄真實來源模組時使用
        sys.modules.pop('config', None)
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            warn = sanitize_util.config_permission_warning()
        assert warn is not None
        assert '0o644' in warn and 'chmod 600' in warn and 'config.py' in warn
        assert tmp not in warn  # 不洩漏絕對路徑
        os.chmod(path, 0o600)
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            assert sanitize_util.config_permission_warning() is None
    finally:
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        shutil.rmtree(tmp, ignore_errors=True)
    # 套件內的 fake config（無真實檔案）→ None
    assert sanitize_util.config_permission_warning() is None


def test_config_permission_blocked_helper():
    # B4：共有邏輯——0644 → (True, 警告) 且警告與 config_permission_warning() 同字串（不漂移）；
    # 0600 → (False, None)；fake config（無真實檔案路徑）→ (False, None) 放行
    import sanitize_util
    from unittest.mock import patch
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'config.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('X = 1\n')
    os.chmod(path, 0o644)
    fake_spec = types.SimpleNamespace(origin=path)
    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    try:
        # 新契約：find_spec fallback 僅在無 in-memory 模組或已記錄真實來源模組時使用
        sys.modules.pop('config', None)
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            blocked, warn = sanitize_util.config_permission_blocked()
            assert blocked is True
            assert warn == sanitize_util.config_permission_warning()
            assert '0o644' in warn and 'chmod 600' in warn and 'config.py' in warn
            assert tmp not in warn
        os.chmod(path, 0o600)
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            assert sanitize_util.config_permission_blocked() == (False, None)
    finally:
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        shutil.rmtree(tmp, ignore_errors=True)
    # 套件內的 fake config（無真實檔案路徑）→ 放行
    assert sanitize_util.config_permission_blocked() == (False, None)


def test_config_permission_module_file_origin_priority_and_stat_fail_blocked():
    # 解析順序：_module_origin(sys.modules['config'])（__file__ 優先於
    # __spec__.origin，與 _module_origin 既有順序一致）→ 已記錄 _config_origin
    # （僅配對模組身分相符時）→ find_spec('config') fallback。
    # 1. __file__ 指向 0644 暫存檔但 __spec__ 為 None → 阻斷（舊實作只查
    #    find_spec，__spec__ 為 None 時會放行）；
    # 2. __file__ 與 spec origin 不一致 → 以 __file__ 為準（0644 vs 0600 阻斷、
    #    反向 0600 vs 0644 放行）；
    # 3. origin 已知卻 stat 失敗（檔案不存在）→ 回 blocked(True)；
    # 4. 模組 __getattr__ 拋 SystemExit → fail-closed 阻斷、不逸出不洩漏；
    #    拋 KeyboardInterrupt → 向上拋。
    # 既有 patch find_spec 測試（上方 warning/blocked helper、各發送阻斷測試）
    # 的 fake module 無 __file__ 且無配對 _config_origin，故仍走 fallback
    # find_spec，patch 方式無需更動。
    import sanitize_util
    from unittest.mock import patch
    tmp = tempfile.mkdtemp()
    loose_path = os.path.join(tmp, 'config.py')
    strict_path = os.path.join(tmp, 'strict-config.py')
    missing_path = os.path.join(tmp, 'missing-config.py')
    for p in (loose_path, strict_path):
        with open(p, 'w', encoding='utf-8') as f:
            f.write('X = 1\n')
    os.chmod(loose_path, 0o644)
    os.chmod(strict_path, 0o600)
    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    module = types.ModuleType('config')
    try:
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None
        sys.modules['config'] = module
        # 1. __file__ 0644、__spec__ None → 阻斷；find_spec 不應被呼叫（origin 已命中）
        module.__file__ = loose_path
        module.__spec__ = None
        with patch('sanitize_util.importlib.util.find_spec',
                   side_effect=AssertionError('module origin 已命中時不應查 find_spec')):
            blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True
        assert warn == sanitize_util.config_permission_warning()
        assert '0o644' in warn and 'chmod 600' in warn and 'config.py' in warn
        assert tmp not in warn
        # 2a. __file__ 0644 vs spec origin 0600 不一致 → __file__ 為準，阻斷
        module.__spec__ = types.SimpleNamespace(origin=strict_path)
        blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True and '0o644' in warn, (blocked, warn)
        # 2b. 反向：__file__ 0600 vs spec origin 0644 → __file__ 為準，放行
        module.__file__ = strict_path
        module.__spec__ = types.SimpleNamespace(origin=loose_path)
        assert sanitize_util.config_permission_blocked() == (False, None)
        # 已記錄來源：模組無 __file__/__spec__，但身分與 _config_origin 配對 → 以記錄來源為準阻斷
        try:
            del module.__file__
        except AttributeError:
            pass
        module.__spec__ = None
        sanitize_util._config_origin = loose_path
        sanitize_util._config_origin_module = module
        with patch('sanitize_util.importlib.util.find_spec',
                   side_effect=AssertionError('_config_origin 已命中時不應查 find_spec')):
            blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True and '0o644' in warn, (blocked, warn)
        # 3. __file__ 指向不存在路徑（origin 已知、stat 失敗）→ fail-closed 阻斷、警告不含絕對路徑
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None
        module.__file__ = missing_path
        blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True
        assert '無法確認權限' in warn and 'chmod 600' in warn and 'missing-config.py' in warn
        assert tmp not in warn
        # 4. 模組 __getattr__ 拋 SystemExit → fail-closed 阻斷（不逸出、不洩漏
        #    exit code／路徑）；拋 KeyboardInterrupt → 向上拋（不得被吞沒）
        class ExitModule(types.ModuleType):
            def __getattr__(self, name):
                raise SystemExit('EXIT_SECRET_VALUE_123')

        class KiModule(types.ModuleType):
            def __getattr__(self, name):
                raise KeyboardInterrupt

        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None
        sys.modules['config'] = ExitModule('config')
        blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True
        assert warn == sanitize_util.config_permission_warning()
        assert '無法確認權限' in warn and 'chmod 600' in warn and 'config.py' in warn
        assert tmp not in warn and 'EXIT_SECRET_VALUE_123' not in warn
        sys.modules['config'] = KiModule('config')
        try:
            sanitize_util.config_permission_blocked()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('KeyboardInterrupt 應向上拋，不得被權限檢查吞沒')
    finally:
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        shutil.rmtree(tmp, ignore_errors=True)


def test_config_permission_blocked_stat_systemexit_fail_closed():
    # stat/basename 路徑拋 SystemExit → fail-closed 阻斷（固定警告、不洩漏路徑/例外）；KeyboardInterrupt 向上拋
    import sanitize_util
    from unittest.mock import patch
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'config.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('X = 1\n')
    os.chmod(path, 0o600)
    fake_spec = types.SimpleNamespace(origin=path)
    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    try:
        sys.modules.pop('config', None)
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None

        def boom_stat(*a, **k):
            raise SystemExit('boom-secret')

        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec), \
             patch('sanitize_util.os.stat', side_effect=boom_stat):
            blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True
        assert warn == "警告：config.py 無法確認權限，含機密設定，請執行 chmod 600 config.py 僅供擁有者讀寫"
        assert 'boom-secret' not in warn
        assert tmp not in warn
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec), \
             patch('sanitize_util.os.stat', side_effect=boom_stat):
            warn2 = sanitize_util.config_permission_warning()
        assert warn2 == warn
        assert 'boom-secret' not in warn2
        assert tmp not in warn2

        def ki_stat(*a, **k):
            raise KeyboardInterrupt

        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec), \
             patch('sanitize_util.os.stat', side_effect=ki_stat):
            try:
                sanitize_util.config_permission_blocked()
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('KeyboardInterrupt 應向上拋，不得被權限檢查吞沒')
    finally:
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        shutil.rmtree(tmp, ignore_errors=True)


def test_config_permission_blocked_find_spec_systemexit_and_errors_fail_closed():
    # find_spec fallback 路徑（無 in-memory 模組）拋 SystemExit/未預期例外 → fail-closed 阻斷；KeyboardInterrupt 向上拋
    import sanitize_util
    from unittest.mock import patch
    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    try:
        sys.modules.pop('config', None)
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None

        with patch('sanitize_util.importlib.util.find_spec', side_effect=SystemExit('boom')):
            blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True
        assert warn == "警告：config.py 無法確認權限，含機密設定，請執行 chmod 600 config.py 僅供擁有者讀寫"
        assert 'boom' not in warn

        with patch('sanitize_util.importlib.util.find_spec', side_effect=RuntimeError('boom')):
            blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True
        assert warn == "警告：config.py 無法確認權限，含機密設定，請執行 chmod 600 config.py 僅供擁有者讀寫"
        assert 'boom' not in warn

        with patch('sanitize_util.importlib.util.find_spec', side_effect=KeyboardInterrupt):
            try:
                sanitize_util.config_permission_blocked()
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError('KeyboardInterrupt 應向上拋，不得被權限檢查吞沒')
    finally:
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module


def test_config_permission_blocked_fake_module_does_not_use_unrelated_find_spec():
    # 假/未辨識 in-memory config 模組（無真實檔案路徑、非已記錄來源模組）→ 明確測試路徑放行，
    # 不得查 find_spec 綁到不相關磁碟 config.py。反向：無模組時才查 find_spec，0644 檔案要被阻斷。
    import sanitize_util
    from unittest.mock import patch
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'config.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('X = 1\n')
    os.chmod(path, 0o644)
    fake_spec = types.SimpleNamespace(origin=path)
    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    try:
        fake_mod = types.ModuleType('config')  # no __file__, no __spec__
        sys.modules['config'] = fake_mod
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None
        with patch('sanitize_util.importlib.util.find_spec',
                   side_effect=AssertionError('fake module 不應查 find_spec')):
            assert sanitize_util.config_permission_blocked() == (False, None)

        # 反向：無 in-memory 模組時，find_spec 應被 consulted，0644 檔案要被阻斷
        sys.modules.pop('config', None)
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec) as p:
            blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True
        assert '0o644' in warn and 'chmod 600' in warn
        assert tmp not in warn
        assert p.called
    finally:
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        shutil.rmtree(tmp, ignore_errors=True)



def test_config_permission_blocked_on_module_origin_resolution_error():
    # P2-2：來源解析拋出普通 Exception 時必須 fail-closed 阻斷，不得當成 clean no-origin 放行。
    import sanitize_util

    class _BadConfig:
        @property
        def __file__(self):
            raise RuntimeError('origin boom secret=/etc/passwd')

    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    try:
        sys.modules['config'] = _BadConfig()
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = None
        blocked, warn = sanitize_util.config_permission_blocked()
        assert blocked is True
        assert warn == "警告：config.py 無法確認權限，含機密設定，請執行 chmod 600 config.py 僅供擁有者讀寫"
        assert 'RuntimeError' not in warn
        assert 'secret=' not in warn
        assert '/etc/passwd' not in warn
        assert sanitize_util.config_permission_warning() == warn
    finally:
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module

def test_send_notification_blocked_when_config_permission_0644():
    # B4 fail-closed：真實暫存 config 檔 chmod 0644 → send_notification_text 回 False、
    # LINE/Email/Telegram 三管道零呼叫、阻斷訊息只印一次；chmod 0600 → 正常送出（查詢照常、只阻發送）
    import sanitize_util
    from unittest.mock import patch
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib
    post_calls = []
    smtp_instances = []
    widen_paths = {}  # 中途變寬模擬：{'line': path}／{'smtp': path} 時在該管道送出期間 chmod 0644

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        post_calls.append((url, k))
        if widen_paths.get('line') and 'api.line.me' in url:
            os.chmod(widen_paths['line'], 0o644)
        return R()

    class FakeSMTP:
        def __init__(self, *a, **k):
            smtp_instances.append(self)
            self.sent = 0

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def starttls(self, *a, **k):
            return None

        def login(self, *a, **k):
            return None

        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent += 1
            if widen_paths.get('smtp'):
                os.chmod(widen_paths['smtp'], 0o644)
            return {}

        def quit(self):
            return None

        def close(self):
            return None

    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'config.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('X = 1\n')
    os.chmod(path, 0o644)
    fake_spec = types.SimpleNamespace(origin=path)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    try:
        # 使現行 fake config 模組被視為「已記錄的真實來源模組」但無可解析 origin，
        # 以便走 find_spec fallback（新契約：僅無模組或已記錄真實來源模組時才查 find_spec）。
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = sys.modules.get('config')
        # 三管道皆設為可送出值：閘門失效必然會嘗試 post/SMTP
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = 'sender@gmail.com'
        cfg.GMAIL_PASSWORD = 'fake_app_password_value_123456'
        cfg.TO_EMAIL = 'receiver12345@example.com'
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = fake_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text('測試')
        assert result is False
        assert post_calls == [] and smtp_instances == []
        out = buf.getvalue()
        assert '阻斷' in out and 'chmod 600' in out and '查詢照常' in out, out
        assert out.count('chmod 600') == 1 and out.count('權限過於寬鬆') == 1, out
        # 權限閘門已警告時，不得再印出誤導性的通用「通知設定已失效」訊息
        assert '通知設定已失效' not in out, out
        # 首查阻斷時也不得印出誤導性的「通知設定無法使用」首查通用訊息
        assert '通知設定無法使用' not in out, out
        # chmod 0600 → 放行，三管道正常送出
        os.chmod(path, 0o600)
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                result2 = scraper.send_notification_text('測試')
        assert result2 is True
        assert len(post_calls) == 2 and len(smtp_instances) == 1 and smtp_instances[0].sent == 1
        assert '阻斷' not in buf2.getvalue()
        # 中途變寬（LINE 送出期間 chmod 0644）：Email/Telegram 阻斷、已送 LINE 回 True、警告只印一次
        post_calls.clear()
        smtp_instances.clear()
        widen_paths['line'] = path
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            buf3 = io.StringIO()
            with contextlib.redirect_stdout(buf3):
                result3 = scraper.send_notification_text('測試')
        widen_paths.clear()
        assert result3 is True
        assert len(post_calls) == 1 and 'api.line.me' in post_calls[0][0] and smtp_instances == [], post_calls
        out3 = buf3.getvalue()
        assert '阻斷剩餘通知管道' in out3 and out3.count('chmod 600') == 1, out3
        assert '通知設定已失效' not in out3, out3
        # 中途變寬（Email 送出期間 chmod 0644）：Telegram 阻斷、LINE+Email 已送回 True、警告只印一次
        os.chmod(path, 0o600)
        post_calls.clear()
        smtp_instances.clear()
        widen_paths['smtp'] = path
        with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
            buf4 = io.StringIO()
            with contextlib.redirect_stdout(buf4):
                result4 = scraper.send_notification_text('測試')
        widen_paths.clear()
        assert result4 is True
        assert len(post_calls) == 1 and 'api.line.me' in post_calls[0][0], post_calls  # 僅 LINE，Telegram 未送
        assert len(smtp_instances) == 1 and smtp_instances[0].sent == 1
        out4 = buf4.getvalue()
        assert '阻斷剩餘通知管道' in out4 and out4.count('chmod 600') == 1, out4
        assert '通知設定已失效' not in out4, out4
    finally:
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib
        _restore_config_values(saved)
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        shutil.rmtree(tmp, ignore_errors=True)


def test_send_notification_warn_emit_failure_falls_back_to_generic_message():
    # Phase 4b FIX 2（scraper 鏡像）：權限阻斷警告印出失敗（builtins.print 對含
    # chmod 警告的一行拋 RuntimeError，其餘委派原 print）時，_perm_blocked 維持
    # False → adapter 通用「通知設定無法使用」作為後備訊號浮現；零 POST、不逸出
    import builtins
    import sanitize_util
    from unittest.mock import patch
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    real_print = builtins.print
    post_calls = []

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(*a, **k):
        post_calls.append((a, k))
        return R()

    def fake_print(*a, **k):
        _text = ' '.join(str(x) for x in a)
        if 'chmod 600' in _text and '阻斷' in _text:
            raise RuntimeError('print-boom-secret')
        return real_print(*a, **k)

    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, 'config.py')
    with open(path, 'w', encoding='utf-8') as f:
        f.write('X = 1\n')
    os.chmod(path, 0o644)
    fake_spec = types.SimpleNamespace(origin=path)
    saved_origin = sanitize_util._config_origin
    saved_origin_module = sanitize_util._config_origin_module
    try:
        sanitize_util._config_origin = None
        sanitize_util._config_origin_module = sys.modules.get('config')
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = ''
        cfg.GMAIL_PASSWORD = ''
        cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = fake_post
        builtins.print = fake_print
        try:
            with patch('sanitize_util.importlib.util.find_spec', return_value=fake_spec):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    result = scraper.send_notification_text('測試')
        finally:
            builtins.print = real_print
        out = buf.getvalue()
        assert result is False
        assert post_calls == [], post_calls
        assert '通知設定無法使用' in out, out
        assert 'print-boom-secret' not in out, out
    finally:
        builtins.print = real_print
        scraper.requests.post = real_post
        _restore_config_values(saved)
        sanitize_util._config_origin = saved_origin
        sanitize_util._config_origin_module = saved_origin_module
        shutil.rmtree(tmp, ignore_errors=True)


def test_send_notification_gate_first_warn_emit_failure_falls_back_to_generic_message():
    # Phase 4c（scraper 鏡像）：權限在 provider 與 gate 之間才失效（首呼 unblocked、
    # 之後 blocked）且警告印出失敗（builtins.print 對含 chmod 警告的一行拋
    # RuntimeError，其餘委派原 print）：gate 的 _warn_blocked 拋出使 LINE 管道失敗，
    # 下個 provider 重試 _warn_blocked 再拋出 → _call_provider 吞下，中途通用
    # 「通知設定已失效」在事後印出迴圈浮現（_perm_blocked 維持 False）。零 POST
    import builtins
    from unittest.mock import patch
    cfg = types.SimpleNamespace(
        LINE_CHANNEL_ACCESS_TOKEN='FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef',
        LINE_USER_ID='U' + '0' * 32,
        GMAIL_USER='',
        GMAIL_PASSWORD='',
        TO_EMAIL='',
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

    real_print = builtins.print
    post_calls = []

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(*a, **k):
        post_calls.append((a, k))
        return R()

    def fake_print(*a, **k):
        _text = ' '.join(str(x) for x in a)
        if 'chmod 600' in _text and '阻斷' in _text:
            raise RuntimeError('print-boom-secret')
        return real_print(*a, **k)

    try:
        builtins.print = fake_print
        try:
            with patch.object(scraper, 'get_config', return_value=cfg), \
                 patch.object(scraper, 'config_version', return_value=None), \
                 patch.object(scraper, 'config_permission_blocked', side_effect=fake_perm), \
                 patch.object(scraper.requests, 'post', side_effect=fake_post):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    result = scraper.send_notification_text('測試')
        finally:
            builtins.print = real_print
        out = buf.getvalue()
        assert result is False
        assert post_calls == [], post_calls
        assert '通知設定已失效' in out, out
        assert 'chmod 600' not in out, out
        assert 'print-boom-secret' not in out, out
    finally:
        builtins.print = real_print


def test_sanitize_systemexit_str_masked_keyboardinterrupt_propagates():
    # B4/F11：__str__ 拋 SystemExit → sanitize／sanitize_truncated 回遮蔽失敗字串、不拋出終止行程；
    # KeyboardInterrupt 對照組仍向上拋（不得被誤吞）
    import sanitize_util

    class ExitStr:
        def __str__(self):
            raise SystemExit(3)

    assert sanitize_util.sanitize(ExitStr()) == '***（脫敏失敗）'
    assert sanitize_util.sanitize_truncated(ExitStr(), 100) == '***（脫敏失敗）'

    class KiStr:
        def __str__(self):
            raise KeyboardInterrupt

    for call in (lambda: sanitize_util.sanitize(KiStr()),
                 lambda: sanitize_util.sanitize_truncated(KiStr(), 100)):
        try:
            call()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('KeyboardInterrupt 應向上拋，不得被脫敏吞沒')


def test_config_systemexit_load_and_reload_fail_safe_subprocess():
    # B4/F11：暫存 config 頂層 sys.exit(3)——初始載入（_load_config 快照）與熱重載（atomic reload）
    # 皆視為載入失敗：get_config 回 None、行程不結束、sanitize 回遮蔽字串不拋；舊模組未被污染；
    # 對照 KeyboardInterrupt 仍向上拋
    tmp = tempfile.mkdtemp()
    token_a = 'TOKEN_A_1111111111'
    token_b = 'TOKEN_B_2222222222'
    assert len(token_a) == len(token_b)

    def cfg_valid(token):
        return (
            f"LINE_CHANNEL_ACCESS_TOKEN = {token!r}\n"
            f"LINE_USER_ID = {'U' + '0' * 32!r}\n"
            "TELEGRAM_BOT_TOKEN = ''\nTELEGRAM_CHAT_ID = ''\n"
            "START_DATE = '2027-01-01'\nEND_DATE = '2027-01-02'\nTARGET_PRICE = 4000\n"
        )

    cfg_exit_b = (
        f"LINE_CHANNEL_ACCESS_TOKEN = {token_b!r}\n"
        "import sys\nsys.exit(3)\n"
    )
    cfg_ki = "raise KeyboardInterrupt\n"
    with open(os.path.join(tmp, 'config.py'), 'w', encoding='utf-8') as f:
        f.write(cfg_exit_b)
    script = r"""
import os
import sys
import sanitize_util

cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'config.py')

def set_time(ns_value):
    os.utime(cfg_path, ns=(ns_value, ns_value))

# 階段 0：初始載入（config 不在 sys.modules）頂層 sys.exit(3) → 回 None，行程存活、sanitize 遮蔽不拋
assert sanitize_util.get_config() is None
print('LOAD_EXIT_NONE')
out = sanitize_util.sanitize('GMAIL_PASSWORD=' + __TOKEN_B__)
print('LOAD_SANITIZED', out)
assert __TOKEN_B__ not in out and '***' in out

# 階段 1：有效 A（新鍵）→ 載入成功
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__CFG_A__)
set_time(1700000000500000000)
cfg_a = sanitize_util.get_config()
assert cfg_a is not None and cfg_a.LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A__, cfg_a
print('A_OK', cfg_a.LINE_CHANNEL_ACCESS_TOKEN)
# A 有效時先 sanitize 一次：_config_for_sanitize 成功路徑會記住最後可用模組 A（供後續失效退回精確遮蔽）
out_a = sanitize_util.sanitize('leaked ' + __TOKEN_A__ + ' end')
print('A_SANITIZED', out_a)
assert __TOKEN_A__ not in out_a and '***' in out_a

# 階段 2：熱重載頂層 sys.exit(3) → get_config None、舊模組未污染、sanitize／sanitize_truncated 不拋且遮蔽
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__CFG_EXIT_B__)
set_time(1700000000900000000)
assert sanitize_util.get_config() is None
print('RELOAD_EXIT_NONE')
assert sys.modules['config'].LINE_CHANNEL_ACCESS_TOKEN == __TOKEN_A__
print('RELOAD_ATOMIC_UNTOUCHED')
out2 = sanitize_util.sanitize('leaked ' + __TOKEN_A__ + ' end')
print('RELOAD_SANITIZED_A', out2)
assert __TOKEN_A__ not in out2 and '***' in out2
out3 = sanitize_util.sanitize_truncated('GMAIL_PASSWORD=' + __TOKEN_B__, 500)
print('RELOAD_SANITIZED_B', out3)
assert __TOKEN_B__ not in out3 and '***' in out3

# 階段 3：KeyboardInterrupt 仍向上拋（不被誤吞為載入失敗）
with open(cfg_path, 'w', encoding='utf-8') as f:
    f.write(__CFG_KI__)
set_time(1700000001300000000)
try:
    sanitize_util.get_config()
    print('KI_NOT_RAISED')
except KeyboardInterrupt:
    print('KI_RAISED')
print('DONE')
"""
    script = (script.replace('__TOKEN_A__', repr(token_a))
                    .replace('__TOKEN_B__', repr(token_b))
                    .replace('__CFG_A__', repr(cfg_valid(token_a)))
                    .replace('__CFG_EXIT_B__', repr(cfg_exit_b))
                    .replace('__CFG_KI__', repr(cfg_ki)))
    script_path = os.path.join(tmp, 'run_systemexit_reload.py')
    with open(script_path, 'w', encoding='utf-8') as f:
        f.write(script)
    env = {**os.environ, 'PYTHONPATH': os.pathsep.join((tmp, child_root()))}
    env.pop('PYTHONDONTWRITEBYTECODE', None)
    env.pop('PYTHONPYCACHEPREFIX', None)
    r = subprocess.run([sys.executable, script_path], cwd=tmp, env=env,
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, f'rc={r.returncode} stdout={r.stdout!r} stderr={r.stderr!r}'
    assert 'LOAD_EXIT_NONE' in r.stdout and 'A_OK' in r.stdout, r.stdout
    load_line = next(line for line in r.stdout.splitlines() if line.startswith('LOAD_SANITIZED'))
    assert token_b not in load_line and '***' in load_line, load_line
    assert 'RELOAD_EXIT_NONE' in r.stdout and 'RELOAD_ATOMIC_UNTOUCHED' in r.stdout, r.stdout
    for prefix, token in (('A_SANITIZED', token_a), ('RELOAD_SANITIZED_A', token_a), ('RELOAD_SANITIZED_B', token_b)):
        line = next(line for line in r.stdout.splitlines() if line.startswith(prefix))
        assert token not in line and '***' in line, line
    assert 'KI_RAISED' in r.stdout and 'KI_NOT_RAISED' not in r.stdout, r.stdout
    assert 'DONE' in r.stdout


def test_pin_loaded_config_swallows_systemexit_keyboardinterrupt_propagates():
    # pin_loaded_config docstring 承諾「永不拋出」：模組屬性存取拋 SystemExit
    # （如自訂 __getattr__ 的 sys.exit）亦須吞下；KeyboardInterrupt 仍向上拋
    import sanitize_util

    class BadModule(types.ModuleType):
        def __getattr__(self, name):
            raise SystemExit(3)

    class KiModule(types.ModuleType):
        def __getattr__(self, name):
            raise KeyboardInterrupt

    _absent = object()
    saved_module = sys.modules.get('config', _absent)
    _global_names = ('_config_ok_key', '_config_reload_fail_key', '_config_origin',
                     '_config_origin_module', '_last_good_config_module', '_config_fail_key')
    saved_globals = {k: getattr(sanitize_util, k, None) for k in _global_names}
    try:
        sys.modules['config'] = BadModule('config')
        sanitize_util.pin_loaded_config()  # 不拋出即通過（回歸：舊實作僅捕 Exception）
        sys.modules['config'] = KiModule('config')
        try:
            sanitize_util.pin_loaded_config()
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('KeyboardInterrupt 應向上拋，不得被 pin 吞沒')
    finally:
        if saved_module is _absent:
            sys.modules.pop('config', None)
        else:
            sys.modules['config'] = saved_module
        for _k, _v in saved_globals.items():
            setattr(sanitize_util, _k, _v)


def test_config_systemexit_plain_import_subprocess_scraper_maps_exit1():
    # 啟動段 plain import：config 頂層 sys.exit(3) → scraper 映射 EXIT_CONFIG_ERROR(1)
    # 退出（rc 不得為 3），只印類別名（不印 exit code，避免 sys.exit(字串) 夾帶敏感值）
    for config_text, secret in (
            ("import sys\nsys.exit(3)\n", None),
            ("import sys\nsys.exit('TOPSECRET_EXIT_CODE_VALUE_123456')\n",
             'TOPSECRET_EXIT_CODE_VALUE_123456')):
        r = _subprocess_load_scraper(config_text, _LOAD_SETTINGS + "print('unreachable')\n")
        out = r.stdout + r.stderr
        assert r.returncode == 1 and r.returncode != 3, (r.returncode, out)
        assert '無法載入' in out and 'SystemExit' in out, out
        assert 'Traceback' not in out and 'unreachable' not in r.stdout, out
        if secret is not None:
            assert secret not in out, out


def test_sanitize_bare_userinfo_timing_bounded():
    # bare userinfo 有界（使用者／密碼各 {1,128}）：'a:'*20000 不得二次回溯（舊無界約 3.2s）
    import time
    import sanitize_util
    start = time.monotonic()
    out = sanitize_util.sanitize('a:' * 20000)
    elapsed = time.monotonic() - start
    assert elapsed < 1.0, f'bare userinfo sanitize too slow: {elapsed:.2f}s'
    assert isinstance(out, str)


def test_sanitize_kv_long_prefix_key_masked_broken_config():
    # KV 鍵名前綴放寬至 {0,64}：40 字元前綴 + TOKEN 亦須遮；值僅 shortsecret123
    # （<24 字元，一般 [=:] 規則不會遮，須靠情境鍵值規則），config 損毀（None）時亦然
    import sanitize_util
    saved_module, absent = _set_config_module_none()
    try:
        key = 'P' * 40 + 'TOKEN'
        out = sanitize_util.sanitize(f'{key}=shortsecret123')
        assert 'shortsecret123' not in out, out
        assert '***' in out
    finally:
        _restore_config_module(saved_module, absent)


def test_sanitize_basic_urlsafe_charset_fully_masked():
    # Basic 值含 urlsafe 字元 -_ 與 +/== 尾段：須整段遮蔽，不得在 - 停下留下後綴
    out = scraper.sanitize('Authorization: Basic abc-def_123+/== tail')
    assert 'abc-def_123+/==' not in out, out
    assert 'def_123' not in out and 'abc-def' not in out
    assert 'Basic ***' in out
    assert 'tail' in out


def test_scraper_permission_warning_on_stderr_subprocess():
    # scraper 權限警告對齊 run_schedule 印至 stderr（非 stdout）
    tmp = tempfile.mkdtemp()
    cfg_path = os.path.join(tmp, 'config.py')
    with open(cfg_path, 'w', encoding='utf-8') as f:
        f.write("TARGET_PRICE = 4000\nSTART_DATE='2026-12-01'\nEND_DATE='2027-01-01'\n")
    os.chmod(cfg_path, 0o644)
    r = subprocess.run([sys.executable, '-c', 'import scraper\nscraper.load_cli_settings()\nprint("loaded-ok")'],
                       cwd=tmp, env={**os.environ, 'PYTHONPATH': child_root()},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert 'loaded-ok' in r.stdout
    assert '權限過於寬鬆' in r.stderr and 'chmod 600' in r.stderr, r.stderr
    assert '權限過於寬鬆' not in r.stdout and 'chmod 600' not in r.stdout


def test_threshold_exact_price_found_and_notified_with_exact_link():
    # Phase 4a：day_min 恰 == TARGET_PRICE (4000) 須 found 且通知（殺 < 與 <= mutant），
    # found flight dict 欄位與連結格式精確比對
    _d = datetime.strptime(FUTURE, '%Y-%m-%d')
    _expected_link = (
        f"https://flight.eztravel.com.tw/tickets-oneway-{fake_config.FROM_CITY.lower()}-{fake_config.TO_CITY.lower()}/"
        f"?outbounddate={_d.day:02d}%2F{_d.month:02d}%2F{_d.year:04d}"
    )
    sends = []
    real_send = scraper.send_notification_text
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    saved_target = fake_config.TARGET_PRICE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.query_one_resource = lambda date, rt: (True, 4000.0, None)
    scraper.STATE_FILE = state_path
    fake_config.REQUEST_DELAY_SECONDS = 0
    fake_config.TARGET_PRICE = 4000
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            found, _code = scraper.run_scraper(FUTURE, FUTURE)
        assert found == [{'date': FUTURE, 'price': 4000.0, 'link': _expected_link}]
        assert f"outbounddate={_d.day:02d}%2F{_d.month:02d}%2F{_d.year:04d}" in found[0]['link']
        assert len(sends) == 1  # 恰等於門檻也須送出通知
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][scraper.dedup_key(FUTURE)] == 4000.0
    finally:
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        fake_config.TARGET_PRICE = saved_target
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_build_found_message_exact_full_string():
    # Phase 4b：單筆航班訊息全字串精確比對（標頭、航線、價格/門檻千分位、連結）
    real_from, real_to = fake_config.FROM_CITY, fake_config.TO_CITY
    saved_target = fake_config.TARGET_PRICE
    fake_config.FROM_CITY, fake_config.TO_CITY = 'SPK', 'TPE'
    fake_config.TARGET_PRICE = 4000
    try:
        flight = {'date': '2026-12-01', 'price': 4518,
                  'link': 'https://example.com/flight?x=1'}
        expected = (
            "機票爬蟲任務 - 發現便宜機票！\n"
            "航線: SPK->TPE\n"
            "（價格即時變動，請以下單頁為準）\n\n"
            "日期: 2026-12-01\n"
            "價格: NT$ 4,518（門檻 NT$ 4,000）\n"
            "連結: https://example.com/flight?x=1\n\n"
            "（幣別／含稅／艙等未經 API 證實，價格以訂票頁為準）\n"
        )
        assert scraper.build_found_message([flight]) == expected
    finally:
        fake_config.FROM_CITY, fake_config.TO_CITY = real_from, real_to
        fake_config.TARGET_PRICE = saved_target


def test_config_target_price_mutation_does_not_affect_threshold_or_message():
    # 輪次開始後的設定變動不得影響該輪門檻與訊息。
    saved_target = fake_config.TARGET_PRICE
    sends = []
    real_send, real_query = scraper.send_notification_text, scraper.query_one_resource
    real_state, real_delay = scraper.STATE_FILE, fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    def mutate_config(date, rt):
        fake_config.TARGET_PRICE = 'x'
        return True, 4000.0, None

    fake_config.TARGET_PRICE = 4000
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.query_one_resource = mutate_config
    scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
    fake_config.REQUEST_DELAY_SECONDS = 0
    try:
        msg = scraper.build_found_message([{'date': FUTURE, 'price': 4000, 'link': 'https://example.com/x'}])
        assert '門檻 NT$ 4,000' in msg
        with contextlib.redirect_stdout(io.StringIO()):
            found, _code = scraper.run_scraper(FUTURE, FUTURE)
        assert found and found[0]['price'] == 4000.0
        assert sends and '門檻 NT$ 4,000' in sends[0]
    finally:
        fake_config.TARGET_PRICE = saved_target
        scraper.send_notification_text = real_send
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_query_one_resource_payload_capture_exact_kwargs():
    # Phase 4c：擷取 requests.post 的 URL／timeout／allow_redirects 與 payload 關鍵欄位
    captured = []

    class R:
        status_code = 200
        text = '{"head":{"code":0},"data":null}'

        def json(self):
            return {'head': {'code': 0}, 'data': None}

    def fake_post(*a, **k):
        captured.append((a, k))
        return R()

    real_post = scraper.requests.post
    scraper.requests.post = fake_post
    try:
        ok, price, err = scraper.query_one_resource(datetime(2027, 1, 15), 'Ct')
    finally:
        scraper.requests.post = real_post
    assert ok and price is None and err is None
    assert len(captured) == 1
    args, kwargs = captured[0]
    assert args == (scraper.API_URL,)
    assert kwargs.get('timeout') == scraper.API_TIMEOUT
    assert kwargs.get('allow_redirects') is False
    assert kwargs.get('stream') is True
    data = kwargs['json']['data']
    assert data['fromCityCode'] == fake_config.FROM_CITY
    assert data['toCityCode'] == fake_config.TO_CITY
    assert data['resourceType'] == 'Ct'
    assert data['outboundDate'] == '15/01/2027'
    assert data['cabinType'] == 'Any'


def test_parse_price_zero_contract_and_string_edges():
    # Phase 4d：parse_price 實際契約（數值路徑回 float、字串嚴格格式）
    assert scraper.parse_price(0) == 0.0
    assert scraper.parse_price('-5') is None
    assert scraper.parse_price('4,518.00') == 4518.0
    assert scraper.parse_price('45,00') is None
    # 帶雙引號的字串不在 docstring 的幣別剔除範圍內 → None；裸 $ 幣別則可解析
    assert scraper.parse_price('"$4,500"') is None
    assert scraper.parse_price('$4,500') == 4500.0
    # 全形標記 fail-closed：現行契約僅認 ASCII NT$/TWD/$，全形視為不可解析回 None（不放寬文法）
    assert scraper.parse_price('ＴＷＤ4500') is None
    assert scraper.parse_price('NT＄4500') is None
    assert scraper.parse_price('＄4500') is None


def test_parse_price_explicit_foreign_currency_markers_rejected():
    # B3/F6：明確非 TWD 幣別標記不得當台幣解析（大小寫不敏感、前後綴皆然）
    # base 嚴格文法亦拒絕同清單，此為契約鎖定，非新 guard 必要性證明
    for foreign in (
        'USD 100', 'US$100', 'usd100', '100 USD',
        'JPY 5000', '5000JPY', 'jpy5000',
        'EUR 100', 'GBP 100', 'HKD 100', 'HK$100',
        'CNY 100', 'RMB 100', 'SGD 100', 'AUD 100', 'KRW 50000',
        '￥5000', '5000￥',
        '₹100', '₩50000', '₽100', 'ＵＳＤ100', 'US\x00D100',
    ):
        assert scraper.parse_price(foreign) is None, foreign
    # 對照：NT$/TWD/裸 $/純數字維持既有解析行為
    assert scraper.parse_price('NT$ 4,518') == 4518.0
    assert scraper.parse_price('NT$4,500') == 4500.0
    assert scraper.parse_price('TWD 4500') == 4500.0
    assert scraper.parse_price('$4,500') == 4500.0
    assert scraper.parse_price('4500') == 4500.0


def test_parse_price_anchored_currency_prefix_only():
    # #9 P2-2：幣別標記僅剔除開頭單一錨定前綴；標記插入數字中間、重複、組合或後綴
    # 出現皆不得拼接成另一金額（舊全域剔除下 '4NT518' 曾解析為 4518.0）
    for spliced in (
        '4NT518', '1NT$234', '12$34', 'NT$12NT34',
        '12TWD34', 'NT$4NT518', '4,NT518',
        'NT$NT$4500', '$$4500', '4500TWD',
        'TWD$4500', '$NT$4500',
    ):
        assert scraper.parse_price(spliced) is None, spliced
    # 對照：合法錨定前綴／無標記形式維持既有解析（含空白、千分位、小數）
    assert scraper.parse_price('NT$ 4518') == 4518.0
    assert scraper.parse_price('NT$4,500') == 4500.0
    assert scraper.parse_price('NT$ 4,518') == 4518.0
    assert scraper.parse_price('  NT$ 4,518  ') == 4518.0
    assert scraper.parse_price('NT4500') == 4500.0
    assert scraper.parse_price('nt$4500') == 4500.0
    assert scraper.parse_price('TWD 4500') == 4500.0
    assert scraper.parse_price('twd4500') == 4500.0
    assert scraper.parse_price('$4,500') == 4500.0
    assert scraper.parse_price('4500') == 4500.0
    assert scraper.parse_price('4,518') == 4518.0
    assert scraper.parse_price('4,518.00') == 4518.0
    assert scraper.parse_price('4518.00') == 4518.0
    assert scraper.parse_price('NT$4518.00') == 4518.0


def test_foreign_currency_marker_helper_direct():
    # P3-4：直驗價格字串路徑的 marker helper（全形經 NFKC 後判定）
    assert scraper._has_explicit_foreign_currency_marker('USD100') is True
    assert scraper._has_explicit_foreign_currency_marker('NT$100') is False
    assert scraper._has_explicit_foreign_currency_marker('4500') is False
    assert scraper._has_explicit_foreign_currency_marker('ＵＳＤ100') is True


def test_query_one_resource_skips_explicit_foreign_currency_entries():
    # B3/F6：price dict 條目 currency/currencyCode 為明確非 TWD 時跳過該條目；
    # TWD 條目與無幣別鍵條目維持既有取價
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'},
        {'price': 4500, 'currency': 'TWD'},
        {'price': 200, 'currencyCode': 'jpy'},
    ]}]}}
    real = with_mocked_post(body)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok and price == 4500.0 and err is None
    # currencyCode 為非 TWD 同樣跳過；無幣別鍵條目照常取價
    body2 = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currencyCode': 'USD'},
        {'price': 3200},
    ]}]}}
    real = with_mocked_post(body2)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok and price == 3200.0 and err is None
    # TWD 同義 'NTD$'（與 'TWD$' 一致）維持取價；全形 '￥' 為外幣符號須跳過
    body3 = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': '￥'},
        {'price': 4500, 'currency': 'NTD$'},
    ]}]}}
    real = with_mocked_post(body3)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok and price == 4500.0 and err is None
    # 安全終審 Low：已存在但無法辨識的幣別值 fail-closed 跳過；
    # None/空值（正規化後為空）與 TWD 同義形維持取價
    def _query_price(entries):
        body_x = {'head': {'code': 0}, 'data': {'routings': [{'prices': entries}]}}
        real_x = with_mocked_post(body_x)
        try:
            ok_x, price_x, err_x = scraper.query_one_resource(FakeDate(), 'Ct')
        finally:
            restore_post(real_x)
        assert ok_x and err_x is None
        return price_x

    _fallback = {'price': 4500, 'currency': 'TWD'}
    for _skip_currency in (840, '840', 'US', 'ＵＳＤ', 'US\x00D', 'US\u200bD', '₹', '₩', '₽'):
        assert _query_price([{'price': 100, 'currency': _skip_currency}, _fallback]) == 4500.0, repr(_skip_currency)
    assert _query_price([{'price': 100, 'currencyCode': 840}, _fallback]) == 4500.0
    # 非字串型 bytes/list 無法明確辨認為 TWD（bytes 經 mock JSON 序列化會失敗，故以 helper 直驗）
    assert scraper._is_explicit_foreign_currency(b'USD') is True
    assert scraper._price_entry_has_foreign_currency({'currency': ['USD']}) is True
    for _ok_currency in (None, '', '   ', '\x00\u200b', 'ＴＷＤ'):
        assert _query_price([{'price': 100, 'currency': _ok_currency}]) == 100.0, repr(_ok_currency)
    # 例外安全 fail-closed：值皆為 'TWD'，例外穿透或誤判維持取價時將取到 100 而非 4500
    class _StripBoomStr(str):
        def strip(self, *args, **kwargs):
            raise RuntimeError('strip boom')

    assert _query_price([{'price': 100, 'currency': _StripBoomStr('TWD')}, _fallback]) == 4500.0
    assert scraper._is_explicit_foreign_currency(_StripBoomStr('TWD')) is True

    class _GetBoomDict(dict):
        def get(self, key, default=None):
            raise RuntimeError('get boom')

    assert _query_price([_GetBoomDict({'price': 100, 'currency': 'TWD'}), _fallback]) == 4500.0
    assert scraper._price_entry_has_foreign_currency(_GetBoomDict({'currency': 'TWD'})) is True

    class _ContainsBoomDict(dict):
        def __contains__(self, key):
            raise RuntimeError('contains boom')

    assert _query_price([_ContainsBoomDict({'price': 100, 'currency': 'TWD'}), _fallback]) == 4500.0
    assert scraper._price_entry_has_foreign_currency(_ContainsBoomDict({'currency': 'TWD'})) is True


def test_query_one_resource_all_foreign_currency_classified_by_currency():
    # P2-1：全外幣條目須歸幣別排除專屬錯誤，不得誤報「價格全部解析失敗」
    _cases = [
        [{'price': 100, 'currency': 'USD'}],
        [{'price': 100, 'currency': 'XX'}],
        [{'price': 100, 'currency': 840}],
        [{'price': 'USD 100'}],
    ]
    for _entries in _cases:
        body = {'head': {'code': 0}, 'data': {'routings': [{'prices': _entries}]}}
        real = with_mocked_post(body)
        try:
            ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
        finally:
            restore_post(real)
        assert ok is False and price is None and err is not None, _entries
        assert '幣別不可比較' in err, _entries
        assert '幣別排除 1 筆' in err, _entries
        assert '價格全部解析失敗' not in err, _entries
        assert '結構異常 routings' not in err, _entries
    # 外幣條目＋routing 為 'oops' 的 malformed 混合：malformed 附註不得被遮蔽
    body_malformed = {'head': {'code': 0}, 'data': {'routings': [
        'oops',
        {'prices': [{'price': 100, 'currency': 'USD'}]},
    ]}}
    real = with_mocked_post(body_malformed)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None and err is not None
    assert '幣別不可比較' in err
    assert '價格全部解析失敗' not in err
    assert '結構異常 routings 1 筆' in err


def test_query_one_resource_mixed_currency_and_parse_failure_classified():
    # P2-1：幣別排除與解析失敗混合全滅時，err 須同時列出兩類筆數
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'},
        {'price': 'abc'},
    ]}]}}
    real = with_mocked_post(body)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None and err is not None
    assert '幣別不可比較' in err
    assert '幣別排除 1 筆' in err
    assert '解析失敗 1 筆' in err
    # 非對稱輸入：幣別排除 2 筆、解析失敗 1 筆，計數須分別正確
    body_asym = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'},
        {'price': 100, 'currency': 'XX'},
        {'price': 'abc'},
    ]}]}}
    real = with_mocked_post(body_asym)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None and err is not None
    assert '幣別排除 2 筆' in err and '解析失敗 1 筆' in err
    assert '結構異常 routings' not in err


def test_query_one_resource_mixed_currency_success_warns_excluded_count():
    # P2-1：混合有效 TWD 成功時仍須印幣別排除筆數警告（只印筆數，不印原始幣別）
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'},
        {'price': 4500, 'currency': 'TWD'},
    ]}]}}
    real = with_mocked_post(body)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is True and price == 4500.0 and err is None
    out = buf.getvalue()
    assert '有 1 筆價格因幣別排除' in out
    assert 'USD' not in out



def test_mixed_valid_and_bad_prices_are_degraded_but_keep_price():
    body = {'head': {'code': 0}, 'data': {'routings': [
        {'prices': [{'price': 4500, 'currency': 'TWD'}, {'price': 'bad'}]},
        'malformed',
    ]}}
    real = with_mocked_post(body)
    try:
        result = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert result == (True, 4500, None)
    assert result.causes == {scraper._CAUSE_PARSE, scraper._CAUSE_STRUCT}
    out = []
    code, _sends, _queries, state = _main_exit_case(result, True, stdout_out=out)
    assert code == scraper.EXIT_OK
    assert state['partial_failure_streak'] == 1
    assert '價格解析失敗' in out[0] and '回應結構異常' in out[0]
    assert '4,500' in out[0]


def test_mixed_valid_and_foreign_price_is_not_degraded():
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 4500, 'currency': 'TWD'}, {'price': 100, 'currency': 'USD'},
    ]}]}}
    real = with_mocked_post(body)
    try:
        result = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert result == (True, 4500, None)
    assert not result.causes
    code, _sends, _queries, state = _main_exit_case(result, True)
    assert code == scraper.EXIT_OK
    assert state.get('partial_failure_streak', 0) == 0
    for invalid in ({'currency': '???'}, {'currency': 840}, {'currency': 'X' * 129},
                    {'currency': 'TWD', 'currencyCode': 'USD'},
                    {'currency': 'USD', 'currencyCode': 'NTD'}):
        body['data']['routings'][0]['prices'][1] = {'price': 100, **invalid}
        real = with_mocked_post(body)
        try:
            result = scraper.query_one_resource(FakeDate(), 'Ct')
        finally:
            restore_post(real)
        assert result == (True, 4500, None)
        assert result.causes == {scraper._CAUSE_CURRENCY}
        code, _sends, _queries, state = _main_exit_case(result, True)
        assert code == scraper.EXIT_OK
        assert state['partial_failure_streak'] == 1


def test_run_scraper_all_foreign_currency_total_failure_wording():
    # P2-1：主流程全外幣時，彙總與通知措辭須指向幣別而非網路／API 結構異常
    sends = []
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'},
    ]}]}}
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    real_post = with_mocked_post(body)
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scraper.run_scraper(FUTURE, FUTURE)
        out = buf.getvalue()
    finally:
        restore_post(real_post)
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
    assert len(sends) == 1
    assert '全部查詢失敗' in sends[0]
    assert '幣別' in sends[0]
    assert '請檢查網路連線與 ezTravel API 是否變更' not in sends[0]
    assert '全部資料皆因幣別' in sends[0]
    assert '全部資料皆因幣別不支援或無法辨識為 TWD 而排除，無可比較票價。請檢查 API 幣別欄位與暫定 TWD 假設（見 README）。' in sends[0]
    assert '非網路或回應結構異常' not in out and '非網路或回應結構異常' not in sends[0]
    assert '非網路連線問題' not in out and '非網路連線問題' not in sends[0]
    assert '幣別不可比較' in out
    assert '皆因幣別排除無可比較票價' in out
    assert 'ezTravel API 可能已變更或網路異常' not in out


def test_run_scraper_currency_excluded_day_no_comparable_wording():
    # P2-1：外幣來源失敗＋另一來源正常空回應（data:null）時，當日措辭須為無可比較票價
    sends = []
    calls = []
    real_post = scraper.requests.post
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')

    def alternating(*a, **k):
        calls.append(1)
        n = len(calls)

        class R:
            status_code = 200
            text = ''

            def json(self):
                # 第一種 resource：全外幣 → 幣別排除失敗；第二種：data:null → ok 但無價
                if n % 2 == 1:
                    return {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
                return {'head': {'code': 0}, 'data': None}
        return R()

    scraper.requests.post = alternating
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            _found, _code = scraper._run_scraper_core(FUTURE, FUTURE)
        out = buf.getvalue()
    finally:
        scraper.requests.post = real_post
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
    assert _code == 0
    # 正面錨點：僅就已成功且可比較資料、無可比較票價、覆蓋不足、無法判斷所有航班
    assert f"已抓取 {FUTURE} 票價，當日僅就已成功且可比較的來源資料無可比較票價（部分來源幣別排除，覆蓋不足，無法判斷所有航班）" in out
    assert '部分來源失敗（失敗來源無可比較票價，覆蓋不足）' in out
    assert '已成功來源中無低於目標價的可比較票價；部分日期覆蓋不足，無法判斷所有航班。' in out
    # 負面：舊判無票/不代表全日/當日無票價資訊/No flights 全缺席
    assert '當日依成功來源判無票' not in out
    assert '不代表全日無票' not in out
    assert '當日無票價資訊' not in out
    assert 'No flights under target price.' not in out
    assert sends == []


def test_run_scraper_currency_and_parse_cross_source_total_failure_wording():
    # Stage1：跨來源混合（第一資源全外幣、第二資源純解析失敗）雙來源皆失敗時，
    # 彙總與通知須聯集保留幣別與解析兩原因（label/guide），不得誤稱幣別-only 或退一般網路句
    sends = []
    calls = []
    real_post = scraper.requests.post
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')

    def alternating(*a, **k):
        calls.append(1)
        n = len(calls)

        class R:
            status_code = 200
            text = ''

            def json(self):
                if n % 2 == 1:
                    return {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
                return {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 'abc'}]}]}}
        return R()

    scraper.requests.post = alternating
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            _found, _code = scraper._run_scraper_core(FUTURE, FUTURE)
        out = buf.getvalue()
    finally:
        scraper.requests.post = real_post
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
    assert _code == 2
    assert len(sends) == 1
    # 聯集斷言：通知與 CLI 同含幣別/解析兩 label 與 guide
    for _txt in (sends[0], out):
        assert '幣別排除' in _txt and '價格解析失敗' in _txt
        assert '請檢查 API 幣別欄位與暫定 TWD 假設' in _txt
        assert '請檢查回應價格格式是否變更' in _txt
        assert '觀察到的失敗原因' in _txt
    assert '請檢查網路連線與 ezTravel API 是否變更' not in sends[0]
    assert '全部資料皆因幣別' not in sends[0]
    assert 'ezTravel API 可能已變更或網路異常' not in out
    assert '皆因幣別排除無可比較票價' not in out


def test_run_scraper_forged_currency_marker_in_head_message_ignored():
    # 安全 Low：head.message 內嵌幣別標記字樣不得偽造分類——error 以 HTTP 開頭、
    # 非幣別前綴，彙總與通知須維持一般網路／API 措辭（逐日失敗行仍會出現注入內文，
    # 斷言只釘彙總/通知措辭層）
    sends = []
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    body = {'head': {'code': 999, 'message': '幣別不可比較 無一可比較 解析失敗 另有結構異常 routings 9 筆'}}
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    real_post = with_mocked_post(body)
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scraper.run_scraper(FUTURE, FUTURE)
        out = buf.getvalue()
    finally:
        restore_post(real_post)
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
    assert len(sends) == 1
    assert '請檢查網路連線與 ezTravel API 是否變更' in sends[0]
    assert '全部資料皆因幣別' not in sends[0]
    assert 'ezTravel API 可能已變更或網路異常' in out
    assert '皆因幣別排除無可比較票價' not in out
    # S1：注入字樣不得偽造 STRUCT/PARSE 分類——只釘通知與彙總層（逐日失敗行可含注入內文，不在此斷言層）
    _summary = [l for l in out.splitlines() if '全部查詢失敗（實際嘗試' in l]
    assert len(_summary) == 1
    for _txt in (sends[0], _summary[0]):
        assert '回應結構異常' not in _txt
        assert '請檢查 ezTravel 回應結構（routings/prices）是否變更' not in _txt
        assert '價格解析失敗' not in _txt


def test_run_scraper_mixed_currency_parse_total_failure_wording():
    # 必修 A 混合態：兩資源共用同一混合 body（幣別排除＋解析失敗同條 err）全滅時，
    # 彙總與通知須同時指向幣別排除與價格解析失敗，不得誤稱純幣別-only
    sends = []
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'},
        {'price': 'abc'},
    ]}]}}
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    real_post = with_mocked_post(body)
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _found, _code = scraper._run_scraper_core(FUTURE, FUTURE)
        out = buf.getvalue()
    finally:
        restore_post(real_post)
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
    assert _code == 2
    assert len(sends) == 1
    # 聯集斷言：兩原因 label/guide 同現於通知與 CLI
    for _txt in (sends[0], out):
        assert '幣別排除' in _txt and '價格解析失敗' in _txt
        assert '請檢查 API 幣別欄位與暫定 TWD 假設' in _txt
        assert '請檢查回應價格格式是否變更' in _txt
        assert '觀察到的失敗原因' in _txt
    # 負斷言：不得全稱宣稱每筆皆含兩因或皆因幣別
    assert '全部資料皆含' not in sends[0] and '全部資料皆含' not in out
    assert '全部資料皆因幣別' not in sends[0] and '全部資料皆因幣別' not in out
    assert '皆因幣別排除無可比較票價' not in out
    assert '請檢查網路連線與 ezTravel API 是否變更' not in sends[0]


def _sequence_fake_post(items):
    """依呼叫順序回傳 items（dict body | (body, status) tuple | Exception 實例即拋出；
    耗盡後重用最後一筆），calls 屬性記錄呼叫次數，供 Stage1 新增主流程測試共用。"""
    calls = []

    def fake_post(*a, **k):
        calls.append(1)
        item = items[len(calls) - 1] if len(calls) <= len(items) else items[-1]
        if isinstance(item, Exception):
            raise item
        if isinstance(item, tuple):
            body, status = item
            return fake_resp(body, status)
        return fake_resp(item)

    fake_post.calls = calls
    return fake_post


def _run_core_with_fake_post(post_fn, send_result=True, seed_state=None, start_date=None, end_date=None, subject_sink=None):
    """mock requests.post + 通知直呼 _run_scraper_core，回傳 (code, out, sends, state)。

    subject_sink 可選：若給 list，逐次通知的 subject 依序附加（供主旨斷言；
    既有呼叫端不受影響）。
    """
    sends = []
    real_post = scraper.requests.post
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    if seed_state is not None:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(seed_state, f)

    if callable(send_result):
        def _fake_send(text, subject=None):
            sends.append(text)
            if subject_sink is not None:
                subject_sink.append(subject)
            _r = send_result(text)
            if isinstance(_r, Exception):
                raise _r
            return _r
    else:
        def _fake_send(text, subject=None):
            sends.append(text)
            if subject_sink is not None:
                subject_sink.append(subject)
            return send_result

    scraper.requests.post = post_fn
    scraper.send_notification_text = _fake_send
    scraper.STATE_FILE = state_path
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            _found, code = scraper._run_scraper_core(start_date or FUTURE, end_date or FUTURE)
        out = buf.getvalue()
    finally:
        state = {}
        if os.path.exists(state_path):
            try:
                with open(state_path, 'r', encoding='utf-8') as f:
                    _loaded = json.load(f)
                state = _loaded if isinstance(_loaded, dict) else {}
            except Exception:
                state = {}
        scraper.requests.post = real_post
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)
    return code, out, sends, state


def test_run_scraper_currency_and_struct_same_source_wording():
    # N1（舊碼紅）：同來源 USD＋壞 routing 雙源皆然 → {CURR,STRUCT} 雙 label/guide，rc2
    body = {'head': {'code': 0}, 'data': {'routings': [
        {'prices': [{'price': 100, 'currency': 'USD'}]}, 'bad-routing']}}
    code, out, sends, _state = _run_core_with_fake_post(_sequence_fake_post([body, body]))
    assert code == 2
    assert len(sends) == 1
    for _txt in (sends[0], out):
        assert '幣別排除' in _txt and '回應結構異常' in _txt
        assert '請檢查 API 幣別欄位與暫定 TWD 假設' in _txt
        assert '請檢查 ezTravel 回應結構（routings/prices）是否變更' in _txt
        assert '非網路或回應結構異常' not in _txt
        assert '全部資料皆因幣別' not in _txt


def test_run_scraper_currency_parse_struct_same_source_wording():
    # N2（舊碼紅）：同來源 USD＋'abc'＋壞 routing → CURR/PARSE/STRUCT 三 label/guide 同現
    body = {'head': {'code': 0}, 'data': {'routings': [
        {'prices': [{'price': 100, 'currency': 'USD'}, {'price': 'abc'}]}, 'bad-routing']}}
    code, out, sends, _state = _run_core_with_fake_post(_sequence_fake_post([body, body]))
    assert code == 2
    assert len(sends) == 1
    for _txt in (sends[0], out):
        assert '幣別排除' in _txt and '價格解析失敗' in _txt and '回應結構異常' in _txt
        assert '請檢查 API 幣別欄位與暫定 TWD 假設' in _txt
        assert '請檢查回應價格格式是否變更' in _txt
        assert '請檢查 ezTravel 回應結構（routings/prices）是否變更' in _txt


def test_run_scraper_pure_currency_plus_mixed_source_wording():
    # N4（舊碼紅）：純幣別源＋混合源 → {CURR,PARSE} 且無「全部資料皆含」；兩源皆混合子案同斷言
    pure = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    mixed = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'}, {'price': 'abc'}]}]}}
    for _seq in ([pure, mixed], [mixed, mixed]):
        code, out, sends, _state = _run_core_with_fake_post(_sequence_fake_post(_seq))
        assert code == 2
        assert len(sends) == 1
        for _txt in (sends[0], out):
            assert '幣別排除' in _txt and '價格解析失敗' in _txt
            assert '請檢查 API 幣別欄位與暫定 TWD 假設' in _txt
            assert '請檢查回應價格格式是否變更' in _txt
            assert '全部資料皆含' not in _txt


def test_run_scraper_currency_then_rate_limited_wording():
    # N5（舊碼紅）：源1 純幣別、源2 429 → {CURR,RATE} 通知含幣別 guide＋限流明細、CLI 含 stop suffix，rc2
    pure = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    _fake_post = _sequence_fake_post([pure, ({}, 429)])
    code, out, sends, _state = _run_core_with_fake_post(_fake_post)
    assert len(_fake_post.calls) == 2  # S3：停輪後不再查詢（幣別源＋429源共2次）
    assert code == 2
    assert len(sends) == 1
    assert '請檢查 API 幣別欄位與暫定 TWD 假設' in sends[0]
    assert '限流/拒絕停止: HTTP 429' in sends[0]
    assert '幣別排除' in sends[0] and '限流/拒絕停止' in sends[0]
    assert '本輪已提前停止，請確認權限及冷卻期限' in sends[0]
    assert '遇限流/拒絕提前停止（HTTP 429' in out
    # 純限流首呼叫子案：{RATE} 一般句，通知無幣別字樣
    code, out, sends, _state = _run_core_with_fake_post(_sequence_fake_post([({}, 429)]))
    assert code == 2
    assert len(sends) == 1
    assert '幣別' not in sends[0]
    assert '限流/拒絕停止: HTTP 429' in sends[0]
    assert '請檢查網路連線與 ezTravel API 是否變更。' in sends[0]


def test_run_scraper_currency_plus_other_failure_wording():
    # N6（舊碼紅）：純幣別＋一般故障 → {CURR,OTHER} 雙 guide（ConnectionError／head.code=999 兩子案）
    pure = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    _seqs = [
        [pure, scraper.requests.ConnectionError('boom')],
        [pure, {'head': {'code': 999, 'message': 'broken'}}],
    ]
    for _seq in _seqs:
        code, out, sends, _state = _run_core_with_fake_post(_sequence_fake_post(_seq))
        assert code == 2
        assert len(sends) == 1
        for _txt in (sends[0], out):
            assert '幣別排除' in _txt and '其他查詢失敗' in _txt
            assert '請檢查 API 幣別欄位與暫定 TWD 假設' in _txt
            assert '請檢查網路連線與 ezTravel API 狀態' in _txt


def test_query_and_run_pure_parse_plus_malformed_wording():
    # N7（舊碼紅）：純解析＋malformed 同源 → query error 含結構附註、輪級 {PARSE,STRUCT}
    body = {'head': {'code': 0}, 'data': {'routings': [
        {'prices': [{'price': 'abc'}]}, 'bad-routing']}}
    real = with_mocked_post(body)
    try:
        result = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    ok, price, err = result
    assert ok is False and price is None and err is not None
    assert '結構異常 routings 1 筆' in err
    assert result.causes == frozenset({scraper._CAUSE_PARSE, scraper._CAUSE_STRUCT})
    code, out, sends, _state = _run_core_with_fake_post(_sequence_fake_post([body, body]))
    assert code == 2
    assert len(sends) == 1
    for _txt in (sends[0], out):
        assert '價格解析失敗' in _txt and '回應結構異常' in _txt
        assert '請檢查回應價格格式是否變更' in _txt
        assert '請檢查 ezTravel 回應結構（routings/prices）是否變更' in _txt
        assert '請檢查 API 幣別欄位與暫定 TWD 假設' not in _txt


def test_run_scraper_pure_structure_total_failure_wording():
    # N8（舊碼紅）：純結構雙源（routings 無 prices 清單）→ 僅 STRUCT、無幣別 guide，rc2
    body = {'head': {'code': 0}, 'data': {'routings': [{'foo': 1}]}}
    code, out, sends, _state = _run_core_with_fake_post(_sequence_fake_post([body, body]))
    assert code == 2
    assert len(sends) == 1
    for _txt in (sends[0], out):
        assert '回應結構異常' in _txt
        assert '請檢查 ezTravel 回應結構（routings/prices）是否變更' in _txt
        assert '請檢查 API 幣別欄位與暫定 TWD 假設' not in _txt
        assert '請檢查回應價格格式是否變更' not in _txt
        assert '請檢查網路連線與 ezTravel API 狀態' not in _txt
    assert '觀察到的失敗原因：回應結構異常，' in sends[0]


def test_query_one_resource_tuple_contract_and_fallback_other():
    # N9（tuple 契約守衛＋新 API 契約（causes 屬性舊碼無））：len==3、tuple(result)==原三元組、解包正常、causes 附帶
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    real = with_mocked_post(body)
    try:
        result = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert isinstance(result, tuple) and len(result) == 3
    ok, price, err = result
    assert tuple(result) == (ok, price, err) == result
    assert ok is False and price is None and err is not None
    assert result.causes == frozenset({scraper._CAUSE_CURRENCY})
    # 成功結果 causes 為空集合
    real = with_mocked_post({'head': {'code': 0}, 'data': None})
    try:
        ok_result = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert tuple(ok_result) == (True, None, None) and ok_result.causes == frozenset()
    # fallback 釘子：_main_exit_case 純 tuple stub（無 causes）經主流程走 {OTHER} 一般句，rc2
    assert scraper._fallback_causes('幣別不可比較：x，無一可比較') == frozenset({scraper._CAUSE_CURRENCY, scraper._CAUSE_PARSE})
    assert scraper._fallback_causes('boom') == frozenset({scraper._CAUSE_OTHER})
    code, sends, _queries, _state = _main_exit_case((False, None, 'boom'), True)
    assert code == 2
    assert len(sends) == 1
    assert '請檢查網路連線與 ezTravel API 是否變更。' in sends[0]
    assert '觀察到的失敗原因' not in sends[0]
    assert '幣別排除' not in sends[0]
    # 未知 cause 防禦：stub 注入未知常數經主流程交集過濾後為空 → 退回 {OTHER} 一般句，無空白標籤句
    code, sends, _queries, _state = _main_exit_case(
        scraper._QueryResult(False, None, 'evil', {'evil_unknown'}), True)
    assert code == 2
    assert len(sends) == 1
    assert '請檢查網路連線與 ezTravel API 是否變更。' in sends[0]
    assert '觀察到的失敗原因' not in sends[0]


def test_run_scraper_new_causes_cooling_and_undelivered_unchanged():
    # N10（守衛）：新組合措辭下冷卻/未送達不變——新鮮 last_failure_alert → sends=[]、rc2、狀態不變；send=False → rc3 無冷卻落盤
    import time as _time_mod
    body = {'head': {'code': 0}, 'data': {'routings': [
        {'prices': [{'price': 100, 'currency': 'USD'}]}, 'bad-routing']}}
    _seed = {'last_failure_alert': _time_mod.time()}
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([body, body]), seed_state=dict(_seed))
    assert code == 2
    assert sends == []
    assert state.get('last_failure_alert') == _seed['last_failure_alert']
    pure = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([pure, pure]), send_result=False)
    assert code == 3
    assert len(sends) == 1
    assert 'last_failure_alert' not in state


def test_run_scraper_all_success_empty_day_and_round_wording():
    # P3 對照組（守衛，舊碼亦綠）：雙源皆成功回空 → 當日無票價資訊＋No flights，exit 0
    code, out, sends, _state = _run_core_with_fake_post(
        _sequence_fake_post([{'head': {'code': 0}, 'data': None}]))
    assert code == 0
    assert sends == []
    assert f"已抓取 {FUTURE} 票價，當日無票價資訊" in out
    assert 'No flights under target price.' in out
    assert '已成功來源中無低於目標價的可比較票價' not in out
    assert '無法判斷所有航班' not in out


def test_run_scraper_coverage_resets_per_day_wording():
    # P3 多日重置（舊碼紅）：Day1 外幣失敗＋空、Day2 雙空 → Day2 行為當日無票價資訊且該行無無法判斷，輪末仍限定句，exit 0
    usd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    empty = {'head': {'code': 0}, 'data': None}
    code, out, sends, _state = _run_core_with_fake_post(
        _sequence_fake_post([usd, empty, empty, empty]),
        start_date=FUTURE, end_date=FUTURE2)
    assert code == 0
    assert sends == []
    assert f"已抓取 {FUTURE} 票價，當日僅就已成功且可比較的來源資料無可比較票價（部分來源幣別排除，覆蓋不足，無法判斷所有航班）" in out
    _day2 = [l for l in out.splitlines() if FUTURE2 in l and '已抓取' in l]
    assert len(_day2) == 1
    assert '當日無票價資訊' in _day2[0] and '無法判斷所有航班' not in _day2[0]
    assert '已成功來源中無低於目標價的可比較票價；部分日期覆蓋不足，無法判斷所有航班。' in out
    assert 'No flights under target price.' not in out


def test_run_scraper_priced_day_partial_failure_coverage_wording():
    # Item1：取價部分失敗日（源1 TWD 4500 高於門檻、源2 純外幣失敗、無便宜票）partial 計數 → 輪末限定句，exit 0，當日最低可比較價行照常
    twd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 4500, 'currency': 'TWD'}]}]}}
    usd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    code, out, sends, _state = _run_core_with_fake_post(_sequence_fake_post([twd, usd]))
    assert code == 0
    assert sends == []
    assert f"已抓取 {FUTURE} 票價，當日最低可比較價: NT$ 4,500" in out
    assert '已成功來源中無低於目標價的可比較票價；部分日期覆蓋不足，無法判斷所有航班。' in out
    assert 'No flights under target price.' not in out


def test_r3_p1a_cross_day_whole_day_currency_fail_qualified_round_end():
    # P3-1：Day1 雙源全外幣（整日失敗）＋Day2 雙空 → 輪末限定句（failed 計數推導），streak 0→1
    _usd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    _empty = {'head': {'code': 0}, 'data': None}
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([_usd, _usd, _empty, _empty]),
        seed_state={'partial_failure_streak': 0}, start_date=FUTURE, end_date=FUTURE2)
    assert code == 0
    assert sends == []
    assert '已成功來源中無低於目標價的可比較票價；部分日期覆蓋不足，無法判斷所有航班。' in out
    assert 'No flights under target price.' not in out
    assert '成功 1 天' in out and '部分失敗 0 天' in out and '失敗 1 天' in out and '未完成 0 天' in out
    assert state.get('partial_failure_streak') == 1


def test_r3_p1b_second_day_rate_limit_incomplete_qualified_and_streak_kept():
    # P3-1：Day1 雙空＋Day2 首源 429 停輪 → incomplete 分類、rc7、輪末限定句；僅 incomplete 輪 streak 不增不歸零
    _empty = {'head': {'code': 0}, 'data': None}
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([_empty, _empty, ({}, 429)]),
        seed_state={'partial_failure_streak': 2}, start_date=FUTURE, end_date=FUTURE2)
    assert code == 7
    assert '已成功來源中無低於目標價的可比較票價；部分日期覆蓋不足，無法判斷所有航班。' in out
    assert 'No flights under target price.' not in out
    assert '未完成 1 天' in out and '成功 1 天' in out
    assert state.get('partial_failure_streak') == 2


def test_r3_p1c_all_success_empty_days_plain_no_flights_and_streak_reset():
    # P3-1 對照：兩日全成功空回應 → 原句 No flights、無限定句，乾淨輪 streak 2→0
    _empty = {'head': {'code': 0}, 'data': None}
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([_empty]),
        seed_state={'partial_failure_streak': 2}, start_date=FUTURE, end_date=FUTURE2)
    assert code == 0
    assert sends == []
    assert 'No flights under target price.' in out
    assert '無法判斷所有航班' not in out
    assert state.get('partial_failure_streak') == 0


def test_r3_p1d_cheap_flight_found_no_round_end_sentences():
    # P3-1：Day1 TWD 便宜照常通知、Day2 整日外幣失敗 → 輪末兩句（No flights／限定句）皆不印（走便宜票分支）
    _twd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 3200, 'currency': 'TWD'}]}]}}
    _empty = {'head': {'code': 0}, 'data': None}
    _usd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    code, out, sends, _state = _run_core_with_fake_post(
        _sequence_fake_post([_twd, _empty, _usd, _usd]),
        start_date=FUTURE, end_date=FUTURE2)
    assert len(sends) >= 1
    assert 'Found 1 new flights under budget!' in out
    assert 'No flights under target price.' not in out
    assert '已成功來源中無低於目標價的可比較票價；部分日期覆蓋不足，無法判斷所有航班。' not in out


def test_r3_c1_pure_currency_partial_increments_streak():
    # 純幣別 partial（源1 全外幣＋源2 空）計入 degraded：streak 0→1 落盤，未達門檻不發告警
    _usd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    _empty = {'head': {'code': 0}, 'data': None}
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([_usd, _empty]), seed_state={'partial_failure_streak': 0})
    assert code == 0
    assert sends == []
    assert '部分失敗 1 天' in out
    assert state.get('partial_failure_streak') == 1


def test_r3_c2_pure_currency_partial_threshold_alert_with_cause_and_reset():
    # 純幣別 partial 達門檻（種子 2、冷卻到期）→ streak 告警含 cause 行與幣別 guide，送達後歸零成對落盤
    import time as _time_mod
    _usd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    _empty = {'head': {'code': 0}, 'data': None}
    _seed_alert = _time_mod.time() - 7 * 3600
    subjects = []
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([_usd, _empty]),
        seed_state={'partial_failure_streak': 2, 'last_partial_failure_alert': _seed_alert},
        subject_sink=subjects)
    assert code == 0
    assert len(sends) == 1
    assert '部分查詢失敗持續' in sends[0]
    assert subjects == [scraper.PARTIAL_FAILURE_ALERT_EMAIL_SUBJECT]  # 部分失敗告警使用專屬主旨
    assert subjects != [scraper.FAILURE_ALERT_EMAIL_SUBJECT]
    assert '觀察到的失敗原因：幣別排除' in sends[0]
    assert '請檢查 API 幣別欄位與暫定 TWD 假設' in sends[0]
    assert state.get('partial_failure_streak') == 0
    assert state.get('last_partial_failure_alert', 0) > _seed_alert


def test_r3_c3_total_failure_pure_currency_streak_untouched():
    # 全掛純幣別：rc2 與全掛告警不變，partial streak 鍵原樣保留、無部分失敗告警（不被 streak 取代）
    _usd = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 100, 'currency': 'USD'}]}]}}
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([_usd, _usd]), seed_state={'partial_failure_streak': 2})
    assert code == 2
    assert len(sends) == 1
    assert '全部查詢失敗' in sends[0]
    assert '部分查詢失敗持續' not in sends[0]
    assert state.get('partial_failure_streak') == 2


def test_r3_c4_success_with_currency_exclusion_not_degraded():
    # 成功帶排除：同源 USD 排除＋TWD 4500 可比較 → success 日（非 partial）、排除警告照印、乾淨輪 streak 歸 0
    _mixed = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'}, {'price': 4500}]}]}}
    _empty = {'head': {'code': 0}, 'data': None}
    code, out, sends, state = _run_core_with_fake_post(
        _sequence_fake_post([_mixed, _empty]), seed_state={'partial_failure_streak': 2})
    assert code == 0
    assert sends == []
    assert '有 1 筆價格因幣別排除' in out
    assert f"已抓取 {FUTURE} 票價，當日最低可比較價: NT$ 4,500" in out
    assert '部分失敗 1 天' not in out
    assert state.get('partial_failure_streak') == 0


def test_build_found_message_contains_unconfirmed_disclaimer():
    # B3/F6：通知訊息內恰一行靜態聲明（只加一處；build_found_message 內含，
    # 故 chunk_found_flights 以實測長度分批時自動計入 3800 上限）
    flights = [{'date': FUTURE, 'price': 3000, 'link': 'https://x'}]
    msg = scraper.build_found_message(flights)
    # 聲明文字自 PRICE_DISCLAIMER_LINE 衍生（去首尾括號）；措辭本身僅由
    # test_build_found_message_exact_full_string 的 exact 比對釘選
    disclaimer = scraper.PRICE_DISCLAIMER_LINE.strip().strip('（）')
    assert disclaimer in msg
    assert msg.count(disclaimer) == 1
    assert msg.rstrip().endswith(disclaimer + '）')
    for batch in scraper.chunk_found_flights(flights):
        built = scraper.build_found_message(batch)
        assert disclaimer in built
        assert built.count(disclaimer) == 1
        assert len(built) <= 3800
    # 決定性邊界：連結補長使「不含聲明 <=3800、含聲明 >3800」，chunk 須拆成兩批
    boundary_flights = [
        {'date': FUTURE, 'price': 3000, 'link': 'https://x/'},
        {'date': FUTURE2, 'price': 3000, 'link': 'https://x/'},
    ]
    without_len = len(scraper.build_found_message(boundary_flights)) - len(scraper.PRICE_DISCLAIMER_LINE)
    pad = 3800 - without_len
    assert pad > 0
    boundary_flights[0]['link'] += 'a' * pad
    boundary_msg = scraper.build_found_message(boundary_flights)
    assert len(boundary_msg) - len(scraper.PRICE_DISCLAIMER_LINE) <= 3800
    assert len(boundary_msg) > 3800
    boundary_batches = scraper.chunk_found_flights(boundary_flights)
    assert len(boundary_batches) == 2
    assert [f['date'] for b in boundary_batches for f in b] == [FUTURE, FUTURE2]
    for i, batch in enumerate(boundary_batches):
        assert len(scraper.build_found_message(batch, batch_index=i + 1, batch_total=2)) <= 3800


def test_run_scraper_stdout_disclaimer_once_per_run():
    # Stage 3：CLI 主輸出每輪恰印一次聲明（日期迴圈後、彙總前；單日 data:null 無票路徑不觸發 sys.exit）
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.STATE_FILE = state_path
    fake_config.REQUEST_DELAY_SECONDS = 0
    real_post = with_mocked_post({'head': {'code': 0}, 'data': None})
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            scraper.run_scraper(FUTURE, FUTURE)
        out = buf.getvalue()
    finally:
        restore_post(real_post)
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        shutil.rmtree(tmpdir, ignore_errors=True)
    disclaimer_core = scraper.PRICE_DISCLAIMER_LINE.strip().strip('（）')
    assert out.count(disclaimer_core) == 1


def test_run_scraper_legacy_foreign_notified_100_then_twd_3200_after_key_reset():
    # P2-2：舊版外幣 100 已落盤抑制真 TWD 3,200；停機經 update_state_strict 只刪該單鍵後可通知一次
    import state_util

    sends = []
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    key = scraper.dedup_key(FUTURE)
    sibling_key = scraper.dedup_key(FUTURE2)  # 同層兄弟鍵哨兵：刪單鍵不得誤刪其他 notified 鍵
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'},
        {'price': 3200, 'currency': 'TWD'},
    ]}]}}
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    real_post = with_mocked_post(body)
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'version': 2, 'notified': {key: 100, sibling_key: 3999}, 'last_failure_alert': 1234567890.0,
                       'rate_limit_until': 1700003600.0, 'rate_limit_issued_at': 1700000000.0,
                       'partial_failure_streak': 2, 'last_partial_failure_alert': 1699990000.0}, f)
        # Phase 1：舊毒化鍵 100 抑制真 TWD 3,200（已知限制，文件處置前）
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert sends == []
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][key] == 100
        assert state['last_failure_alert'] == 1234567890.0
        # 復原：停機下經 update_state_strict 只刪該 notified 單鍵（守衛與 README 備忘區塊同規格
        # （見 tests/test_state_util.py 抽取測試）；本檔無法共用其 helper，故內聯同規格守衛）
        def remove_key(state):
            notified = state.get('notified')
            if not isinstance(notified, dict):
                raise ValueError('notified 缺失或非物件，拒絕修改（未寫入）')
            if key not in notified:
                raise ValueError(f'目標鍵不存在，未執行刪除: {key}')
            notified = dict(notified)
            del notified[key]
            return {**state, 'notified': notified}

        state_util.update_state_strict(state_path, remove_key, indent=1)
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert key not in state.get('notified', {})
        assert state['notified'][sibling_key] == 3999  # 只刪目標單鍵，兄弟鍵保留
        assert state['version'] == 2
        assert state['last_failure_alert'] == 1234567890.0
        assert state['rate_limit_until'] == 1700003600.0       # 限流配對保留
        assert state['rate_limit_issued_at'] == 1700000000.0
        # Phase 1 已跑一輪乾淨輪：#17 streak 依乾淨輪歸零語意已 2→0（非 strict 刪除所致），冷卻戳保留
        assert state['partial_failure_streak'] == 0
        assert state['last_partial_failure_alert'] == 1699990000.0
        # Phase 2：真 TWD 3,200 通知一次並以 3200 重新落盤
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1
        assert 'NT$ 3,200' in sends[0]
        assert sends[0].count(scraper.PRICE_DISCLAIMER_LINE) == 1
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][key] == 3200
    finally:
        restore_post(real_post)
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state


def test_query_one_resource_only_zero_price_is_failure():
    # Phase 4d：僅 price=0 的查詢（parse_price(0)==0.0 但不 >0）→ 失敗 tuple
    real = with_mocked_post({'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 0}]}]}})
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None and err is not None


def test_line_truncation_exact_length_over_4500():
    # Phase 4e：LINE >4500 截斷長度精確等於 4500 + 截斷標記長度（Telegram 既有測試的 LINE 對應版）
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    captured = []

    class R:
        status_code = 200
        text = '{}'

        def json(self):
            return {}

    def fake_post(url, *a, **k):
        captured.append((url, k))
        return R()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = cfg.GMAIL_PASSWORD = cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = cfg.TELEGRAM_CHAT_ID = ''
        scraper.requests.post = fake_post
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x' * 6000) is True
        line_calls = [(u, k) for (u, k) in captured if 'api.line.me' in u]
        assert len(line_calls) == 1
        text = line_calls[0][1]['json']['messages'][0]['text']
        assert len(text) == 4500 + len('\n…(訊息過長已截斷)')
        assert text.endswith('…(訊息過長已截斷)')
        assert text[:4500] == 'x' * 4500
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_line_truncation_exactly_4500_unchanged():
    # 邊界：長度恰 4500 不得截斷（殺 >= mutant），payload 與原文相同、無截斷標記
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    captured = []

    class R:
        status_code = 200
        text = '{}'

        def json(self):
            return {}

    def fake_post(url, *a, **k):
        captured.append((url, k))
        return R()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = cfg.GMAIL_PASSWORD = cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = cfg.TELEGRAM_CHAT_ID = ''
        scraper.requests.post = fake_post
        message = 'x' * 4500
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text(message) is True
        line_calls = [(u, k) for (u, k) in captured if 'api.line.me' in u]
        assert len(line_calls) == 1
        text = line_calls[0][1]['json']['messages'][0]['text']
        assert text == message
        assert len(text) == 4500
        assert '…(訊息過長已截斷)' not in text
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def _smtp_stage_case(stage):
    # Phase 4i 共用：SMTP 的 starttls 或 login 拋例外時，Email 管道失敗但 Telegram 仍須送達
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib
    telegram_calls = []

    class R:
        status_code = 200
        text = '{"ok": true}'

        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        telegram_calls.append(url)
        return R()

    class FakeSMTP:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return None

        def starttls(self, *a, **k):
            if stage == 'starttls':
                raise RuntimeError('starttls boom')

        def login(self, *a, **k):
            if stage == 'login':
                raise RuntimeError('login boom')

        def send_message(self, msg, to_addrs=None, *a, **k):
            raise AssertionError('SMTP 階段失敗時不應呼叫到 send_message')

        def quit(self):
            return None

        def close(self):
            return None

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = cfg.LINE_USER_ID = ''
        cfg.GMAIL_USER = 'sender@gmail.com'
        cfg.GMAIL_PASSWORD = 'fake_app_password_value_123456'
        cfg.TO_EMAIL = 'receiver12345@example.com'
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = fake_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')  # 不得拋出
        out = buf.getvalue()
        assert result is True  # sent 反映 Telegram 成功
        assert len(telegram_calls) == 1 and 'api.telegram.org' in telegram_calls[0]
        assert 'Failed to send Email' in out
        assert 'Telegram notification sent successfully' in out
    finally:
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib
        _restore_config_values(saved)


def test_smtp_starttls_raises_telegram_still_attempted():
    _smtp_stage_case('starttls')


def test_smtp_login_raises_telegram_still_attempted():
    _smtp_stage_case('login')


def test_telegram_json_runtime_error_swallowed_sent_reflects_line():
    # Phase 4j：Telegram resp.json() 拋一般 RuntimeError（非 ValueError）須被吞下，
    # sent 反映其他管道（LINE 成功 → True；僅 Telegram → False）
    cfg = fake_config
    saved = _save_config_values((
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER', 'GMAIL_PASSWORD',
        'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID'))
    real_post = scraper.requests.post
    calls = []

    class LineResp:
        status_code = 200
        text = '{}'

        def json(self):
            return {}

    class BadTelegramResp:
        status_code = 200
        text = 'not json'

        def json(self):
            raise RuntimeError('telegram json boom')

    def fake_post(url, *a, **k):
        calls.append(url)
        if 'api.telegram.org' in url:
            return BadTelegramResp()
        return LineResp()

    try:
        cfg.LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
        cfg.LINE_USER_ID = 'U' + '0' * 32
        cfg.GMAIL_USER = cfg.GMAIL_PASSWORD = cfg.TO_EMAIL = ''
        cfg.TELEGRAM_BOT_TOKEN = '123456789:AAFakeTokenForTests_0123456789'
        cfg.TELEGRAM_CHAT_ID = '123456789'
        scraper.requests.post = fake_post
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('x')  # 不得拋出
        assert result is True
        assert any('api.telegram.org' in u for u in calls)
        assert 'Failed to send Telegram notification: RuntimeError' in buf.getvalue()
        # 僅 Telegram 管道時：json RuntimeError 被吞下後無管道成功 → False
        cfg.LINE_CHANNEL_ACCESS_TOKEN = cfg.LINE_USER_ID = ''
        calls.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.send_notification_text('x') is False
        assert any('api.telegram.org' in u for u in calls)
    finally:
        scraper.requests.post = real_post
        _restore_config_values(saved)


def test_query_one_resource_http_status_boundaries():
    # Phase 4k：HTTP 201/299（2xx）+ code0 + 有效價格 → ok；300 → fail（殺 200-only 或 <300 邊界 mutant）
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 4518}]}]}}
    for status, expected_ok in ((201, True), (299, True), (300, False)):
        real = with_mocked_post(body, status)
        try:
            ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
        finally:
            restore_post(real)
        if expected_ok:
            assert ok is True and price == 4518.0 and err is None, status
        else:
            assert ok is False and price is None and err is not None, status


def test_query_one_resource_head_code_none_true_dict_fail():
    # Phase 4k：head.code 為 None／True／dict 一律 fail（不得被 float 轉換誤判為 0）
    for code in (None, True, {'code': 0}):
        body = {'head': {'code': code, 'message': 'weird'}, 'data': {'routings': [{'prices': [{'price': 4518}]}]}}
        real = with_mocked_post(body, 200)
        try:
            ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
        finally:
            restore_post(real)
        assert ok is False and price is None and err is not None, repr(code)


def test_sanitize_line_user_id_lowercase_variant_masked():
    # Phase 4m：識別欄位小寫變體亦遮（config 為大寫形式、文字中出現小寫形式）
    saved = _save_config_values(('LINE_USER_ID',))
    try:
        fake_config.LINE_USER_ID = 'U' + 'ABCDEF0123456789' * 2
        lowercase = 'u' + 'abcdef0123456789' * 2
        out = scraper.sanitize(f'user {lowercase} end')
        assert lowercase not in out
        assert '***' in out
    finally:
        _restore_config_values(saved)


def test_sanitize_regex_metachar_secret_masked_literally():
    # Phase 4m：含正則元字元的機密須以字面值遮蔽（不得當 regex 執行或拋錯）
    saved = _save_config_values(('GMAIL_PASSWORD',))
    try:
        fake_config.GMAIL_PASSWORD = 'a+b.*SECRETvalue'
        out = scraper.sanitize('leak a+b.*SECRETvalue end')
        assert 'a+b.*SECRETvalue' not in out
        assert '***' in out
        # 字面比對：僅符合該 regex、但不是機密原值的字串不應被誤遮
        assert 'aaabSECRETvalue' in scraper.sanitize('x aaabSECRETvalue y')
    finally:
        _restore_config_values(saved)


def test_sanitize_lone_surrogate_secret_does_not_crash():
    # Phase 4m：config 值含 lone surrogate 時 sanitize 不得崩潰（try/finally 還原假 config）
    saved = _save_config_values(('TELEGRAM_BOT_TOKEN',))
    secret = 'TOK' + chr(0xD800) + 'EN_SECRET_123456'
    try:
        fake_config.TELEGRAM_BOT_TOKEN = secret
        out = scraper.sanitize('leak ' + secret + ' end')
        assert secret not in out
        assert isinstance(scraper.sanitize('lone ' + chr(0xD800) + ' text'), str)
    finally:
        _restore_config_values(saved)


def test_one_line_badstr_returns_masked_placeholder():
    # Phase 4m：__str__ 拋例外的物件經 _one_line → '***'
    class BadStr:
        def __str__(self):
            raise RuntimeError('str boom')

    assert scraper._one_line(BadStr()) == '***'


def test_date_range_63_days_env_true_space1_empty_refused():
    # Phase 4n：EZTRAVEL_ALLOW_LONG_RANGE 僅字面 '1' 放行；'true'／' 1'／'' 皆拒絕 >62 天
    for env_value in ('true', ' 1', ''):
        out, calls = _run_range_expecting_refusal(63, env_value)
        assert '62' in out and calls == [], repr(env_value)


def test_query_one_resource_429_code0_raises_rate_limited():
    # Phase 3：429 即使 body 為 code:0 合法 JSON，也須在解析前拋 _RateLimitedError
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 4500}]}]}}
    real = with_mocked_post(body, 429)
    caught = None
    try:
        try:
            scraper.query_one_resource(FakeDate(), 'Ct')
        except scraper._RateLimitedError as e:
            caught = e
    finally:
        restore_post(real)
    assert caught is not None
    assert caught.status_code == 429 and isinstance(caught.status_code, int)
    assert caught.retry_after == '無標頭，套用 300 秒'
    assert '429' in caught.message


def test_query_one_resource_403_non_json_raises_before_parse():
    # Phase 3：403 非 JSON body（json() 若被呼叫會拋 ValueError）仍須先拋限流例外，不得回 failure tuple
    class R:
        status_code = 403
        text = 'forbidden plain text body'

        def json(self):
            raise ValueError('no json here')

    real_post = scraper.requests.post
    scraper.requests.post = lambda *a, **k: R()
    caught = None
    try:
        try:
            scraper.query_one_resource(FakeDate(), 'Ct')
        except scraper._RateLimitedError as e:
            caught = e
    finally:
        scraper.requests.post = real_post
    assert caught is not None
    assert caught.status_code == 403
    assert '403' in caught.message and 'forbidden plain text body' not in caught.message
    assert '片段: ***' in caught.message


def test_unauthorized_stops_before_body_and_requires_manual_reset():
    from unittest.mock import patch

    now = 1_700_000_000.0
    for status in (401, 403):
        result = _main_http_case({'Retry-After': '0'}, fixed_time=now,
                                 status_code=status, body_unreadable=True)
        assert result['first_posts'] == 1 and result['second_posts'] == 0
        assert result['body_accesses'] == [] and result['closed_count'] == 1
        assert result['sends'] == []
        state = result['first_state']
        assert state['request_blocked'] == f'http_{status}'
        ok = [(True, None, None)] * 2
        code, sends, queries, _ = _main_exit_case(
            ok, True, seed_state=state, fixed_time=now + 86400)
        assert (code, sends, queries) == (7, [], [])
        del state['request_blocked']
        code, _, queries, _ = _main_exit_case(
            ok, True, seed_state=state, fixed_time=now + 86400)
        assert code == 0 and len(queries) == 2

    # 寫入失敗時只能保證本輪已停止，摘要與對外通知都須提示手動停機。
    with patch.object(scraper, 'save_state', return_value=False):
        result = _main_http_case({}, fixed_time=now, status_code=403,
                                 suppress_failure_alert=False, send_result=True)
    assert result['first_posts'] == 1 and result['second_posts'] == 2
    assert 'request_blocked' not in result['first_state']
    assert len(result['sends']) == 1
    for message in (result['stdout'], result['sends'][0]):
        assert '停用狀態無法確認，請立即停機' in message
        assert '已停用' not in message

    # 暫時性失敗時僅補寫狀態，未追加任何 HTTP 查詢。
    save = scraper.save_state
    attempts = []

    def transient(payload):
        attempts.append(payload)
        return len(attempts) > 1 and save(payload)

    with patch.object(scraper, 'save_state', side_effect=transient):
        result = _main_http_case({}, fixed_time=now, status_code=403,
                                 suppress_failure_alert=False, send_result=True)
    assert result['first_posts'] == 1 and result['second_posts'] == 0
    assert result['first_state']['request_blocked'] == 'http_403'
    assert '已停用查詢' in result['sends'][0]
    assert '停用狀態無法確認' not in result['stdout']


def test_http_stop_survives_broken_stdout_and_transient_state_write_failure():
    from itertools import product

    class BrokenOutput:
        def write(self, text):
            # Even the first diagnostic must follow an attempted save.
            assert attempts
            raise BrokenPipeError()

    now = 1_700_000_000.0
    update = scraper.update_state
    with io.TextIOWrapper(io.BytesIO(), encoding='ascii') as ascii_output:
        for status, output in product((401, 403, 429, 503), (BrokenOutput(), ascii_output)):
            attempts = []

            def transient(*args, **kwargs):
                attempts.append(status)
                if len(attempts) == 1:
                    raise OSError('temporary write failure')
                return update(*args, **kwargs)

            response = fake_resp({}, status, {'Retry-After': '7200'})
            with tempfile.TemporaryDirectory() as directory, \
                    patch.object(scraper, 'STATE_FILE', os.path.join(directory, 'state.json')), \
                    patch.object(scraper, 'time', types.SimpleNamespace(time=lambda: now)), \
                    patch.object(scraper, 'update_state', side_effect=transient), \
                    patch.object(scraper.requests, 'post', return_value=response) as post, \
                    patch.object(scraper, 'send_notification_text', return_value=False), \
                    contextlib.redirect_stdout(output):
                assert scraper.run_scraper(FUTURE, FUTURE)[1] == scraper.EXIT_TOTAL_FAILURE_UNALERTED
                state = scraper.load_state()
                assert state['rate_limit_until'] == now + 7200
                assert state['rate_limit_issued_at'] == now and state['rate_limit_extended'] is True
                assert state.get('request_blocked') == (f'http_{status}' if status in (401, 403) else None)
                assert scraper.run_scraper(FUTURE, FUTURE)[1] == scraper.EXIT_RATE_LIMITED_INCOMPLETE
                assert len(attempts) == 2 and post.call_count == 1


def test_http_stop_cli_preserves_exit_status_when_stdout_pipe_has_no_reader():
    script = f"""
import runpy, sys, types
from unittest.mock import patch
config = sys.modules['config'] = types.ModuleType('config')
config.START_DATE = config.END_DATE = {FUTURE!r}
config.TARGET_PRICE = 4000
response = types.SimpleNamespace(status_code=403, headers={{'Retry-After': '7200'}})
with patch('requests.post', return_value=response):
    runpy.run_module('scraper', run_name='__main__')
"""
    with tempfile.TemporaryDirectory() as directory:
        env = {k: v for k, v in os.environ.items() if not k.startswith('EZTRAVEL_')}
        env.update(PYTHONPATH=child_root(), EZTRAVEL_DATA_DIR=directory)
        env.pop('PYTHONUNBUFFERED', None)
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        try:
            result = subprocess.run([sys.executable, '-c', script], cwd=directory, env=env,
                                    stdout=write_fd, stderr=subprocess.PIPE, timeout=20)
        finally:
            os.close(write_fd)
        with open(os.path.join(directory, '.scraper_state.json'), encoding='utf-8') as handle:
            assert json.load(handle)['request_blocked'] == 'http_403'
        with open(os.path.join(directory, '.request_ledger.json'), encoding='utf-8') as handle:
            assert json.load(handle)['used'] == 1
        assert result.returncode == scraper.EXIT_TOTAL_FAILURE_UNALERTED, result.stderr


def test_http_stop_persistence_signal_survives_broken_stderr():
    class BrokenStderr:
        def write(self, text):
            raise BrokenPipeError()

    signal = scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_COOLDOWN_STATE_PERSIST_FAILED
    for status in (401, 403, 429, 503):
        with patch.object(scraper, 'update_state', side_effect=OSError) as save, \
                patch.object(os, 'write') as write, contextlib.redirect_stderr(BrokenStderr()):
            result = _main_http_case({'Retry-After': '7200'}, fixed_time=1_700_000_000.0,
                                     status_code=status)
        assert result['first_posts'] == 1 and save.call_count == 2
        write.assert_called_once_with(2, (signal + '\n').encode('ascii'))


def test_stop_state_persistence_retries_transient_write_failure_once_for_all_statuses():
    from unittest.mock import patch

    now = 1_700_000_000.0
    real_save = scraper.save_state
    for status in (401, 403, 429, 503):
        attempts = []
        stderr = io.StringIO()

        def fail_once(payload):
            attempts.append(copy.deepcopy(payload))
            if len(attempts) == 1:
                return False
            return real_save(payload)

        with patch.object(scraper, 'save_state', side_effect=fail_once), \
                contextlib.redirect_stderr(stderr):
            result = _main_http_case(
                {'Retry-After': '3600'}, fixed_time=now, status_code=status,
                suppress_failure_alert=False, send_result=False)

        assert len(attempts) == 2, (status, len(attempts))
        assert attempts[0] == attempts[1]
        assert result['first_posts'] == 1  # retry the local save, never the HTTP request
        assert result['second_posts'] == 0  # the successfully persisted stop prevents a later request
        assert result['first_code'] == 3  # existing unalerted-total-failure priority remains intact
        assert scraper.STOP_REASON_PREFIX + 'cooldown_state_persist_failed' not in stderr.getvalue()


def test_stop_state_persistent_write_failure_signals_for_all_statuses():
    from unittest.mock import patch

    now = 1_700_000_000.0
    for status in (401, 403, 429, 503):
        attempts = []
        stderr = io.StringIO()

        def always_fail(payload):
            attempts.append(copy.deepcopy(payload))
            return False

        with patch.object(scraper, 'save_state', side_effect=always_fail), \
                contextlib.redirect_stderr(stderr):
            result = _main_http_case(
                {'Retry-After': '3600'}, fixed_time=now, status_code=status,
                suppress_failure_alert=False, send_result=False)

        assert len(attempts) == 2, (status, len(attempts))
        assert attempts[0] == attempts[1]
        assert result['first_posts'] == 1  # failed local retries never repeat the HTTP query
        assert result['first_code'] == 3  # signal does not replace existing result precedence
        assert stderr.getvalue().splitlines().count(
            scraper.STOP_REASON_PREFIX + 'cooldown_state_persist_failed') == 1


def test_stop_state_persistence_failure_emits_signal_without_overriding_exit_priority():
    stop = scraper._RateLimitedError('limited', 429, None)
    cases = (
        (2, stop, True, 1),
        (3, stop, False, 1),
        (4, [(True, 3999.0, None), stop], False, 1),
        (7, [(True, 9999.0, None), stop], True, 0),
    )
    for expected_code, query_result, send_result, expected_sends in cases:
        stderr = []
        save_calls = []
        code, sends, _queries, _state = _main_exit_case(
            query_result, send_result, save_result=False,
            stderr_out=stderr, save_calls_out=save_calls)

        assert code == expected_code
        assert scraper.STOP_REASON_PREFIX + 'cooldown_state_persist_failed' in stderr[0]
        assert len(save_calls) >= 2  # the failed cooldown save receives exactly one retry
        assert save_calls[0] == save_calls[1]
        assert len(sends) == expected_sends


def test_extended_retry_after_stops_until_exact_deadline():
    from email.utils import formatdate
    now = 1_700_000_000.25
    for status, header, deadline in (
            (429, '7200', now + 7200),
            (503, formatdate(int(now) + 7200, usegmt=True), int(now) + 7200)):
        result = _main_http_case({'Retry-After': header}, fixed_time=now, status_code=status,
                                 suppress_failure_alert=False, send_result=True)
        state = result['first_state']
        assert state['rate_limit_until'] == deadline
        assert state['rate_limit_issued_at'] == now
        assert state['rate_limit_extended'] is True
        assert result['first_posts'] == 1 and result['second_posts'] == 0
        assert len(result['sends']) == 1  # 告警存檔不能清除長冷卻
        for when in (now - 1, now + 3600, deadline - 0.01, deadline):
            code, sends, queries, _ = _main_exit_case(
                [(True, None, None)] * 2, True, fixed_time=when, seed_state=state)
            assert (code, len(queries)) == ((0, 2) if when == deadline else (7, 0))
            assert not sends


def test_unrepresentable_retry_after_requires_manual_reset():
    now = 1_700_000_000.0
    at_limit = _main_http_case({'Retry-After': str(365 * 86400)}, fixed_time=now)
    assert 'request_blocked' not in at_limit['first_state']
    assert at_limit['first_state']['rate_limit_until'] == now + 365 * 86400
    for header in ('9' * 300, str(365 * 86400 + 1)):
        result = _main_http_case({'Retry-After': header}, fixed_time=now)
        state = result['first_state']
        assert state['request_blocked'] == 'retry_after_out_of_range'
        assert header not in result['stdout'] and header not in result['state_raw']
        code, sends, queries, _ = _main_exit_case(
            [(True, None, None)] * 2, True, seed_state=state, fixed_time=now + 366 * 86400)
        assert (code, sends, queries) == (7, [], [])


def test_query_one_resource_503_retry_after_sanitized():
    # Phase 3：503 的 Retry-After 顯示為已驗證套用秒數的固定格式（原文不回顯）
    real = with_mocked_post({'head': {'code': 0}, 'data': None}, 503, headers={'Retry-After': '120'})
    caught = None
    try:
        try:
            scraper.query_one_resource(FakeDate(), 'Ct')
        except scraper._RateLimitedError as e:
            caught = e
    finally:
        restore_post(real)
    assert caught is not None
    assert caught.status_code == 503
    assert caught.retry_after == '有標頭，套用 120 秒'
    assert caught.retry_after_seconds == 120


def test_query_one_resource_503_missing_headers_no_crash():
    # Phase 3：response 無 headers 屬性（fake_resp 預設）→ 無標頭套用預設 300 秒、不崩潰
    resp = fake_resp({'head': {'code': 0}, 'data': None}, 503)
    assert not hasattr(resp, 'headers')
    real = with_mocked_post({'head': {'code': 0}, 'data': None}, 503)
    caught = None
    try:
        try:
            scraper.query_one_resource(FakeDate(), 'Ct')
        except scraper._RateLimitedError as e:
            caught = e
    finally:
        restore_post(real)
    assert caught is not None
    assert caught.status_code == 503
    assert caught.retry_after == '無標頭，套用 300 秒'


def test_query_one_resource_stop_text_raising_snippet_safe():
    # Phase 3：stop 路徑不再讀 response.text（即使其 property 會拋例外亦不得被觸及），
    # 片段固定為 '***'，不得洩漏例外訊息；以旗標釘選 text 未被讀取。
    _text_reads = []

    class R:
        status_code = 429
        headers = {'Retry-After': '30'}

        @property
        def text(self):
            _text_reads.append(True)
            raise RuntimeError('text boom secretmarker')

        def json(self):
            raise AssertionError('json 不應在 stop 檢查前被呼叫')

    real_post = scraper.requests.post
    scraper.requests.post = lambda *a, **k: R()
    caught = None
    try:
        try:
            scraper.query_one_resource(FakeDate(), 'Ct')
        except scraper._RateLimitedError as e:
            caught = e
    finally:
        scraper.requests.post = real_post
    assert caught is not None
    assert caught.status_code == 429
    assert caught.retry_after == '有標頭，套用 30 秒'
    assert '***' in caught.message
    assert 'secretmarker' not in caught.message and 'text boom' not in caught.message
    assert _text_reads == [], '停輪路徑不得讀取 response.text'

    # --- Phase 1 串流分段（併入本函式，沿用還原模式；不改上方原 R 語意）---
    _stream_fixed = 1_700_000_000.0
    _Chunked = scraper.requests.exceptions.ChunkedEncodingError

    class TripwireResp:
        def __init__(self, status_code=200, headers=None, body=None, text_value='',
                     json_exc=None, close_raises=False, forbid_body=False):
            self.status_code = status_code
            self.headers = {} if headers is None else headers
            self._body = body
            self._text_value = text_value
            self._json_exc = json_exc
            self._close_raises = close_raises
            self._forbid_body = forbid_body
            self.text_accesses = 0
            self.content_accesses = 0
            self.json_calls = 0
            self.close_calls = 0
            self.closed = False

        @property
        def text(self):
            self.text_accesses += 1
            if self.closed:
                raise AssertionError('text 不應在 close 後存取')
            return self._text_value

        @property
        def content(self):
            self.content_accesses += 1
            if self.closed:
                raise AssertionError('content 不應在 close 後存取')
            return self._text_value.encode('utf-8') if isinstance(self._text_value, str) else self._text_value

        def json(self):
            self.json_calls += 1
            if self._forbid_body:
                raise AssertionError('body不應被讀')
            if self._json_exc is not None:
                raise self._json_exc
            return self._body

        def close(self):
            self.close_calls += 1
            self.closed = True
            if self._close_raises:
                raise RuntimeError('close boom marker')

    def _tripwire_run(resp):
        _kws = []

        def _fake_post(*a, **k):
            _kws.append(k)
            if k.get('stream') is not True:
                raise _Chunked('simulated transport body consume')
            return resp

        _real_post = scraper.requests.post
        _real_time = scraper.time
        scraper.requests.post = _fake_post
        scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _stream_fixed)
        try:
            try:
                return scraper.query_one_resource(FakeDate(), 'Ct'), None, _kws
            except Exception as e:
                return None, e, _kws
        finally:
            scraper.requests.post = _real_post
            scraper.time = _real_time

    # B/E1：停輪 429 Retry-After 120，body 零存取、close 恰一次、stream=True
    _e1 = TripwireResp(status_code=429, headers={'Retry-After': '120'}, forbid_body=True)
    _res, _caught, _kws = _tripwire_run(_e1)
    assert _res is None and isinstance(_caught, scraper._RateLimitedError), (_res, _caught)
    assert _caught.status_code == 429
    assert _caught.retry_after == '有標頭，套用 120 秒'
    assert _caught.retry_after_seconds == 120
    assert _caught.retry_after_deadline == _stream_fixed + 120
    assert _caught.retry_after_issued_at == _stream_fixed
    assert _e1.text_accesses == 0 and _e1.content_accesses == 0 and _e1.json_calls == 0
    assert _e1.close_calls == 1
    assert len(_kws) == 1 and _kws[0].get('stream') is True

    # B/E2：停輪 503 close 拋錯仍正確停輪，marker 不進訊息
    _e2 = TripwireResp(status_code=503, headers={'Retry-After': '60'}, forbid_body=True, close_raises=True)
    _res, _caught, _kws = _tripwire_run(_e2)
    assert _res is None and isinstance(_caught, scraper._RateLimitedError), (_res, _caught)
    assert _caught.status_code == 503
    assert _caught.retry_after == '有標頭，套用 60 秒'
    assert _caught.retry_after_seconds == 60
    assert _caught.retry_after_deadline == _stream_fixed + 60
    assert _caught.retry_after_issued_at == _stream_fixed
    assert _e2.closed is True and _e2.close_calls == 1
    assert 'close boom marker' not in _caught.message
    assert _e2.text_accesses == 0 and _e2.content_accesses == 0 and _e2.json_calls == 0

    present = TripwireResp(status_code=403, headers={'Retry-After': None}, forbid_body=True)
    _, refusal, _ = _tripwire_run(present)
    assert refusal.retry_after == '有標頭，套用 300 秒'
    assert refusal.retry_after_evidence == 'unreadable'
    assert refusal.retry_after_clamped is None

    # B/E8：停輪 429 headers.get 拋 RuntimeError → 無標頭預設 300 秒，body 零存取、close 恰一次
    class _BadHeaders:
        def get(self, *a, **k):
            raise RuntimeError('headers boom marker')

    _e8 = TripwireResp(status_code=429, headers=_BadHeaders(), forbid_body=True)
    _res, _caught, _kws = _tripwire_run(_e8)
    assert _res is None and isinstance(_caught, scraper._RateLimitedError), (_res, _caught)
    assert _caught.status_code == 429
    assert _caught.retry_after == '無標頭，套用 300 秒'
    assert _caught.retry_after_seconds == 300
    assert _caught.retry_after_deadline == _stream_fixed + 300
    assert _caught.retry_after_issued_at == _stream_fixed
    assert _e8.text_accesses == 0 and _e8.content_accesses == 0 and _e8.json_calls == 0
    assert _e8.close_calls == 1

    # B/E7：無 close 的舊 fake（fake_resp 形狀）200 與 429 結果與有 close 相同、不崩
    _e7_body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 4500}]}]}}
    _e7_ok = fake_resp(_e7_body, 200)
    assert getattr(_e7_ok, 'close', None) is None
    _res, _caught, _kws = _tripwire_run(_e7_ok)
    assert _caught is None and _res[0] is True and _res[1] == 4500.0 and _res[2] is None, (_res, _caught)
    _e7_stop = fake_resp('limited', 429, headers={'Retry-After': '120'})
    assert getattr(_e7_stop, 'close', None) is None
    _res, _caught, _kws = _tripwire_run(_e7_stop)
    assert _res is None and isinstance(_caught, scraper._RateLimitedError), (_res, _caught)
    assert _caught.status_code == 429 and _caught.retry_after_seconds == 120
    assert _caught.retry_after_deadline == _stream_fixed + 120
    assert _caught.retry_after_issued_at == _stream_fixed

    # C：可讀分支 close 矩陣（成功路徑預捕獲 text 一次且在 close 前：
    # TripwireResp 在 closed 後存取 text/content 會拋 AssertionError，自證順序）
    _success_body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 4500}]}]}}
    _success_text = json.dumps(_success_body)

    # C/E3：200 合法 JSON 價格 4500
    _e3 = TripwireResp(200, {}, body=_success_body, text_value=_success_text)
    _res, _caught, _kws = _tripwire_run(_e3)
    assert _caught is None and _res[0] is True and _res[1] == 4500.0 and _res[2] is None, (_res, _caught)
    assert _e3.close_calls == 1 and _e3.json_calls == 1 and _e3.text_accesses == 1
    assert len(_kws) == 1 and _kws[0].get('stream') is True

    # C/E4：500 合法 JSON 含 snippet 標記
    _e4 = TripwireResp(500, {}, body={'head': {'code': 0}, 'data': {}}, text_value='SNIPPET500MARKER plain error body')
    _res, _caught, _kws = _tripwire_run(_e4)
    assert _caught is None and _res[0] is False and _res[1] is None, (_res, _caught)
    assert '500' in _res[2] and 'SNIPPET500MARKER' in _res[2], _res
    assert _e4.close_calls == 1 and _e4.text_accesses == 1

    # C/E5：200 json() 拋 ValueError 且 text 含標記
    _e5 = TripwireResp(200, {}, text_value='BADJSONMARKER not json', json_exc=ValueError('not json'))
    _res, _caught, _kws = _tripwire_run(_e5)
    assert _caught is None and _res[0] is False and _res[1] is None, (_res, _caught)
    assert '不是 JSON' in _res[2] and 'BADJSONMARKER' in _res[2], _res
    assert _e5.close_calls == 1 and _e5.text_accesses == 1

    # C/E6：json() 拋 RuntimeError
    _e6 = TripwireResp(200, {}, text_value='whatever', json_exc=RuntimeError('parse boom marker'))
    _res, _caught, _kws = _tripwire_run(_e6)
    assert _caught is None and _res[0] is False and _res[1] is None, (_res, _caught)
    assert '回應解析失敗' in _res[2] and 'RuntimeError' in _res[2], _res
    assert _e6.close_calls == 1 and _e6.text_accesses == 0

    # C/E12：200 head.code 非 0（代表 close 後出口）
    _e12_body = {'head': {'code': 12345, 'message': 'oops'}, 'data': {'routings': []}}
    _e12 = TripwireResp(200, {}, body=_e12_body, text_value=json.dumps(_e12_body))
    _res, _caught, _kws = _tripwire_run(_e12)
    assert _caught is None and _res[0] is False and _res[1] is None, (_res, _caught)
    assert '12345' in _res[2], _res
    assert _e12.close_calls == 1 and _e12.text_accesses == 1

    # C/E13：200 正常 close 拋錯仍成功
    _e13 = TripwireResp(200, {}, body=_success_body, text_value=_success_text, close_raises=True)
    _res, _caught, _kws = _tripwire_run(_e13)
    assert _caught is None and _res[0] is True and _res[1] == 4500.0 and _res[2] is None, (_res, _caught)
    assert _e13.close_calls == 1

    # C：_close_quietly 單位斷言（皆不拋才算過）
    scraper._close_quietly(None)
    scraper._close_quietly(object())

    class _NonCallableClose:
        close = 123

    scraper._close_quietly(_NonCallableClose())

    class _ClosePropBoom:
        @property
        def close(self):
            raise RuntimeError('close prop boom')

    scraper._close_quietly(_ClosePropBoom())

    class _CloseBoom:
        def close(self):
            raise RuntimeError('close boom marker')

    scraper._close_quietly(_CloseBoom())

    # D：Adapter 層（monkeypatch HTTPAdapter.send，try/finally 還原原方法）
    def _adapter_run(make_raw, status_code, headers_dict):
        _seen = []
        _holder = {}
        _real_adapter_send = scraper.requests.adapters.HTTPAdapter.send
        _real_time_ad = scraper.time

        def _fake_send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
            _seen.append(stream)
            _raw = make_raw()
            _holder['raw'] = _raw
            _resp = scraper.requests.Response()
            _resp.status_code = status_code
            _resp.headers = scraper.requests.structures.CaseInsensitiveDict(headers_dict)
            _resp.raw = _raw
            _resp.encoding = 'utf-8'
            _resp.url = request.url
            _resp.request = request
            return _resp

        scraper.requests.adapters.HTTPAdapter.send = _fake_send
        scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _stream_fixed)
        try:
            try:
                return scraper.query_one_resource(FakeDate(), 'Ct'), None, _seen, _holder.get('raw')
            except Exception as e:
                return None, e, _seen, _holder.get('raw')
        finally:
            scraper.requests.adapters.HTTPAdapter.send = _real_adapter_send
            scraper.time = _real_time_ad

    _real_adapter_send_outer = scraper.requests.adapters.HTTPAdapter.send

    # D/E9：broken-raw 429（stream/read 皆拋 ChunkedEncodingError，停輪不讀 body）
    class _BrokenRaw:
        def __init__(self):
            self.headers = {}
            self.read_calls = 0
            self.closed = False
            self.released = False

        def stream(self, chunk_size, decode_content=True):
            self.read_calls += 1
            raise _Chunked('simulated transport body consume')

        def read(self, *a, **k):
            self.read_calls += 1
            raise _Chunked('simulated transport body consume')

        def close(self):
            self.closed = True

        def release_conn(self):
            self.released = True

    _res, _caught, _seen, _raw = _adapter_run(lambda: _BrokenRaw(), 429, {'Retry-After': '120'})
    assert scraper.requests.adapters.HTTPAdapter.send is _real_adapter_send_outer
    assert _seen and _seen[0] is True, _seen
    assert _res is None and isinstance(_caught, scraper._RateLimitedError), (_res, _caught)
    assert _caught.status_code == 429
    assert _caught.retry_after_seconds == 120
    assert _caught.retry_after_deadline == _stream_fixed + 120
    assert _caught.retry_after_issued_at == _stream_fixed
    assert _raw is not None and _raw.read_calls == 0 and _raw.closed is True

    # D/E10：BytesIO 子類 200 合法 JSON（已消費路徑走 release_conn）
    class _BytesIORaw(io.BytesIO):
        def __init__(self, data):
            super().__init__(data)
            self.released = False
            self.closed_flag = False

        def release_conn(self):
            self.released = True

        def close(self):
            self.closed_flag = True
            super().close()

    _e10_data = json.dumps(_success_body).encode('utf-8')
    _res, _caught, _seen, _raw = _adapter_run(lambda: _BytesIORaw(_e10_data), 200, {})
    assert scraper.requests.adapters.HTTPAdapter.send is _real_adapter_send_outer
    assert _seen and _seen[0] is True, _seen
    assert _caught is None and _res[0] is True and _res[1] == 4500.0 and _res[2] is None, (_res, _caught)
    assert _raw is not None and _raw.released is True

    # E/E11：Main 兩輪 body_unreadable（首輪 stream 取得 headers 即停輪落盤、次輪冷卻內零 post）
    _e11 = _main_http_case({'Retry-After': '120'}, fixed_time=_stream_fixed, body_unreadable=True)
    assert _e11['first_posts'] == 1, _e11
    assert _e11['first_state']['rate_limit_until'] == _stream_fixed + 120, _e11['first_state']
    assert _e11['first_state']['rate_limit_issued_at'] == _stream_fixed, _e11['first_state']
    assert _e11['second_posts'] == 0, _e11
    assert _e11['second_code'] == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE, _e11
    assert _e11['sends'] == [], _e11
    assert _e11['stream_flags'] and _e11['stream_flags'][0] is True, _e11
    assert _e11['closed_count'] >= 1, _e11
    assert _e11['body_accesses'] == [], _e11


def test_query_one_resource_500_502_remain_failure_tuples():
    # Phase 3：500/502 非 stop 狀態，維持既有 failure tuple 語意（不得拋限流例外）
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [{'price': 4500}]}]}}
    real = with_mocked_post(body, 500)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None and err is not None and '500' in err

    real = with_mocked_post('NOT_JSON_BODY_502', 502)
    try:
        ok, price, err = scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)
    assert ok is False and price is None and err is not None and '502' in err


def test_main_rate_limited_first_query_total_failure_code2():
    # Phase 3：第一筆即 429 → 立即停止（queries==1）、全滅告警送出一次、code 2（不被 7 蓋過）；
    # 冷卻種入後同情境 → code 2、sends==[]
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    code, sends, queries, state = _main_exit_case([stop], True)
    assert code == 2
    assert len(queries) == 1
    assert len(sends) == 1
    assert '全部查詢失敗' in sends[0]
    assert '429' in sends[0] and FUTURE in sends[0]
    code, sends, queries, state = _main_exit_case([stop], True, seed_last_alert=True)
    assert code == 2
    assert sends == []
    assert len(queries) == 1


def test_main_rate_limited_day2_first_resource_code7_no_notify():
    # Phase 3：day1 兩來源 ok-empty、day2 第一來源 429 → queries==3、code 7、無通知、無已通知鍵
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    code, sends, queries, state = _main_exit_case(
        [(True, None, None), (True, None, None), stop], True,
        start_date=FUTURE, end_date=FUTURE2)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 3
    assert sends == []
    assert not state.get('notified')


def test_main_rate_limited_day2_stop_day3_not_queried():
    # Round-2 Phase 5 [BLOCKING]：外層 `if stopped: break` 判別測試——3 天範圍、
    # day1 兩來源 ok-empty、day2 第一來源（Ct）429、其後 would-be 查詢皆成功，
    # 外層 break 必須使 day3 完全不查（queries 恰 3 筆且日期/來源相符）。
    # _main_exit_case 的 fake_query 每次呼叫先把 (date, rt) 記入 queries 再取序列，
    # 故移除外層 break 時耗盡序列後的 reuse-last 也無法遮掩：queries 長度與內容必變。
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    _d0 = datetime.strptime(FUTURE, '%Y-%m-%d')
    _dates = [(_d0 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(3)]
    out = []
    code, sends, queries, state = _main_exit_case(
        [(True, None, None), (True, None, None), stop,
         (True, None, None), (True, None, None), (True, None, None)],
        True, start_date=_dates[0], end_date=_dates[2], stdout_out=out)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 3
    assert [(d.strftime('%Y-%m-%d'), rt) for d, rt in queries] == [
        (_dates[0], 'Ct'), (_dates[0], 'EzTravel'), (_dates[1], 'Ct')]
    assert sends == []
    assert not state.get('notified')
    _coverage = _coverage_tuple(out[0])
    assert _coverage == (1, 0, 0, 2)
    assert sum(_coverage) == 3


def test_main_rate_limited_day2_after_cheap_day1_code7_notified():
    # Phase 3：day1 第一來源便宜 3999（第二來源 ok-empty）、day2 429 → queries==3、day1 已通知並標記、code 7
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    code, sends, queries, state = _main_exit_case(
        [(True, 3999.0, None), (True, None, None), stop], True,
        start_date=FUTURE, end_date=FUTURE2)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 3
    assert len(sends) == 1 and FUTURE in sends[0]
    assert state.get('notified', {}).get(scraper.dedup_key(FUTURE)) == 3999.0


def test_main_rate_limited_same_day_cheap_then_429_code7_notified():
    # Phase 3：同日第一來源便宜 3999、第二來源 429 → day_min 保留並通知標記、queries==2、code 7
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    code, sends, queries, state = _main_exit_case(
        [(True, 3999.0, None), stop], True)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 2
    assert len(sends) == 1
    assert state.get('notified', {}).get(scraper.dedup_key(FUTURE)) == 3999.0


def test_main_rate_limited_stop_cheap_undelivered_code4():
    # Phase 3：stop 後便宜票送出失敗（send False）→ code 4 優先於 7、不標記已通知
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    code, sends, queries, state = _main_exit_case(
        [(True, 3999.0, None), stop], False)
    assert code == 4 == scraper.EXIT_CHEAP_UNDELIVERED
    assert len(queries) == 2
    assert len(sends) == 1
    assert not state.get('notified')


def test_parse_retry_after_cooldown_seconds_delta_httpdate_and_clamps():
    # B1：Retry-After 解析——delta-seconds 與 HTTP-date、夾限 [0, 365 天]、缺失/不可解析套用預設 300
    from datetime import timezone as _timezone
    from email.utils import format_datetime as _format_datetime
    assert scraper.LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS == 3600
    assert scraper.RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS == 300
    _now = 1_700_000_000.0
    parse = scraper._parse_retry_after_cooldown_seconds
    assert parse('120', _now) == 120
    assert parse('0', _now) == 0
    # RFC delta-seconds 非負：負非零值視為無效而保守套用預設 300（非夾至 0）；'-0' 量值為零仍為 0。
    assert parse('-30', _now) == 300
    assert parse('-0', _now) == 0
    assert parse('7200', _now) == 7200
    assert parse(45, _now) == 45
    assert parse(7200, _now) == 7200
    assert parse(10**400, _now) == 365 * 86400  # 超大整數先以整數比較夾限，不因 float 溢位套用預設 300
    assert parse(-10**400, _now) == 300  # 超大負整數為負非零無效值（非夾下限 0）
    assert parse(None, _now) == 300
    assert parse('', _now) == 300
    assert parse('garbage', _now) == 300
    assert parse('120.5', _now) == 300  # 非 delta-seconds 整數、非 HTTP-date → 預設
    _future_http_date = _format_datetime(
        datetime.fromtimestamp(_now + 180, tz=_timezone.utc), usegmt=True)
    assert parse(_future_http_date, _now) == 180
    _past_http_date = _format_datetime(
        datetime.fromtimestamp(_now - 60, tz=_timezone.utc), usegmt=True)
    assert parse(_past_http_date, _now) == 0  # 已過去的日期夾限為 0
    _far_http_date = _format_datetime(
        datetime.fromtimestamp(_now + 7200, tz=_timezone.utc), usegmt=True)
    assert parse(_far_http_date, _now) == 7200


def test_rate_limit_cooldown_persisted_and_second_round_zero_queries():
    # B1(a)：429／403 帶 Retry-After: 120 → 停輪後 rate_limit_until 落盤 ≈ now+120；
    # 同一狀態檔第二輪 main 在冷卻內 → 查詢呼叫數 0、exit 7、印出剩餘冷卻秒數
    import time as _time_mod
    for _status in (429, 403):
        _tmpdir = tempfile.mkdtemp()
        _state_path = os.path.join(_tmpdir, 'state.json')
        _fixed = _time_mod.time()
        # 明確給定已驗證配對（issued=_fixed）：手建推導的 issued 會晚於 _fixed 數微秒，
        # 第二輪以 _fixed 執行將落入 Phase 2「now<issued 回撥」分支而非剩餘秒數分支。
        _stop = scraper._RateLimitedError(
            f'HTTP {_status} 限流/拒絕停止（Retry-After: 120，片段: limited）', _status, '120',
            retry_after_seconds=120, retry_after_deadline=_fixed + 120,
            retry_after_issued_at=_fixed, retry_after_clamped=False)
        _code1, _sends1, _queries1, _state1 = _main_exit_case(
            [_stop], True, fixed_time=_fixed, shared_state_path=_state_path)
        assert len(_queries1) == 1, _status
        assert 'rate_limit_until' in _state1, (_status, _state1)
        assert abs(_state1['rate_limit_until'] - (_fixed + 120)) < 5, (_status, _state1)
        assert stat.S_IMODE(os.stat(_state_path).st_mode) == 0o600, _status  # 落盤維持 0600
        _stdout2 = []
        _code2, _sends2, _queries2, _state2 = _main_exit_case(
            [(True, 9999.0, None)], True, fixed_time=_fixed,
            shared_state_path=_state_path, stdout_out=_stdout2)
        assert _code2 == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE, _status
        assert _queries2 == [], _status
        assert _sends2 == [], _status
        if _status == 403:
            assert 'request_blocked' in _stdout2[0]
        else:
            assert '120' in _stdout2[0] and '冷卻' in _stdout2[0], (_status, _stdout2)
        shutil.rmtree(_tmpdir, ignore_errors=True)


def test_rate_limit_cooldown_http_date_format_persisted():
    # B1(b)：HTTP-date 格式 Retry-After（未來 180 秒格式化字串）同樣落盤生效且小於夾限上限
    import time as _time_mod
    from datetime import timezone as _timezone
    from email.utils import format_datetime as _format_datetime
    _tmpdir = tempfile.mkdtemp()
    _state_path = os.path.join(_tmpdir, 'state.json')
    _fixed = _time_mod.time()
    _http_date = _format_datetime(
        datetime.fromtimestamp(_fixed + 180, tz=_timezone.utc), usegmt=True)
    _stop = scraper._RateLimitedError(
        f'HTTP 429 限流/拒絕停止（Retry-After: {_http_date}，片段: limited）', 429, _http_date)
    _code1, _sends1, _queries1, _state1 = _main_exit_case(
        [_stop], True, fixed_time=_fixed, shared_state_path=_state_path)
    assert len(_queries1) == 1
    assert 'rate_limit_until' in _state1
    # 精確斷言（不使用 ±5 容差）：HTTP-date 字串只有整數秒精度，格式化結果的
    # epoch 為 int(_fixed + 180)；落盤 deadline 必須恰為該日期 epoch。
    assert _state1['rate_limit_until'] == float(int(_fixed + 180)), _state1
    assert _state1['rate_limit_until'] < _fixed + scraper.RATE_LIMIT_MAX_COOLDOWN_SECONDS + 5
    _code2, _sends2, _queries2, _state2 = _main_exit_case(
        [(True, 9999.0, None)], True, fixed_time=_fixed, shared_state_path=_state_path)
    assert _code2 == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries2 == []
    assert _sends2 == []
    shutil.rmtree(_tmpdir, ignore_errors=True)


def test_rate_limit_missing_retry_after_503_uses_default_cooldown():
    # B1(c)：缺 Retry-After 的 503 → 套用預設冷卻（300 秒）落盤，第二輪冷卻內零查詢 exit 7
    import time as _time_mod
    _tmpdir = tempfile.mkdtemp()
    _state_path = os.path.join(_tmpdir, 'state.json')
    _fixed = _time_mod.time()
    _stop = scraper._RateLimitedError(
        'HTTP 503 限流/拒絕停止（Retry-After: 無，片段: unavailable）', 503, None)
    _code1, _sends1, _queries1, _state1 = _main_exit_case(
        [_stop], True, fixed_time=_fixed, shared_state_path=_state_path)
    assert len(_queries1) == 1
    assert 'rate_limit_until' in _state1
    assert abs(_state1['rate_limit_until']
               - (_fixed + scraper.RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS)) < 5, _state1
    _code2, _sends2, _queries2, _state2 = _main_exit_case(
        [(True, 9999.0, None)], True, fixed_time=_fixed, shared_state_path=_state_path)
    assert _code2 == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries2 == []
    shutil.rmtree(_tmpdir, ignore_errors=True)


def test_rate_limit_cooldown_expired_allows_queries():
    # B1(d)：rate_limit_until 已到期（過去時間戳種入狀態）→ 恢復正常查詢（2 次，1 天 × 2 來源）、exit 0
    import time as _time_mod
    _fixed = _time_mod.time()
    _code, _sends, _queries, _state = _main_exit_case(
        (True, 9999.0, None), True, fixed_time=_fixed,
        seed_state={'rate_limit_until': _fixed - 10})
    assert _code == 0
    assert _sends == []
    assert len(_queries) == 2
    # 釘選語意：過期值保留在狀態檔內（本情境無後續存檔路徑），僅由冷卻檢查忽略，
    # 不因到期而阻擋查詢，之後由更新的冷卻值透過 merge max 前進/覆蓋。
    assert _state.get('rate_limit_until') == _fixed - 10


def test_rate_limit_cooldown_far_future_unverifiable_stops_queries():
    # An until-only active deadline beyond the legacy limit may have lost an extended
    # marker/pair, so it must stop for operator repair instead of being self-healed.
    import time as _time_mod
    _fixed = _time_mod.time()
    _stderr = []
    _code, _sends, _queries, _state = _main_exit_case(
        (True, 9999.0, None), True, fixed_time=_fixed,
        seed_state={'rate_limit_until': _fixed + 10**9}, stderr_out=_stderr)
    assert _code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _sends == []
    assert _queries == []
    assert _state['rate_limit_until'] == _fixed + 10**9
    assert _stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
    # B1(d2) 邊界釘選（併入本函式，維持總數）：恰 3600 秒仍有效 → exit 7、零查詢、零通知；
    # fixed_time 凍結時鐘使剩餘恰為 3600（`>` 誤改 `>=` 時本段應變紅：會誤判過遠而照常查詢）。
    assert scraper.LEGACY_RATE_LIMIT_MAX_COOLDOWN_SECONDS == 3600
    _stdout3600 = []
    _code, _sends, _queries, _state = _main_exit_case(
        (True, 9999.0, None), True, fixed_time=_fixed,
        seed_state={'rate_limit_until': _fixed + 3600}, stdout_out=_stdout3600)
    assert _code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries == []
    assert _sends == []
    # 3601 seconds without an extended pair is unverifiable, not a safe legacy expiry.
    _stderr3601 = []
    _code, _sends, _queries, _state = _main_exit_case(
        (True, 9999.0, None), True, fixed_time=_fixed,
        seed_state={'rate_limit_until': _fixed + 3601}, stderr_out=_stderr3601)
    assert _code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _sends == []
    assert _queries == []
    assert _stderr3601 == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']


def test_rate_limit_cooldown_far_future_state_refuses_queries_and_merge():
    # A far-future until-only state is not safely repairable by a regular merge:
    # refuse the run and preserve the possible active cooldown for operator repair.
    import time as _time_mod
    _tmpdir = tempfile.mkdtemp()
    _state_path = os.path.join(_tmpdir, 'state.json')
    _fixed = _time_mod.time()
    _stderr = []
    _code1, _sends1, _queries1, _state1 = _main_exit_case(
        [(True, 9999.0, None)], True, fixed_time=_fixed, shared_state_path=_state_path,
        seed_state={'rate_limit_until': _fixed + 10**9}, stderr_out=_stderr)
    assert _code1 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries1 == []
    assert _state1['rate_limit_until'] == _fixed + 10**9
    assert _stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
    _code2, _sends2, _queries2, _state2 = _main_exit_case(
        [(True, 9999.0, None)], True, fixed_time=_fixed,
        shared_state_path=_state_path)
    assert _code2 == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries2 == [], _queries2
    assert _sends2 == [], _sends2
    shutil.rmtree(_tmpdir, ignore_errors=True)


def test_rate_limit_cooldown_merge_not_lost_by_notified_update():
    # B1(e)：冷卻落盤後再經 notified 更新路徑存檔，rate_limit_until 仍在且不被舊快照降低；
    # 本輪便宜票已通知（notified 落盤）後遇限流，兩者須同時存在於狀態檔
    import time as _time_mod
    _tmpdir = tempfile.mkdtemp()
    _state_path = os.path.join(_tmpdir, 'state.json')
    _fixed = _time_mod.time()
    _stop = scraper._RateLimitedError(
        'HTTP 429 限流/拒絕停止（Retry-After: 120，片段: limited）', 429, '120')
    _code, _sends, _queries, _state = _main_exit_case(
        [(True, 3999.0, None), _stop], True, fixed_time=_fixed,
        shared_state_path=_state_path)
    assert _code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _state.get('notified', {}).get(scraper.dedup_key(FUTURE)) == 3999.0
    assert 'rate_limit_until' in _state
    _until = _state['rate_limit_until']
    assert abs(_until - (_fixed + 120)) < 5, _state
    # 之後 notified-only 更新（既有便宜票落盤路徑形狀）不得吞掉冷卻欄位
    _real_state = scraper.STATE_FILE
    scraper.STATE_FILE = _state_path
    try:
        assert scraper.save_state({'version': 2, 'notified': {scraper.dedup_key(FUTURE2): 3000.0}}) is True
        with open(_state_path, 'r', encoding='utf-8') as _f:
            _merged = json.load(_f)
        assert _merged.get('rate_limit_until') == _until
        assert _merged['notified'][scraper.dedup_key(FUTURE)] == 3999.0
        assert _merged['notified'][scraper.dedup_key(FUTURE2)] == 3000.0
        # 舊快照較低的 rate_limit_until 不得降低已落盤冷卻（merge 取 max）
        assert scraper.save_state({'rate_limit_until': _until - 100}) is True
        with open(_state_path, 'r', encoding='utf-8') as _f:
            _merged = json.load(_f)
        assert _merged.get('rate_limit_until') == _until
        # 較新的冷卻值仍可前進（merge 取 max 的另一方向）
        assert scraper.save_state({'rate_limit_until': _until + 100}) is True
        with open(_state_path, 'r', encoding='utf-8') as _f:
            _merged = json.load(_f)
        assert _merged.get('rate_limit_until') == _until + 100
        # Invalid active safety fields may not be self-healed by a locked merge.
        for _bad_state in ({'rate_limit_until': 'bogus'},
                           {'rate_limit_until': _fixed + 3601}):
            with open(_state_path, 'w', encoding='utf-8') as _f:
                json.dump(_bad_state, _f)
            with open(_state_path, 'rb') as _f:
                _before = _f.read()
            assert scraper.save_state({'version': 2, 'notified': {scraper.dedup_key(FUTURE): 3999.0}}) is False
            with open(_state_path, 'rb') as _f:
                assert _f.read() == _before
        # 邊界釘選（併入本函式，維持總數）：merge 兩側過濾／恰上限／兩側皆逾限 pop。
        # 直呼 save_state 路徑，並同步 patch scraper.time 為固定時鐘，避免真實時鐘
        # epsilon 使恰 3600 邊界漂移（`>` 誤改 `>=` 時 (d) 應變紅）。
        # _fixed_merge 取整數 epoch，使 +3600／+3601／+120 的差值在浮點下精確。
        _real_time_rl = scraper.time
        _fixed_merge = float(int(_fixed))
        scraper.time = types.SimpleNamespace(
            sleep=lambda s: None, time=lambda: _fixed_merge)
        try:
            # (a) 磁碟側遠期 until-only 可能是遺失 marker/pair，merge 必須拒絕且保留原檔。
            with open(_state_path, 'w', encoding='utf-8') as _f:
                json.dump({'rate_limit_until': _fixed_merge + 10**9}, _f)
            with open(_state_path, 'rb') as _f:
                _before = _f.read()
            assert scraper.save_state({'rate_limit_until': _fixed_merge + 120}) is False
            with open(_state_path, 'rb') as _f:
                assert _f.read() == _before
            # (b) 存檔側遠期逾限 + 磁碟側合法 → 合法值（存檔側壞快照被過濾、不覆蓋）
            with open(_state_path, 'w', encoding='utf-8') as _f:
                json.dump({'rate_limit_until': _fixed_merge + 120}, _f)
            assert scraper.save_state({'rate_limit_until': _fixed_merge + 10**9}) is True
            with open(_state_path, 'r', encoding='utf-8') as _f:
                _merged = json.load(_f)
            assert _merged.get('rate_limit_until') == _fixed_merge + 120, _merged
            # (c) 已到期的 legacy deadline is safe; the incoming far-future candidate is ignored.
            with open(_state_path, 'w', encoding='utf-8') as _f:
                json.dump({'rate_limit_until': _fixed_merge - 1}, _f)
            assert scraper.save_state({'rate_limit_until': _fixed_merge + 10**9}) is True
            with open(_state_path, 'r', encoding='utf-8') as _f:
                _merged = json.load(_f)
            assert _merged.get('rate_limit_until') == _fixed_merge - 1, _merged
            # (d) 恰 3600 一側不被過濾、與合法值取 max → 3600（磁碟側恰上限）
            with open(_state_path, 'w', encoding='utf-8') as _f:
                json.dump({'rate_limit_until': _fixed_merge + 3600}, _f)
            assert scraper.save_state({'rate_limit_until': _fixed_merge + 120}) is True
            with open(_state_path, 'r', encoding='utf-8') as _f:
                _merged = json.load(_f)
            assert _merged.get('rate_limit_until') == _fixed_merge + 3600, _merged
            # (d 反向) 存檔側恰 3600 不被過濾、與磁碟側合法值取 max → 3600
            with open(_state_path, 'w', encoding='utf-8') as _f:
                json.dump({'rate_limit_until': _fixed_merge + 120}, _f)
            assert scraper.save_state({'rate_limit_until': _fixed_merge + 3600}) is True
            with open(_state_path, 'r', encoding='utf-8') as _f:
                _merged = json.load(_f)
            assert _merged.get('rate_limit_until') == _fixed_merge + 3600, _merged
        finally:
            scraper.time = _real_time_rl
    finally:
        scraper.STATE_FILE = _real_state
        shutil.rmtree(_tmpdir, ignore_errors=True)


def test_rate_limit_cooldown_save_failed_exit_priority_pinned():
    # B1(g)：落盤失敗（save_result=False）時 exit 優先序不變：全掛已告警→2、未告警→3、
    # 便宜票未送達→4、一般限流停輪→7。harness 語意（_main_exit_case）：save_result 非 None 時
    # save_state 被 stub 為恆回該值且不落盤——故同 stub 同時令冷卻落盤（停輪）、告警冷卻
    # （全掛已送達）與去重（便宜票已送達批次）存檔皆失敗。各情境選擇能證明「冷卻落盤失敗」
    # 的一路徑：皆斷言 stdout 含「限流冷卻落盤失敗」且狀態檔無 rate_limit_until；
    # 情境 2 的告警存檔亦失敗——以 sends==1 區分其 2 係告警已送達分支設定（送達後存檔
    # 回傳值不改變 2，既有 test_main_exit_total_failure_alert_sent_save_failed_still_2 已釘）；
    # 情境 3／4 選送出失敗路徑（未送出不觸發告警／去重存檔），全輪僅冷卻存檔失敗，隔離最乾淨；
    # 情境 7 無全掛無便宜票，全輪亦僅冷卻存檔失敗。
    _stop = scraper._RateLimitedError(
        'HTTP 429 限流/拒絕停止（Retry-After: 120，片段: limited）', 429, '120')
    # 情境 2：首筆即限流停輪 + 全掛告警送出 → 2（不被停輪 7 蓋過，儘管冷卻與告警存檔皆失敗）
    _out = []
    _code, _sends, _queries, _state = _main_exit_case(
        [_stop], True, save_result=False, stdout_out=_out)
    assert _code == 2 == scraper.EXIT_TOTAL_FAILURE_ALERTED
    assert len(_queries) == 1 and len(_sends) == 1 and '全部查詢失敗' in _sends[0]
    assert '限流冷卻落盤失敗' in _out[0] and 'rate_limit_until' not in _state, _out
    # 情境 3：首筆即限流停輪 + 全掛告警未送出 → 3（優先於 7）
    _out = []
    _code, _sends, _queries, _state = _main_exit_case(
        [_stop], False, save_result=False, stdout_out=_out)
    assert _code == 3 == scraper.EXIT_TOTAL_FAILURE_UNALERTED
    assert len(_queries) == 1 and len(_sends) == 1
    assert '限流冷卻落盤失敗' in _out[0] and 'rate_limit_until' not in _state, _out
    # 情境 4：同日便宜票後限流停輪、便宜票通知未送達 → 4（優先於 7；未送出不觸發去重存檔）
    _out = []
    _code, _sends, _queries, _state = _main_exit_case(
        [(True, 3999.0, None), _stop], False, save_result=False, stdout_out=_out)
    assert _code == 4 == scraper.EXIT_CHEAP_UNDELIVERED
    assert len(_queries) == 2 and len(_sends) == 1
    assert '限流冷卻落盤失敗' in _out[0] and 'rate_limit_until' not in _state, _out
    assert not _state.get('notified')
    # 情境 7：day1 兩來源 ok-empty、day2 首來源限流停輪（無全掛、無便宜票）→ 7 不變
    _out = []
    _code, _sends, _queries, _state = _main_exit_case(
        [(True, None, None), (True, None, None), _stop], True,
        save_result=False, start_date=FUTURE, end_date=FUTURE2, stdout_out=_out)
    assert _code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(_queries) == 3 and _sends == []
    assert '限流冷卻落盤失敗' in _out[0] and 'rate_limit_until' not in _state, _out


def test_main_http500_sequence_continues_no_stop_code0():
    # Phase 3：500 為一般 failure tuple（非例外）→ 不停止，day1 Ct 失敗/Ez ok-empty、day2 ok-empty，4 筆全跑、code 0
    code, sends, queries, state = _main_exit_case(
        [(False, None, 'HTTP 500，回應狀態非 2xx'), (True, None, None), (True, None, None), (True, None, None)],
        True, start_date=FUTURE, end_date=FUTURE2)
    assert code == 0
    assert sends == []
    assert len(queries) == 4


def _query_entries_tuple(entries):
    # Stage 4 新增查詢測試共用：以 entries 為單一 routing 的 prices 回傳完整 tuple
    # （不共用舊 mega 測試內會 assert ok 的 _query_price，允許成功單條與 fallback 兩種寫法）
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': entries}]}}
    real = with_mocked_post(body)
    try:
        return scraper.query_one_resource(FakeDate(), 'Ct')
    finally:
        restore_post(real)


def test_query_one_resource_valid_price_warns_for_uncomparable_price_count():
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        result = _query_entries_tuple([
            {'price': '1NT234'},
            {'price': '4500'},
        ])

    assert result == (True, 4500.0, None)
    warning = out.getvalue()
    assert '1 筆價格無法比較（解析失敗或非正數）' in warning
    assert '1NT234' not in warning
    assert '4500' not in warning


def test_parse_price_exception_and_length_hardening():
    # Stage 4/A：parse_price 全身 try/except 收攏例外（子類別 strip/__float__ 拋例外回 None）
    # ＋字串長度 128 守門；合法輸入行為不變
    class _StripBoomStr(str):
        def strip(self, *args, **kwargs):
            raise RuntimeError('strip boom')

    assert scraper.parse_price(_StripBoomStr('100')) is None

    class _FloatBoomInt(int):
        def __float__(self):
            raise RuntimeError('float boom')

    assert scraper.parse_price(_FloatBoomInt(100)) is None

    class _FloatBoomFloat(float):
        def __float__(self):
            raise RuntimeError('float boom')

    assert scraper.parse_price(_FloatBoomFloat(100)) is None

    class _LenLieStr(str):
        def __len__(self):
            return 3

    class _LenBoomStr(str):
        def __len__(self):
            raise RuntimeError('len boom')

    assert scraper.parse_price(_LenBoomStr('100')) is None
    assert scraper._is_explicit_foreign_currency(_LenBoomStr('TWD')) is True
    # 中心驗長判別：__len__ 謊稱 3 時，_compact strip 後以 plain 字串長度複驗超長
    # raise，被 _is_explicit 包覆回 True（無中心驗長時去 Cc 後為 TWD 回 False）
    assert scraper._is_explicit_foreign_currency(_LenLieStr('TWD' + '\x00' * 1000)) is True
    # parse_price 複驗：__len__ 說謊放行前置守門時，strip 後 plain 字串複驗攔截超長
    assert scraper.parse_price(_LenLieStr('0' * 200 + '100')) is None
    # 超長判別輸入：移除守門時各回不同值（前導零價格無守門回 100.0；
    # TWD 加空白/控制字元無守門 compact 後為 TWD 同義形回 False）
    assert scraper.parse_price('0' * 200 + '100') is None
    assert scraper.parse_price('0' * 125 + '100') == 100.0
    assert scraper.parse_price('0' * 126 + '100') is None
    assert scraper._is_explicit_foreign_currency('TWD' + ' ' * 200) is True
    assert scraper._is_explicit_foreign_currency('TWD' + '\x00' * 125) is False
    assert scraper._is_explicit_foreign_currency('TWD' + '\x00' * 126) is True
    # 守門契約：_has_explicit_foreign_currency_marker 超長回 False（視為解析失敗供 query
    # 迴圈分類；parse_price 已先以長度守門回 None），非「無幣別標記」判定
    assert scraper._has_explicit_foreign_currency_marker('USD' * 200) is False
    assert scraper._has_explicit_foreign_currency_marker('USD' + '9' * 125) is True   # 長 128 放行側
    assert scraper._has_explicit_foreign_currency_marker('USD' + '9' * 126) is False  # 長 129 拒絕側
    # query 整合：此段驗迴圈分類不崩＋fallback（不崩並由後續 TWD 條目取價）；
    # parse_price 包覆本身的判別由上方直測承擔，勿誤讀為本段在驗 parse_price
    assert _query_entries_tuple([
        {'price': _StripBoomStr('100')},
        {'price': 4500, 'currency': 'TWD'},
    ]) == (True, 4500.0, None)
    # 超長 query 分類端到端：超長歸 parse_failed（價格全部解析失敗），非幣別排除
    _ok, _price, _err = _query_entries_tuple([{'price': 'USD' + '9' * 500}])
    assert _ok is False and _price is None and _err is not None
    assert '價格全部解析失敗' in _err
    assert '幣別不可比較' not in _err
    # 對照：短 USD 字串歸幣別排除
    _ok, _price, _err = _query_entries_tuple([{'price': 'USD100'}])
    assert _ok is False and _price is None and _err is not None
    assert '幣別不可比較' in _err
    # Boom 混合全滅：StripBoom 歸 parse_failed、USD dict 歸 currency（混合訊息同含兩計數）
    _ok, _price, _err = _query_entries_tuple([
        {'price': _StripBoomStr('100')},
        {'price': 100, 'currency': 'USD'},
    ])
    assert _ok is False and _price is None and _err is not None
    assert '幣別排除 1 筆' in _err
    assert '解析失敗 1 筆' in _err


def test_query_one_resource_dual_currency_keys_any_foreign_skips():
    # Stage 4：同一條目 currency 與 currencyCode 並存時任一為外幣即跳過（any 判定，
    # 兩鍵皆 TWD 同義形才取價）
    _fallback = {'price': 4500, 'currency': 'TWD'}
    for _entry in (
        {'price': 100, 'currency': 'TWD', 'currencyCode': 'USD'},
        {'price': 100, 'currency': 'USD', 'currencyCode': 'TWD'},
        {'price': 100, 'currency': None, 'currencyCode': 'USD'},
    ):
        assert _query_entries_tuple([_entry, _fallback]) == (True, 4500.0, None), _entry
    conflict = _query_entries_tuple([{'price': 'USD 100', 'currency': 'TWD'}, _fallback])
    assert conflict == (True, 4500.0, None)
    assert scraper._CAUSE_CURRENCY in conflict.causes
    # 對照：兩鍵皆 TWD 同義形（NT / NTD$）維持取價
    assert _query_entries_tuple([
        {'price': 100, 'currency': 'NT', 'currencyCode': 'NTD$'},
    ]) == (True, 100.0, None)


def test_query_one_resource_twd_synonyms_and_normalization_keep_price():
    # Stage 4：TWD 同義形與正規化（NFKC/去控制字元/去空白/大小寫）皆維持取價
    for _currency in (
        'NT', 'NT$', 'NTD', 'TWD$', 'nt$', ' TWD ', 'T W D',
        'T\x00WD', 'TW\u200bD', 'NT $', '\xa0TWD',
    ):
        assert _query_entries_tuple([{'price': 100, 'currency': _currency}]) == (True, 100.0, None), repr(_currency)


def test_query_one_resource_unrecognized_currency_values_fail_closed():
    # Stage 4：無法辨識為 TWD 的幣別值一律 fail-closed 跳過（CHF/CA$ 靠 TWD 白名單
    # fallthrough 非 marker 路徑；非字串型 bool/數字/dict/list 亦同）
    _fallback = {'price': 4500, 'currency': 'TWD'}
    for _currency in ('CHF', 'CA$', 'XX', True, False, 840.0, {'code': 'USD'}, ['USD']):
        assert _query_entries_tuple([
            {'price': 100, 'currency': _currency}, _fallback,
        ]) == (True, 4500.0, None), repr(_currency)


def test_compact_currency_code_normalization():
    # Stage 4：直驗 _compact_currency_code 正規化（NFKC 全形、去 Cc/Cf、去空白、大寫）
    assert scraper._compact_currency_code('ＵＳＤ') == 'USD'
    assert scraper._compact_currency_code('US\x00D') == 'USD'
    assert scraper._compact_currency_code('US\u200bD') == 'USD'
    assert scraper._compact_currency_code('TWD\ufeff') == 'TWD'
    assert scraper._compact_currency_code('\xa0NT$ ') == 'NT$'
    assert scraper._compact_currency_code(' T W D ') == 'TWD'


def test_run_scraper_mocked_http_foreign_skipped_twd_notified_once_with_disclaimer():
    # Stage 4/H4：mocked HTTP 兩 resource 共用同一 body——dict USD 與字串 JPY5000 皆跳過、
    # TWD 3200 通知恰一次（含聲明）；同 body 再跑一輪去重不重發
    sends = []
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')  # 空白：不預寫任何 state 檔
    key = scraper.dedup_key(FUTURE)
    _d = datetime.strptime(FUTURE, '%Y-%m-%d')
    _expected_link = (
        f"https://flight.eztravel.com.tw/tickets-oneway-{fake_config.FROM_CITY.lower()}-{fake_config.TO_CITY.lower()}/"
        f"?outbounddate={_d.day:02d}%2F{_d.month:02d}%2F{_d.year:04d}"
    )
    body = {'head': {'code': 0}, 'data': {'routings': [{'prices': [
        {'price': 100, 'currency': 'USD'},
        {'price': 'JPY5000'},
        {'price': 3200, 'currency': 'TWD'},
    ]}]}}
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    fake_config.REQUEST_DELAY_SECONDS = 0
    real_post = with_mocked_post(body)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            found, _code = scraper.run_scraper(FUTURE, FUTURE)
        assert found == [{'date': FUTURE, 'price': 3200.0, 'link': _expected_link}]
        assert len(sends) == 1
        assert 'NT$ 3,200' in sends[0]
        assert sends[0].count(scraper.PRICE_DISCLAIMER_LINE) == 1
        assert len(sends[0]) <= 3800
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state['notified'][key] == 3200
        # 同 body 再跑一輪：價格未再下跌，去重抑制、不再送出
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, FUTURE)
        assert len(sends) == 1
    finally:
        restore_post(real_post)
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_chunk_and_send_last_batch_with_dedup_suffix_contains_disclaimer_within_limit():
    # Stage 4/M2：dedup suffix 只加在末批，主流程組裝方式下每批聲明恰一次且 ≤3800、
    # 末批以 suffix 結尾。(a) 單元邊界＋(b) 重建主流程組裝＋(c) 種子整合段
    # （沿用 test_run_scraper_mixed_new_and_already_notified_skip_message 的種子模式）
    suffix = '（其餘 1 筆價格未再下跌，已通知過，未重發）\n'
    # (a) 比照既有 3800 pad 邊界構造：補長使「不加 suffix ≤3800、加上 suffix >3800」，
    # chunk_found_flights 傳入實際 suffix 後須拆成兩批
    flights = [
        {'date': FUTURE, 'price': 3000, 'link': 'https://x/'},
        {'date': FUTURE2, 'price': 3000, 'link': 'https://x/'},
    ]
    base_len = len(scraper.build_found_message(flights))
    pad = 3800 - len(suffix) - base_len + 1
    assert pad > 0
    flights[0]['link'] += 'a' * pad
    assert len(scraper.build_found_message(flights)) <= 3800
    assert len(scraper.build_found_message(flights)) + len(suffix) > 3800
    batches = scraper.chunk_found_flights(flights, suffix=suffix)
    assert len(batches) == 2
    assert [f['date'] for b in batches for f in b] == [FUTURE, FUTURE2]
    # (b) 重建主流程組裝（比照 _run_scraper_core 送出迴圈）：多批帶批次標籤、單批不帶，
    # 末批再加 suffix；每批聲明恰一次、有效長度 ≤3800、末批以 suffix 結尾
    messages = []
    for i, batch in enumerate(batches):
        if len(batches) > 1:
            msg = scraper.build_found_message(batch, batch_index=i + 1, batch_total=len(batches))
        else:
            msg = scraper.build_found_message(batch)
        if i == len(batches) - 1:
            msg += suffix
        messages.append(msg)
    for msg in messages:
        assert msg.count(scraper.PRICE_DISCLAIMER_LINE) == 1
        assert len(msg) <= 3800
    assert messages[-1].endswith(suffix)
    assert suffix not in messages[0]
    # (c) 整合段：種子 notified 同價抑制首日（skipped=1），其餘 40 日新票分兩批送出，
    # 末批帶 suffix；每批聲明恰一次且 ≤3800
    sends = []
    real_query = scraper.query_one_resource
    real_send = scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    _end = (datetime.strptime(FUTURE, '%Y-%m-%d') + timedelta(days=40)).strftime('%Y-%m-%d')
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    fake_config.REQUEST_DELAY_SECONDS = 0
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'notified': {scraper.dedup_key(FUTURE): 3999.0}}, f)
        with contextlib.redirect_stdout(io.StringIO()):
            scraper.run_scraper(FUTURE, _end)
        assert len(sends) == 2  # 40 筆新票 × 每批上限 20 筆
        for msg in sends:
            assert msg.count(scraper.PRICE_DISCLAIMER_LINE) == 1
            assert len(msg) <= 3800
        assert suffix not in sends[0]
        assert sends[-1].endswith(suffix)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_retry_after_cooldown_info_and_exception_verified_fields():
    # Phase 1 核心/例外：單次取樣 now、絕對 deadline、型別把關與舊手建推導路徑。
    from datetime import timezone as _timezone
    from email.utils import format_datetime as _format_datetime
    _frac = 1_700_000_000.1
    _date_epoch = 1_700_000_180.0
    _http_date = _format_datetime(
        datetime.fromtimestamp(_date_epoch, tz=_timezone.utc), usegmt=True)
    _info = scraper._retry_after_cooldown_info(_http_date, _frac)
    assert _info == {'seconds': 180, 'deadline': _date_epoch,
                     'issued_at': _frac, 'clamped': False, "evidence": "parsed"}, _info
    _int_now = 1_700_000_000.0
    assert scraper._retry_after_cooldown_info('0' * 60 + '120', _int_now) == {
        'seconds': 120, 'deadline': _int_now + 120,
        'issued_at': _int_now, 'clamped': False, "evidence": "parsed"}
    assert scraper._retry_after_cooldown_info('120', float('inf')) is None
    assert scraper._retry_after_cooldown_info('120', True) is None
    assert scraper._retry_after_cooldown_info('120', '1700000000') is None
    _parse = scraper._parse_retry_after_cooldown_seconds
    assert _parse('120', float('nan')) == 300  # 非有限 now → 預設
    assert _parse(120.5, _int_now) == 121  # 數字型別正分數 ceil（never early）
    assert _parse(-0.5, _int_now) == 300  # 數字型別負非零 → 預設
    assert _parse(float('inf'), _int_now) == 300
    assert _parse('１２０', _int_now) == 300  # 嚴格 ASCII [0-9]，拒絕全形數字
    assert _parse('+120', _int_now) == 120
    assert _parse('9' * 100, _int_now) == 365 * 86400  # 界內長純數字串位數守衛夾限
    assert _parse('9' * 300, _int_now) == 365 * 86400
    assert _parse(-0.0, _int_now) == 0  # float -0.0 量值為零 → 0（非負非零無效）
    assert _parse(-120, _int_now) == 300  # int 負非零 → 預設（非夾 0）
    assert scraper._retry_after_cooldown_info('-' + '0' * 5000, _int_now)['seconds'] == 0
    _long_info = scraper._retry_after_cooldown_info('9' * 300, _int_now)
    assert _long_info['seconds'] == 365 * 86400 and _long_info['clamped'] is True, _long_info
    assert _long_info['deadline'] == _int_now + 365 * 86400, _long_info
    # 時鐘取樣失敗：包裝函式回預設；舊手建例外推導不到 → 已驗證欄位全 None。
    _real_time = scraper.time

    def _boom():
        raise RuntimeError('clock boom')

    scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=_boom)
    try:
        assert _parse('120') == 300
        _err = scraper._RateLimitedError('m', 429, '120')
        assert _err.retry_after_seconds is None
        assert _err.retry_after_deadline is None
        assert _err.retry_after_issued_at is None
        assert _err.retry_after_clamped is None
    finally:
        scraper.time = _real_time
    # 舊手建例外（未提供已驗證欄位）：以單次固定時鐘由顯示值推導。
    scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _int_now)
    try:
        _err = scraper._RateLimitedError('m', 429, '120')
    finally:
        scraper.time = _real_time
    assert _err.retry_after_seconds == 120
    assert _err.retry_after_deadline == _int_now + 120
    assert _err.retry_after_issued_at == _int_now
    assert _err.retry_after_clamped is False
    # 明確傳入的已驗證欄位只驗證不推導：不合法型別/非有限 → None，超上限夾限。
    _err = scraper._RateLimitedError(
        'm', 429, '120', retry_after_seconds='120',
        retry_after_deadline=float('inf'), retry_after_issued_at='x',
        retry_after_clamped='yes')
    assert _err.retry_after_seconds is None
    assert _err.retry_after_deadline is None
    assert _err.retry_after_issued_at is None
    assert _err.retry_after_clamped is None
    limit = scraper.RATE_LIMIT_MAX_COOLDOWN_SECONDS
    _err = scraper._RateLimitedError(
        'm', 429, str(limit + 1), retry_after_seconds=limit + 1,
        retry_after_deadline=_int_now + limit, retry_after_issued_at=_int_now,
        retry_after_clamped=True)
    assert _err.retry_after_seconds == limit
    assert _err.retry_after_deadline == _int_now + limit
    assert _err.retry_after_clamped is True
    # 跨欄一致性：deadline 早於 issued_at 或超過 issued+limit → deadline 作廢（seconds 保留）。
    for _bad_deadline in (_int_now - 1, _int_now + limit + 1):
        _err = scraper._RateLimitedError(
            'm', 429, '120', retry_after_seconds=120,
            retry_after_deadline=_bad_deadline, retry_after_issued_at=_int_now,
            retry_after_clamped=False)
        assert _err.retry_after_deadline is None, _bad_deadline
        assert _err.retry_after_seconds == 120, _bad_deadline
    # 原始 seconds 超上限被夾至 limit 時強制 clamped=True（即使傳入 False）。
    _err = scraper._RateLimitedError(
        'm', 429, str(limit + 1), retry_after_seconds=limit + 1,
        retry_after_deadline=_int_now + limit, retry_after_issued_at=_int_now,
        retry_after_clamped=False)
    assert _err.retry_after_seconds == limit
    assert _err.retry_after_clamped is True
    # 偽造 clamped=True（duration 與 seconds 皆小於上限）→ 改 False；deadline 本身保留。
    _err = scraper._RateLimitedError(
        'm', 429, '120', retry_after_seconds=120,
        retry_after_deadline=_int_now + 120, retry_after_issued_at=_int_now,
        retry_after_clamped=True)
    assert _err.retry_after_clamped is False
    assert _err.retry_after_deadline == _int_now + 120
    # 僅 deadline 而無 issued_at：跳過 duration 檢查，clamped=True 不被改寫。
    _err = scraper._RateLimitedError(
        'm', 429, '120', retry_after_seconds=120,
        retry_after_deadline=_int_now + 120, retry_after_clamped=True)
    assert _err.retry_after_clamped is True
    assert _err.retry_after_issued_at is None


def test_http_retry_after_delta_real_path_exact_persistence():
    # Phase 1 真實路徑：delta 字串（含前導零長串）在脫敏截斷前解析，落盤精確值。
    _fixed = 1_700_000_000.0
    _cases = [
        ({'Retry-After': '120'}, 120),
        ({'Retry-After': '0' * 60 + '120'}, 120),
        ({'Retry-After': '0' * 48 + '120'}, 120),
        ({'Retry-After': '0007200'}, 7200),
        ({'Retry-After': '9' * 100}, 365 * 86400),
        ({'Retry-After': '+120'}, 120),
    ]
    for _headers, _secs in _cases:
        _res = _main_http_case(_headers, fixed_time=_fixed)
        assert _res['first_posts'] == 1, _headers
        assert _res['first_state']['rate_limit_until'] == _fixed + _secs, (
            _headers, _res['first_state'])
        assert _res['second_posts'] == 0, (_headers, _res)  # 冷卻內第二輪零 post
        assert _res['sends'] == [], _headers
        if _headers.get('Retry-After') == '0' * 60 + '120':
            # 有界診斷：stdout 只顯示已驗證套用的 120 秒，原始長數字串不回顯。
            assert '有標頭，套用 120 秒' in _res['stdout'], _res['stdout']
            assert '0' * 50 not in _res['stdout'], _res['stdout']


def test_http_retry_after_invalid_default_300_real_path():
    # Phase 1 真實路徑：缺標頭/不可解析/負非零 delta 全數保守預設 300 秒落盤。
    _fixed = 1_700_000_000.0
    _cases = [
        {},  # 缺標頭
        {'Retry-After': 'garbage'},
        {'Retry-After': '120.5'},  # 非整數字串路徑 → 無效預設（數字型別分數才 ceil）
        {'Retry-After': ''},
        {'Retry-After': '-30'},  # 新語意：負非零 → 300（第二輪仍零 post）
        {'Retry-After': '１２０'},  # 全形數字拒絕
    ]
    for _headers in _cases:
        _res = _main_http_case(_headers, fixed_time=_fixed)
        assert _res['first_posts'] == 1, _headers
        assert _res['first_state']['rate_limit_until'] == _fixed + 300, (
            _headers, _res['first_state'])
        assert _res['second_posts'] == 0, (_headers, _res)
        assert _res['second_code'] == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert _res['sends'] == [], _headers


def test_http_retry_after_zero_real_path_recovers_second_round():
    # Phase 1 真實路徑：'-0...' 與 '0' 為合法零冷卻，第二輪到期恢復查詢（2 post）。
    _fixed = 1_700_000_000.0
    for _value in ('-0', '-0000', '0'):
        _res = _main_http_case({'Retry-After': _value}, fixed_time=_fixed)
        assert _res['first_posts'] == 1, _value
        assert _res['first_state']['rate_limit_until'] == _fixed, (
            _value, _res['first_state'])
        assert _res['second_posts'] == 2, (_value, _res)
        assert _res['second_code'] == 0, (_value, _res)
        assert _res['sends'] == [], _value


def test_http_retry_after_http_dates_exact_deadline_real_path():
    # Phase 1 真實路徑：三種 HTTP-date 的 deadline 恰為日期 epoch 整數（小數 now
    # 不得經 int 截斷或 now+seconds 重算），seconds 為 ceil(deadline-now)=180。
    from datetime import timezone as _timezone
    from email.utils import format_datetime as _format_datetime
    _fixed = 1_700_000_000.1
    _date_epoch = 1_700_000_180.0
    _dt = datetime.fromtimestamp(_date_epoch, tz=_timezone.utc)
    _cases = [
        _format_datetime(_dt, usegmt=True),  # IMF-fixdate
        _dt.strftime('%A, %d-%b-%y %H:%M:%S GMT'),  # RFC850
        _dt.strftime('%a %b %d %H:%M:%S %Y'),  # asctime（無 tz 視 UTC）
    ]
    for _headers_value in _cases:
        _res = _main_http_case({'Retry-After': _headers_value}, fixed_time=_fixed)
        assert _res['first_posts'] == 1, _headers_value
        assert _res['first_state']['rate_limit_until'] == _date_epoch, (
            _headers_value, _res['first_state'])
        assert _res['first_state']['rate_limit_until'] != _fixed + 180
        assert _res['second_posts'] == 0, (_headers_value, _res)
        assert _res['sends'] == [], _headers_value


def test_http_retry_after_clamped_warning_real_path():
    # 一小時以上的冷卻按實際期限落盤，超過可表示上限應停用。
    from datetime import timezone as _timezone
    from email.utils import format_datetime as _format_datetime
    _fixed_int = 1_700_000_000.0
    _fixed_frac = 1_700_000_000.1
    _far_date = _format_datetime(
        datetime.fromtimestamp(1_700_007_200.0, tz=_timezone.utc), usegmt=True)
    _cases = [
        ({'Retry-After': '0007200'}, _fixed_int, _fixed_int + 7200, '0007200'),
        ({'Retry-After': '9' * 100}, _fixed_int, _fixed_int + 365 * 86400, '9' * 50),
        ({'Retry-After': _far_date}, _fixed_frac, _fixed_int + 7200, _far_date),
    ]
    for _headers, _fixed, _expected_deadline, _raw_probe in _cases:
        _res = _main_http_case(_headers, fixed_time=_fixed)
        assert _res['first_posts'] == 1, _headers
        assert _res['first_state']['rate_limit_until'] == _expected_deadline, (
            _headers, _res['first_state'])
        if _headers['Retry-After'] == '9' * 100:
            assert '超出自動冷卻範圍' in _res['stdout']
            assert _res['first_state']['request_blocked'] == 'retry_after_out_of_range'
        else:
            assert '有標頭，套用 7200 秒' in _res['stdout']
            assert 'request_blocked' not in _res['first_state']
        assert _raw_probe not in _res['stdout'], _res['stdout']
        assert _res['second_posts'] == 0, (_headers, _res)
        assert _res['sends'] == [], _headers
    # Phase 3 閘門：partial 偽造 clamped（seconds=120、duration=120）即使事後改寫旗標
    # 繞過建構子正規化，落盤端亦不得印「套用 3600 秒」失真警告。
    _forged = scraper._RateLimitedError(
        'HTTP 429 限流/拒絕停止（Retry-After: 120，片段: limited）', 429, '120',
        retry_after_seconds=120, retry_after_deadline=_fixed_int + 120,
        retry_after_issued_at=_fixed_int, retry_after_clamped=True)
    _forged.retry_after_clamped = True  # 模擬建構子外組裝的偽造旗標
    _stdout = []
    _code, _sends, _queries, _state = _main_exit_case(
        [_forged], True, fixed_time=_fixed_int, stdout_out=_stdout)
    assert len(_queries) == 1
    assert _state['rate_limit_until'] == _fixed_int + 120, _state
    assert '已夾限至 3600 秒' not in _stdout[0], _stdout
    assert '套用 3600 秒' not in _stdout[0], _stdout
    assert 'request_blocked' not in _state
    # 邊界：恰 3600 仍可採用舊格式。
    _res = _main_http_case({'Retry-After': '3600'}, fixed_time=_fixed_int)
    assert _res['first_posts'] == 1
    assert _res['first_state']['rate_limit_until'] == _fixed_int + 3600, _res['first_state']
    assert 'rate_limit_extended' not in _res['first_state']
    assert _res['stdout'].count('已夾限至 3600 秒') == 0, _res['stdout']
    assert '有標頭，套用 3600 秒' in _res['stdout'], _res['stdout']
    assert '（已夾限）' not in _res['stdout'], _res['stdout']
    assert _res['second_posts'] == 0, _res
    assert _res['sends'] == []


def test_http_retry_after_header_types_real_path():
    # Phase 1 真實路徑：CaseInsensitiveDict 小寫鍵、int 標頭值、bool 標頭值。
    from requests.structures import CaseInsensitiveDict
    _fixed = 1_700_000_000.0
    _cases = [
        (CaseInsensitiveDict({'retry-after': '120'}), 120),
        ({'Retry-After': 120}, 120),
        ({'Retry-After': True}, 300),
    ]
    for _headers, _secs in _cases:
        _res = _main_http_case(_headers, fixed_time=_fixed)
        assert _res['first_posts'] == 1, _headers
        assert _res['first_state']['rate_limit_until'] == _fixed + _secs, (
            _headers, _res['first_state'])
        assert _res['second_posts'] == 0, (_headers, _res)
        assert _res['sends'] == [], _headers


def test_http_retry_after_config_collision_display_masked_but_persisted():
    # Phase 1 P1：機密欄位值恰為 '120' 與已驗證套用秒數碰撞時，新 verbose 顯示中的
    # '120' 被精確遮蔽為 ***，但已驗證落盤仍為原始解析的 120 秒——落盤不靠顯示
    # （顯示字串絕不回頭餵 parser），遮蔽僅是字串脫敏對恰等機密值的副作用。
    # 斷言以欄位脈絡界定：數值本身（剩餘秒數/epoch 尾數）含子字串 '120' 不可避免，
    # 故檢驗 'Retry-After: 有標頭，套用 *** 秒' 存在且 '套用 120 秒' 全文不存在；
    # sends 為空、狀態檔不含任何 Retry-After 顯示欄位。
    _fixed = 1_700_000_000.0
    _saved = _save_config_values(('LINE_CHANNEL_ACCESS_TOKEN',))
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = '120'
        _res = _main_http_case({'Retry-After': '120'}, fixed_time=_fixed)
    finally:
        _restore_config_values(_saved)
    assert _res['first_posts'] == 1
    assert _res['first_state']['rate_limit_until'] == _fixed + 120, _res['first_state']
    assert _res['second_posts'] == 0, _res
    assert _res['sends'] == []
    assert 'Retry-After: 有標頭，套用 *** 秒' in _res['stdout'], _res['stdout']
    assert '套用 120 秒' not in _res['stdout'], _res['stdout']
    assert 'Retry-After' not in _res['state_raw'], _res['state_raw']
    # 最終硬化：長機密以 \n/\t/\r\n 切分放入 Retry-After 標頭與 body text，經真實
    # query_one_resource 後，例外顯示/message 皆不得殘留任一片段（sep='' 為完整對照）；
    # 停輪改為有界診斷不回顯原文（標頭/body 皆不進顯示），原始 info 仍先以 raw 值解析
    # （順序不變），切分值為無效標頭故顯示套用 parser 預設 300 秒。
    _secret = 'SPLITSECRETVALUE1234567890'
    _front, _back = _secret[:10], _secret[10:]
    _saved_split = _save_config_values(('LINE_CHANNEL_ACCESS_TOKEN',))
    _real_post_split, _real_state_split = scraper.requests.post, scraper.STATE_FILE
    _tmpdir_split = tempfile.mkdtemp()
    _state_path_split = os.path.join(_tmpdir_split, 'state.json')
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = _secret
        scraper.STATE_FILE = _state_path_split
        for _sep in ('', '\n', '\t', '\r\n'):
            _split_value = _front + _sep + _back

            class _SplitResp:
                status_code = 429
                headers = {'Retry-After': _split_value}
                text = f'limited {_split_value} tail'

                def json(self):
                    raise AssertionError('stop 狀態不得先解析 body json')

            scraper.requests.post = lambda *a, _resp=_SplitResp(), **k: _resp
            _caught = None
            _buf = io.StringIO()
            with contextlib.redirect_stdout(_buf):
                try:
                    scraper.query_one_resource(FakeDate(), 'Ct')
                except scraper._RateLimitedError as _e:
                    _caught = _e
            assert _caught is not None, repr(_sep)
            _state_raw = b''
            if os.path.exists(_state_path_split):
                with open(_state_path_split, 'rb') as _f:
                    _state_raw = _f.read()
            for _frag in (_front, _back, _secret):
                assert _frag not in (_caught.retry_after or ''), repr(_sep)
                assert _frag not in _caught.message, repr(_sep)
                assert _frag not in _buf.getvalue(), repr(_sep)
                assert _frag.encode() not in _state_raw, repr(_sep)
            assert _caught.retry_after == '有標頭，套用 300 秒', repr(_sep)
            assert _caught.retry_after_seconds == 300, repr(_sep)
            assert '***' in _caught.message, repr(_sep)
    finally:
        _restore_config_values(_saved_split)
        scraper.requests.post = _real_post_split
        scraper.STATE_FILE = _real_state_split
        shutil.rmtree(_tmpdir_split, ignore_errors=True)
    # --- 回歸矩陣（併入本函式以維持測試總數）：A 類 body 髒、B 類標頭髒、C 防假判別、
    # 告警子集、建構子直呼與直呼 query 子集。合成假憑證皆字母主導以避數字碰撞；
    # fragments 一律含 full + 前 8 + 後 8，切分機密另含 front/back。
    _basic_secret = 'FAKEBASICQWZXKVMN'
    _bearer_secret = 'FAKEBEARERQWZXKVMN'
    _token_secret = 'FAKETOKENQWZXKVMN'
    _apikey_secret = 'FAKEAPIKEYQWZXKVMN'
    _password_secret = 'FAKEPASSWORDQWZXKVMN'
    _matrix_fixed = 1_700_000_000.0

    def _matrix_frags(_secret_value, _extra=()):
        return (_secret_value, _secret_value[:8], _secret_value[-8:], *_extra)

    _saved_matrix = _save_config_values(('LINE_CHANNEL_ACCESS_TOKEN',))
    try:
        fake_config.LINE_CHANNEL_ACCESS_TOKEN = _secret
        # A 類（經 _main_http_case 兩輪，suppress 預設；headers 120 有效，髒 payload 在 body）
        _a_cases = []
        for _sep in ('\t', '\n', '\r\n'):
            _a_cases.append((f'Basic{_sep}{_basic_secret}', _basic_secret, ()))
            _a_cases.append((f'Bearer{_sep}{_bearer_secret}', _bearer_secret, ()))
            _a_cases.append((f'{_front}{_sep}{_back}', _secret, (_front, _back)))
        _a_cases.extend([
            # 情境鍵值契約形（至少 3 案，含 \r\n）
            (f'TOKEN\r\n=\r\n{_token_secret}', _token_secret, ()),
            (f'API_KEY=\n{_apikey_secret}', _apikey_secret, ()),
            (f'PASSWORD:\t{_password_secret}', _password_secret, ()),
            # 裸鍵值（無 :=）：屬不回顯的新保證，非 sanitize 通用契約
            (f'TOKEN\n{_token_secret}', _token_secret, ()),
        ])
        for _payload, _secret_value, _extra in _a_cases:
            _res = _main_http_case(
                {'Retry-After': '120'}, fixed_time=_matrix_fixed,
                body_text=f'limited {_payload} tail')
            assert _res['first_posts'] == 1, _payload
            assert _res['first_state']['rate_limit_until'] == _matrix_fixed + 120, (
                _payload, _res['first_state'])
            assert _res['first_state']['rate_limit_issued_at'] == _matrix_fixed, (
                _payload, _res['first_state'])
            assert _res['second_posts'] == 0, (_payload, _res)
            assert _res['second_code'] == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE, (_payload, _res)
            assert _res['sends'] == [], _payload
            assert '有標頭，套用 120 秒' in _res['stdout'], (_payload, _res['stdout'])
            assert 'Retry-After' not in _res['state_raw'], (_payload, _res['state_raw'])
            for _frag in _matrix_frags(_secret_value, _extra):
                assert _frag not in _res['stdout'], (_payload, _frag, _res['stdout'])
                assert _frag not in _res['state_raw'], (_payload, _frag, _res['state_raw'])
                assert _frag.encode() not in _res['state_raw'].encode(), (_payload, _frag)
        # B 類（標頭髒、body 乾淨 limited；髒標頭皆為無效 delta → 預設 300）
        _b_cases = []
        for _sep in ('\t', '\n', '\r\n'):
            _b_cases.append((f'Basic{_sep}{_basic_secret}', _basic_secret, ()))
            _b_cases.append((f'Bearer{_sep}{_bearer_secret}', _bearer_secret, ()))
            _b_cases.append((f'{_front}{_sep}{_back}', _secret, (_front, _back)))
        for _payload, _secret_value, _extra in _b_cases:
            _res = _main_http_case({'Retry-After': _payload}, fixed_time=_matrix_fixed)
            assert _res['first_posts'] == 1, _payload
            assert _res['first_state']['rate_limit_until'] == _matrix_fixed + 300, (
                _payload, _res['first_state'])
            assert _res['first_state']['rate_limit_issued_at'] == _matrix_fixed, (
                _payload, _res['first_state'])
            assert _res['second_posts'] == 0, (_payload, _res)
            assert _res['second_code'] == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE, (_payload, _res)
            assert _res['sends'] == [], _payload
            assert '有標頭，套用 300 秒' in _res['stdout'], (_payload, _res['stdout'])
            for _frag in _matrix_frags(_secret_value, _extra):
                assert _frag not in _res['stdout'], (_payload, _frag, _res['stdout'])
                assert _frag not in _res['state_raw'], (_payload, _frag, _res['state_raw'])
        # C 防假判別：標頭含 '120' 子字串但整體無效，不得誤判為 delta 120
        _fake_bearer_120 = 'FAKEBEARER120QWZX'
        _res = _main_http_case(
            {'Retry-After': f'Bearer\t{_fake_bearer_120}'}, fixed_time=_matrix_fixed)
        assert _res['first_posts'] == 1
        assert _res['first_state']['rate_limit_until'] == _matrix_fixed + 300, _res['first_state']
        assert _res['first_state']['rate_limit_until'] != _matrix_fixed + 120
        assert _res['first_state']['rate_limit_issued_at'] == _matrix_fixed, _res['first_state']
        assert _res['second_posts'] == 0 and _res['second_code'] == 7, _res
        assert _res['sends'] == []
        assert '有標頭，套用 300 秒' in _res['stdout'], _res['stdout']
        for _frag in _matrix_frags(_fake_bearer_120):
            assert _frag not in _res['stdout'], (_frag, _res['stdout'])
            assert _frag not in _res['state_raw'], (_frag, _res['state_raw'])
        # 告警子集（suppress_failure_alert=False、send_result=True）
        _alert_cases = [
            ({'Retry-After': '120'}, f'limited Basic\t{_basic_secret} tail',
             _basic_secret, (), '有標頭，套用 120 秒'),
            ({'Retry-After': f'Bearer\n{_bearer_secret}'}, 'limited',
             _bearer_secret, (), '有標頭，套用 300 秒'),
            ({'Retry-After': f'{_front}\r\n{_back}'}, 'limited',
             _secret, (_front, _back), '有標頭，套用 300 秒'),
        ]
        for _headers, _body_text, _secret_value, _extra, _expected_display in _alert_cases:
            _res = _main_http_case(
                _headers, fixed_time=_matrix_fixed, body_text=_body_text,
                suppress_failure_alert=False, send_result=True)
            assert _res['first_code'] == 2, (_headers, _res)
            assert len(_res['sends']) == 1, (_headers, _res)
            assert '429' in _res['sends'][0], _res['sends'][0]
            assert _expected_display in _res['sends'][0], _res['sends'][0]
            for _frag in _matrix_frags(_secret_value, _extra):
                assert _frag not in _res['sends'][0], (_frag, _res['sends'][0])
            assert _res['second_posts'] == 0, _res
            assert _res['second_code'] == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE, _res
            assert len(_res['sends']) == 1, _res
        # 建構子直呼通用遮蔽（釘選移除刪空白後：保留分隔符使 Basic\s+/Bearer\s+ 命中）
        _e_tab = scraper._RateLimitedError(
            f'Bearer\t{_bearer_secret}', 429, f'Basic\t{_basic_secret}')
        _e_nl = scraper._RateLimitedError(
            f'Bearer\n{_bearer_secret}', 429, f'Basic\n{_basic_secret}')
        for _e_direct in (_e_tab, _e_nl):
            assert 'Basic ***' in _e_direct.retry_after, _e_direct.retry_after
            assert 'Bearer ***' in _e_direct.message, _e_direct.message
            for _frag in _matrix_frags(_basic_secret) + _matrix_frags(_bearer_secret):
                assert _frag not in _e_direct.retry_after, (_frag, _e_direct.retry_after)
                assert _frag not in _e_direct.message, (_frag, _e_direct.message)
        # 直呼 query 子集（Basic\t body + 標頭 120、Bearer\r\n body）
        _real_post_direct = scraper.requests.post
        try:
            for _body_payload, _secret_value in (
                    (f'Basic\t{_basic_secret}', _basic_secret),
                    (f'Bearer\r\n{_bearer_secret}', _bearer_secret)):
                class _DirectResp:
                    def __init__(self, _text):
                        self.status_code = 429
                        self.headers = {'Retry-After': '120'}
                        self.text = _text

                    def json(self):
                        raise AssertionError('stop 狀態不得先解析 body json')

                scraper.requests.post = lambda *a, _r=_DirectResp(
                    f'limited {_body_payload} tail'), **k: _r
                _caught_direct = None
                try:
                    scraper.query_one_resource(FakeDate(), 'Ct')
                except scraper._RateLimitedError as _e:
                    _caught_direct = _e
                assert _caught_direct is not None, _body_payload
                assert _caught_direct.retry_after == '有標頭，套用 120 秒', _body_payload
                assert _caught_direct.retry_after_seconds == 120, _body_payload
                for _frag in _matrix_frags(_secret_value):
                    assert _frag not in (_caught_direct.retry_after or ''), (_body_payload, _frag)
                    assert _frag not in _caught_direct.message, (_body_payload, _frag)
        finally:
            scraper.requests.post = _real_post_direct
    finally:
        _restore_config_values(_saved_matrix)


def test_rate_limit_partial_verified_seconds_persisted_without_reparse():
    # Phase 1 分級 fallback 第 2 級：deadline 缺失但已驗證 seconds 與 issued_at 存在時，
    # 落盤為 issued_at+seconds；顯示值為 'garbage'——若錯誤重解析顯示字串將得預設 300，
    # 故精確斷言 +120 可證明未重解析。
    import time as _time_mod
    _tmpdir = tempfile.mkdtemp()
    _state_path = os.path.join(_tmpdir, 'state.json')
    _fixed = _time_mod.time()
    _stop = scraper._RateLimitedError(
        'HTTP 429 限流/拒絕停止（Retry-After: garbage，片段: limited）', 429, 'garbage',
        retry_after_seconds=120, retry_after_issued_at=_fixed)
    assert _stop.retry_after == 'garbage'
    assert _stop.retry_after_seconds == 120
    assert _stop.retry_after_deadline is None
    assert _stop.retry_after_issued_at == _fixed
    try:
        _code1, _sends1, _queries1, _state1 = _main_exit_case(
            [_stop], True, fixed_time=_fixed, shared_state_path=_state_path)
        assert len(_queries1) == 1
        assert _state1['rate_limit_until'] == _fixed + 120, _state1
        assert _state1['rate_limit_issued_at'] == _fixed, _state1  # Phase 2：tier2 配對同寫
        _code2, _sends2, _queries2, _state2 = _main_exit_case(
            [(True, 9999.0, None)], True, fixed_time=_fixed,
            shared_state_path=_state_path)
        assert _code2 == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert _queries2 == []
        assert _sends2 == []
    finally:
        shutil.rmtree(_tmpdir, ignore_errors=True)
    # tier1 缺 issued：僅 seconds/deadline/clamped，落盤端單次取樣 now=T 作 issued 配對。
    _tmpdir_tier1 = tempfile.mkdtemp()
    _state_path_tier1 = os.path.join(_tmpdir_tier1, 'state.json')
    _stop_tier1 = scraper._RateLimitedError(
        'HTTP 429 限流/拒絕停止（Retry-After: 120，片段: limited）', 429, '120',
        retry_after_seconds=120, retry_after_deadline=_fixed + 120,
        retry_after_clamped=False)
    assert _stop_tier1.retry_after_issued_at is None
    try:
        _code, _sends, _queries, _state = _main_exit_case(
            [_stop_tier1], True, fixed_time=_fixed, shared_state_path=_state_path_tier1)
        assert len(_queries) == 1
        assert _state['rate_limit_until'] == _fixed + 120, _state
        assert _state['rate_limit_issued_at'] == _fixed, _state
    finally:
        shutil.rmtree(_tmpdir_tier1, ignore_errors=True)


def test_rate_limit_all_none_truncated_display_defaults_300():
    # Phase 1 Shim 守衛 + 分級 fallback 第 3 級：顯示值長度 50 可能遭截斷，禁止由其
    # 推導（'0'*50 若被重解析將得 0 秒）；已驗證欄位全 None 時落盤保守預設 now+300。
    import time as _time_mod
    _err = scraper._RateLimitedError(
        'HTTP 429 限流/拒絕停止（Retry-After: ' + '0' * 50 + '，片段: limited）',
        429, '0' * 50)
    assert _err.retry_after == '0' * 50
    assert _err.retry_after_seconds is None
    assert _err.retry_after_deadline is None
    assert _err.retry_after_issued_at is None
    assert _err.retry_after_clamped is None
    _tmpdir = tempfile.mkdtemp()
    _state_path = os.path.join(_tmpdir, 'state.json')
    _fixed = _time_mod.time()
    try:
        _code1, _sends1, _queries1, _state1 = _main_exit_case(
            [_err], True, fixed_time=_fixed, shared_state_path=_state_path)
        assert len(_queries1) == 1
        assert _state1['rate_limit_until'] == _fixed + 300, _state1
        assert _state1['rate_limit_until'] != _fixed
        _code2, _sends2, _queries2, _state2 = _main_exit_case(
            [(True, 9999.0, None)], True, fixed_time=_fixed,
            shared_state_path=_state_path)
        assert _code2 == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert _queries2 == []
        assert _sends2 == []
    finally:
        shutil.rmtree(_tmpdir, ignore_errors=True)


def test_http_retry_after_flaky_clock_first_sample_defaults_300():
    # Phase 1 真實路徑時鐘失敗：query 端首次 time.time() 拋錯時已驗證欄位全 None，
    # 原始 '0'*60+'120' 無法恢復、不得重解析截斷顯示值，落盤保守預設 now+300；
    # 同一標頭在時鐘正常時仍精確落盤 now+120（既有 delta 真實路徑測試不回歸）。
    _fixed = 1_700_000_000.0
    _headers = {'Retry-After': '0' * 60 + '120'}
    _res = _main_http_case(_headers, fixed_time=_fixed, fail_first_time_call=True)
    assert _res['first_posts'] == 1
    assert _res['first_state']['rate_limit_until'] == _fixed + 300, _res['first_state']
    assert _res['first_state']['rate_limit_until'] != _fixed + 120
    assert _res['second_posts'] == 0, _res
    assert _res['second_code'] == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _res['sends'] == []
    assert '有標頭，無法驗證' in _res['stdout'], _res['stdout']
    assert _res['first_state']['request_blocked'] == 'clock_unavailable'
    _res_ok = _main_http_case(_headers, fixed_time=_fixed)
    assert _res_ok['first_posts'] == 1
    assert _res_ok['first_state']['rate_limit_until'] == _fixed + 120, _res_ok['first_state']
    assert _res_ok['second_posts'] == 0, _res_ok
    assert _res_ok['sends'] == []


def test_http_retry_after_real_path_persists_pair_exact():
    # Phase 2 真實路徑落盤配對：tier1 例外 issued 與 deadline 同寫狀態檔，精確值。
    _fixed = 1_700_000_000.0
    _res = _main_http_case({'Retry-After': '120'}, fixed_time=_fixed)
    assert _res['first_posts'] == 1
    assert _res['first_state']['rate_limit_until'] == _fixed + 120, _res['first_state']
    assert _res['first_state']['rate_limit_issued_at'] == _fixed, _res['first_state']
    assert _res['second_posts'] == 0, _res
    assert _res['second_code'] == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _res['sends'] == []


def test_rate_limit_pair_cooldown_check_rollback_expiry_invalid_legacy():
    """Phase 2 冷卻檢查：配對有效時壁鐘回撥仍 rc7 且不改狀態；恰到期照常；
    無效配對警告後照常；legacy 回撥殘餘限制（僅 until 無 issued 時，remaining
    可能 >3600 而誤判失效照常查詢）僅釘選現行行為，文件記載留待 Phase 3。
    """
    _t = 1_700_000_000.0
    _ok = (True, 9999.0, None)
    # 回撥（近上限 pair）：now<issued → rc7、零查詢、零通知，且狀態檔 bytes 前後全等。
    _snapshot = []
    _code, _sends, _queries, _state = _main_exit_case(
        _ok, True, fixed_time=_t - 60,
        seed_state={'rate_limit_until': _t + 3600, 'rate_limit_issued_at': _t},
        state_snapshot_out=_snapshot)
    assert _code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries == [] and _sends == []
    assert len(_snapshot) == 1
    assert _snapshot[0]['exists'] is True
    assert _snapshot[0]['raw'] == _snapshot[0]['initial_raw'], _snapshot
    # 回撥（短 pair 在舊碼 remaining=3900>3600 會放行）：→ rc7 且印時鐘回撥警告。
    _stdout = []
    _code, _sends, _queries, _state = _main_exit_case(
        _ok, True, fixed_time=_t - 3600,
        seed_state={'rate_limit_until': _t + 300, 'rate_limit_issued_at': _t},
        stdout_out=_stdout)
    assert _code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries == [] and _sends == []
    assert '時鐘回撥' in _stdout[0], _stdout
    # 恰到期（now==until）：照常查詢 2 次、code 0。
    _code, _sends, _queries, _state = _main_exit_case(
        _ok, True, fixed_time=_t + 300,
        seed_state={'rate_limit_until': _t + 300, 'rate_limit_issued_at': _t})
    assert _code == 0
    assert len(_queries) == 2
    assert _sends == []
    # Active duration>3600 without the extended marker is unverifiable and stops;
    # a consistent, expired legacy pair remains safe to query.
    _snapshot, _stderr = [], []
    _code, _sends, _queries, _state = _main_exit_case(
        _ok, True, fixed_time=_t,
        seed_state={'rate_limit_until': _t + 10**6, 'rate_limit_issued_at': _t},
        state_snapshot_out=_snapshot, stderr_out=_stderr)
    assert _code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries == [] and _sends == []
    assert _snapshot[0]['raw'] == _snapshot[0]['initial_raw']
    assert _stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
    _code, _sends, _queries, _state = _main_exit_case(
        _ok, True, fixed_time=_t,
        seed_state={'rate_limit_until': _t - 100, 'rate_limit_issued_at': _t - 200})
    assert _code == 0 and len(_queries) == 2 and _sends == []
    # Until-only data over 3600 seconds may have lost its marker/pair; it cannot fall back
    # to legacy interpretation while the deadline may still be active.
    _snapshot, _stderr = [], []
    _code, _sends, _queries, _state = _main_exit_case(
        _ok, True, fixed_time=_t - 60,
        seed_state={'rate_limit_until': _t + 3600}, state_snapshot_out=_snapshot,
        stderr_out=_stderr)
    assert _code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries == [] and _sends == []
    assert _snapshot[0]['raw'] == _snapshot[0]['initial_raw']
    assert _stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']


def test_save_state_rate_limit_pair_merge():
    # Phase 2 merge 整對取捨：pair 不受 now 距過濾（回撥存活）、贏家整對同步、
    # legacy 贏家 pop issued、無效側無候選、平手 paired 優先。
    _t = 1_700_000_000.0
    _tmpdir = tempfile.mkdtemp()
    _state_path = os.path.join(_tmpdir, 'state.json')
    _real_state, _real_time = scraper.STATE_FILE, scraper.time
    _merge_now = [_t]

    def _write(state_dict):
        with open(_state_path, 'w', encoding='utf-8') as _f:
            json.dump(state_dict, _f)

    def _read():
        with open(_state_path, 'r', encoding='utf-8') as _f:
            return json.load(_f)

    def _save(state_dict):
        assert scraper.save_state(state_dict) is True
        return _read()

    scraper.STATE_FILE = _state_path
    scraper.time = types.SimpleNamespace(
        sleep=lambda s: None, time=lambda: _merge_now[0])
    try:
        # (a) 盤上 pair + merge now 遠早於 issued（大回撥）下 notified-only 存檔：
        #     pair 候選不受 now_filter，完整存活且 notified 寫入。
        _merge_now[0] = _t - 100000
        _write({'rate_limit_until': _t + 3600, 'rate_limit_issued_at': _t})
        _merged = _save({'version': 2, 'notified': {scraper.dedup_key(FUTURE): 3000.0}})
        assert _merged['rate_limit_until'] == _t + 3600, _merged
        assert _merged['rate_limit_issued_at'] == _t, _merged
        assert _merged['notified'][scraper.dedup_key(FUTURE)] == 3000.0, _merged
        # (b) incoming pair 較晚 vs 盤上 legacy：贏家 pair 連 issued 同步寫入。
        _merge_now[0] = _t
        _write({'rate_limit_until': _t + 120})
        _merged = _save({'rate_limit_until': _t + 300, 'rate_limit_issued_at': _t + 100})
        assert _merged['rate_limit_until'] == _t + 300, _merged
        assert _merged['rate_limit_issued_at'] == _t + 100, _merged
        # (c) incoming legacy 較晚 vs 盤上 pair：贏家 legacy 且 issued 被 pop（禁混搭）。
        _write({'rate_limit_until': _t + 300, 'rate_limit_issued_at': _t})
        _merged = _save({'rate_limit_until': _t + 400})
        assert _merged['rate_limit_until'] == _t + 400, _merged
        assert 'rate_limit_issued_at' not in _merged, _merged
        # (d) incoming 無效 pair（duration>3600）無候選：盤上有效 pair 存活。
        _write({'rate_limit_until': _t + 300, 'rate_limit_issued_at': _t})
        _merged = _save({'rate_limit_until': _t + 10000, 'rate_limit_issued_at': _t})
        assert _merged['rate_limit_until'] == _t + 300, _merged
        assert _merged['rate_limit_issued_at'] == _t, _merged
        # 平手（until 相同）：paired 優先於 legacy。
        _write({'rate_limit_until': _t + 300})
        _merged = _save({'rate_limit_until': _t + 300, 'rate_limit_issued_at': _t})
        assert _merged['rate_limit_until'] == _t + 300, _merged
        assert _merged['rate_limit_issued_at'] == _t, _merged
        # 雙 paired 平手（until 相同）：issued 較大者勝（確定性 tiebreak）。
        _write({'rate_limit_until': _t + 300, 'rate_limit_issued_at': _t})
        _merged = _save({'rate_limit_until': _t + 300, 'rate_limit_issued_at': _t + 100})
        assert _merged['rate_limit_until'] == _t + 300, _merged
        assert _merged['rate_limit_issued_at'] == _t + 100, _merged
        # 合法但已到期的 pair 保留；矛盾的過期 pair 則由專用測試釘選為 fail-closed。
        _write({'rate_limit_until': _t - 100, 'rate_limit_issued_at': _t - 200})
        _merged = _save({'rate_limit_until': _t - 100, 'rate_limit_issued_at': _t - 200})
        assert _merged['rate_limit_until'] == _t - 100, _merged
        assert _merged['rate_limit_issued_at'] == _t - 200, _merged
    finally:
        scraper.STATE_FILE = _real_state
        scraper.time = _real_time
        shutil.rmtree(_tmpdir, ignore_errors=True)


def test_rate_limit_invalid_until_types_fail_closed_without_revealing_values():
    # Invalid/unknown deadlines cannot prove cooldown expiry; stop and preserve source bytes.
    _t = 1_700_000_000.0
    _ok_empty = (True, None, None)
    _invalid_values = [
        'bogus_secretmarker', str(int(_t + 600)), True, None, [1], {'x': 1},
        float('inf'), float('nan'), 10**400,
    ]
    for _seed_value in _invalid_values:
        _stdout = []
        _stderr, _snapshot = [], []
        _code, _sends, _queries, _state = _main_exit_case(
            _ok_empty, True, fixed_time=_t,
            seed_state={'rate_limit_until': _seed_value}, stdout_out=_stdout,
            stderr_out=_stderr, state_snapshot_out=_snapshot)
        assert _code == scraper.EXIT_RATE_LIMITED_INCOMPLETE, (_seed_value, _stdout)
        assert _queries == [], (_seed_value, _stdout)
        assert _sends == [], _seed_value
        assert '無法驗證' in _stdout[0], (_seed_value, _stdout)
        assert 'secretmarker' not in _stdout[0], _stdout
        assert _snapshot[0]['raw'] == _snapshot[0]['initial_raw']
        assert _stderr == [scraper.STOP_REASON_PREFIX + scraper.STOP_REASON_RATE_LIMIT_COOLDOWN + '\n']
    # Finite expired deadlines and no cooldown fields remain safe to query.
    for _seed in ({'rate_limit_until': -5}, {'rate_limit_until': 0}, {}):
        _stdout = []
        _code, _sends, _queries, _state = _main_exit_case(
            _ok_empty, True, fixed_time=_t,
            seed_state=_seed or None, stdout_out=_stdout)
        assert _code == 0, (_seed, _stdout)
        assert len(_queries) == 2, (_seed, _stdout)
        assert _sends == [], _seed
        assert 'rate_limit_until 型別無效' not in _stdout[0], (_seed, _stdout)


def test_rate_limit_legacy_exact_expiry_and_cooldown_bytes_unchanged():
    # legacy 恰到期：until==now 照常（非 <=），until==now+0.001 仍 rc7；常規冷卻輪
    # （非回撥）以非正規 JSON bytes 種入 pair，rc7 返回後狀態檔 bytes 前後全等。
    _t = 1_700_000_000.0
    _ok_empty = (True, None, None)
    _code, _sends, _queries, _state = _main_exit_case(
        _ok_empty, True, fixed_time=_t, seed_state={'rate_limit_until': _t})
    assert _code == 0
    assert len(_queries) == 2
    assert _sends == []
    _code, _sends, _queries, _state = _main_exit_case(
        _ok_empty, True, fixed_time=_t, seed_state={'rate_limit_until': _t + 0.001})
    assert _code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert _queries == []
    assert _sends == []
    _tmpdir = tempfile.mkdtemp()
    _state_path = os.path.join(_tmpdir, 'state.json')
    _raw_seed = (
        b'{  "rate_limit_issued_at" : 1700000000.0 ,'
        b'  "rate_limit_until" : 1700000300.0 , "note" : "keep" }')
    try:
        with open(_state_path, 'wb') as _f:
            _f.write(_raw_seed)
        _code, _sends, _queries, _state = _main_exit_case(
            _ok_empty, True, fixed_time=_t, shared_state_path=_state_path)
        assert _code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert _queries == []
        assert _sends == []
        with open(_state_path, 'rb') as _f:
            assert _f.read() == _raw_seed
    finally:
        shutil.rmtree(_tmpdir, ignore_errors=True)
def _partial_day_query(date, rt):
    # 單源失敗 + 單源空回應（無價）：B2 分類應計 partial
    return (False, None, 'boom') if rt == 'Ct' else (True, None, None)


def test_partial_classification_mixed_summary_streak1_no_alert_code0():
    # B2/F2：單源失敗+單源空 → partial；摘要四類；單輪 exit0、streak 落盤=1、未達門檻不告警
    out = []
    code, sends, queries, state = _main_exit_case(
        _partial_day_query, True, stdout_out=out)
    assert code == 0
    assert sends == []
    assert len(queries) == 2
    assert '部分失敗 1 天' in out[0]
    assert '成功 0 天' in out[0] and '失敗 0 天' in out[0] and '未完成 0 天' in out[0]
    assert state.get('partial_failure_streak') == 1
    assert 'last_partial_failure_alert' not in state


def test_partial_streak_three_rounds_alert_third_round_resets():
    # B2/F2：同狀態檔連續三輪 main 皆 partial → 第 3 輪發部分失敗告警（含統計與 streak），
    # 送達後 streak 歸 0 並寫 last_partial_failure_alert；告警本身不改 exit（維持 0）
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    try:
        out1, out2, out3 = [], [], []
        code1, sends1, _q1, state1 = _main_exit_case(
            _partial_day_query, True, reuse_state_path=state_path, stdout_out=out1)
        assert code1 == 0 and sends1 == []
        assert state1.get('partial_failure_streak') == 1
        assert '_partial_failure_streak_absolute' not in state1
        assert '_partial_failure_alert_absolute' not in state1
        code2, sends2, _q2, state2 = _main_exit_case(
            _partial_day_query, True, reuse_state_path=state_path, stdout_out=out2)
        assert code2 == 0 and sends2 == []
        assert state2.get('partial_failure_streak') == 2
        assert '_partial_failure_streak_absolute' not in state2
        assert '_partial_failure_alert_absolute' not in state2
        code3, sends3, _q3, state3 = _main_exit_case(
            _partial_day_query, True, reuse_state_path=state_path, stdout_out=out3)
        assert code3 == 0
        assert len(sends3) == 1
        assert '部分失敗' in sends3[0] and '連續部分失敗輪數: 3' in sends3[0]
        assert '部分失敗 1 天' in sends3[0] and '成功 0 天' in sends3[0]
        assert state3.get('partial_failure_streak') == 0
        assert state3.get('last_partial_failure_alert', 0) > 0
        assert '_partial_failure_streak_absolute' not in state3
        assert '_partial_failure_alert_absolute' not in state3
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_partial_failure_alert_cooldown_gate_and_boundary():
    # B2/F2：冷卻未到期不告警且保留 streak；恰到期（>=）送出並歸 0
    fixed = 1_700_000_000.0
    cooldown = scraper.FAILURE_ALERT_COOLDOWN_SECONDS
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, True, fixed_time=fixed,
        seed_state={'partial_failure_streak': 2, 'last_partial_failure_alert': fixed - 1})
    assert code == 0 and sends == []
    assert state.get('partial_failure_streak') == 3
    assert state.get('last_partial_failure_alert') == fixed - 1
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, True, fixed_time=fixed,
        seed_state={'partial_failure_streak': 2,
                    'last_partial_failure_alert': fixed - cooldown})
    assert code == 0 and len(sends) == 1
    assert '連續部分失敗輪數: 3' in sends[0]
    assert state.get('partial_failure_streak') == 0
    assert state.get('last_partial_failure_alert') == fixed


def test_partial_failure_alert_send_failure_retains_streak():
    # B2/F2：部分失敗告警未送達 → 保留 streak（本次遞增後的值）下輪重試，不寫冷卻、不改 exit
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, False, seed_state={'partial_failure_streak': 2})
    assert code == 0
    assert len(sends) == 1 and '連續部分失敗輪數: 3' in sends[0]
    assert state.get('partial_failure_streak') == 3
    assert 'last_partial_failure_alert' not in state
    # 告警已送達但落盤失敗 → 不印「計數歸零」誤報，改註明冷卻／計數未落盤、下輪可能重複告警；落盤失敗→exit 8
    out = []
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, True, save_result=False, stdout_out=out,
        seed_state={'partial_failure_streak': 2})
    assert code == 8
    assert len(sends) == 1 and '連續部分失敗輪數: 3' in sends[0]
    assert '部分失敗告警已送達，但冷卻／計數未落盤，下輪可能重複告警' in out[0]
    assert 'partial_failure_streak（告警送達後歸零與冷卻）未落盤' in out[0]
    assert '計數歸零' not in out[0]
    # 第三段：告警送出拋例外 → 視為未送出、落盤成功保留 streak=3、不改 exit，印例外行與保留宣稱
    out = []
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, [RuntimeError('boom')], stdout_out=out,
        seed_state={'partial_failure_streak': 2})
    assert code == 0
    assert len(sends) == 1
    assert state.get('partial_failure_streak') == 3
    assert '保留連續部分失敗計數，下輪將再嘗試' in out[0]
    assert '部分失敗告警送出例外（RuntimeError）' in out[0]


def test_partial_streak_persist_failure_exit8_and_warnings():
    # Phase 3：streak 落盤失敗（遞增／歸零／保留）→ exit 8 且印對應標籤警告（本輪無更高優先序時）
    # (a) 空狀態連三輪 partial，每輪落盤失敗：皆回 exit 8、無 streak 落盤、不誤報計數歸零
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    try:
        for _round in range(3):
            out = []
            code, sends, _q, state = _main_exit_case(
                _partial_day_query, True, reuse_state_path=state_path,
                save_raises=True, stdout_out=out)
            assert code == 8
            assert sends == []
            assert 'partial_failure_streak（遞增）未落盤' in out[0]
            assert 'partial_failure_streak' not in state
            assert '計數歸零' not in out[0]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    # (b) 乾淨重置失敗：歸零落盤失敗 → exit 8、state streak 仍為種入值 2
    out = []
    code, sends, _q, state = _main_exit_case(
        (True, None, None), True, seed_state={'partial_failure_streak': 2},
        save_raises=True, stdout_out=out)
    assert code == 8
    assert '（歸零）未落盤' in out[0]
    assert state.get('partial_failure_streak') == 2
    # (c) 告警未送達且保留落盤失敗 → exit 8、不得宣稱已保留下輪再試、state streak 不變且無冷卻鍵
    out = []
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, False, seed_state={'partial_failure_streak': 2},
        save_raises=True, stdout_out=out)
    assert code == 8
    assert len(sends) == 1
    assert '（保留）未落盤' in out[0]
    assert '保留連續部分失敗計數，下輪將再嘗試' not in out[0]
    assert state.get('partial_failure_streak') == 2
    assert 'last_partial_failure_alert' not in state
    # (d) rc7 抑制 8：3 日 stopped 降級序列（day1 雙源失敗、day2 Ct ok-empty+Ez429）seed streak=2、
    # 告警已送達但歸零與冷卻落盤失敗 → exit 7（優先於 8）、state streak 仍 2 且無冷卻鍵
    fixed = 1_700_000_000.0
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    _d0 = datetime.strptime(FUTURE, '%Y-%m-%d')
    _dates = [(_d0 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(3)]
    out = []
    code, sends, _q, state = _main_exit_case(
        [(False, None, 'boom'), (False, None, 'boom'), (True, None, None), stop],
        True, start_date=_dates[0], end_date=_dates[2], fixed_time=fixed, stdout_out=out,
        seed_state={'partial_failure_streak': 2}, save_raises=True)
    assert code == 7
    assert len(sends) == 1
    assert 'partial_failure_streak（告警送達後歸零與冷卻）未落盤' in out[0]
    assert state.get('partial_failure_streak') == 2
    assert 'last_partial_failure_alert' not in state
    # (e) rc4 抑制 8：單日 Ct 有價便宜票送出失敗（先）+ Ez 失敗 partial，告警送達（後）但落盤失敗 → exit 4、不標記 notified
    out = []
    code, sends, _q, state = _main_exit_case(
        [(True, 3999.0, None), (False, None, 'boom')],
        [False, True], seed_state={'partial_failure_streak': 2},
        save_raises=True, stdout_out=out)
    assert code == 4
    assert len(sends) == 2
    assert 'partial_failure_streak（告警送達後歸零與冷卻）未落盤' in out[0]
    assert state.get('partial_failure_streak') == 2
    assert scraper.dedup_key(FUTURE) not in state.get('notified', {})


def test_partial_failure_alert_time_exception_skips_alert_exit8():
    # Phase 4：達門檻輪 time.time() 拋例外 → 略過本輪告警、streak 仍遞增落盤、本輪 exit 0 時回 exit 8
    out = []
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, True, seed_state={'partial_failure_streak': 2},
        time_raises=True, stdout_out=out)
    assert code == 8
    assert sends == []
    assert '部分失敗告警時間取得例外（RuntimeError），略過本輪告警' in out[0]
    assert state.get('partial_failure_streak') == 3
    assert 'last_partial_failure_alert' not in state
    # 第二子情境：同加 save_raises → 遞增未落盤警告、state streak 仍為種入值 2、exit 仍 8
    out = []
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, True, seed_state={'partial_failure_streak': 2},
        time_raises=True, save_raises=True, stdout_out=out)
    assert code == 8
    assert sends == []
    assert '部分失敗告警時間取得例外（RuntimeError），略過本輪告警' in out[0]
    assert '（遞增）未落盤' in out[0]
    assert state.get('partial_failure_streak') == 2
    assert 'last_partial_failure_alert' not in state
    # 第三子情境（全掛時間例外）：全掛輪 time.time() 拋例外 → 略過告警、不寫冷卻、視同未送出 exit 3，streak 不異動
    out = []
    code, sends, _q, state = _main_exit_case(
        (False, None, 'boom'), True, time_raises=True, stdout_out=out,
        seed_state={'partial_failure_streak': 2})
    assert code == 3
    assert sends == []
    assert '全部查詢失敗時間取得例外（RuntimeError），略過本次告警' in out[0]
    assert state.get('partial_failure_streak') == 2
    # 第四子情境：3 日 stopped 降級序列時間例外，exit 8 被限流 exit 7 抑制，streak 仍遞增落盤為 3
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    _d0 = datetime.strptime(FUTURE, '%Y-%m-%d')
    _dates = [(_d0 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(3)]
    code, sends, _q, state = _main_exit_case(
        [(False, None, 'boom'), (False, None, 'boom'), (True, None, None), stop],
        True, start_date=_dates[0], end_date=_dates[2], time_raises=True,
        seed_state={'partial_failure_streak': 2})
    assert code == 7
    assert sends == []
    assert state.get('partial_failure_streak') == 3
    assert 'last_partial_failure_alert' not in state
    # 第五子情境（送達後取樣例外）：決策時鐘正常、送出時翻轉為例外 → 已送達但冷卻未取得，
    # 不歸零、改以遞增標籤落盤 streak=3、本輪 exit 0 時回 exit 8
    _t0 = 1_700_000_000.0
    _box = {'now': _t0}

    def _send_break_clock(text):
        _box['now'] = RuntimeError('clock broken')
        return True

    out = []
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, _send_break_clock, seed_state={'partial_failure_streak': 2},
        clock_box=_box, stdout_out=out)
    assert code == 8
    assert len(sends) == 1
    assert '冷卻時間未取得（RuntimeError）' in out[0]
    assert '計數歸零' not in out[0]
    assert state.get('partial_failure_streak') == 3
    assert 'last_partial_failure_alert' not in state
    # 第六子情境（送達後取樣非法戳）：送出後時鐘回傳 0（非正，validator 拒絕視同例外）→
    # 同樣不歸零、遞增落盤 streak=3、回 exit 8，例外類別名為合成的 ValueError
    _box2 = {'now': _t0}

    def _send_zero_clock(text):
        _box2['now'] = 0
        return True

    out = []
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, _send_zero_clock, seed_state={'partial_failure_streak': 2},
        clock_box=_box2, stdout_out=out)
    assert code == 8
    assert len(sends) == 1
    assert '冷卻時間未取得（ValueError）' in out[0]
    assert '計數歸零' not in out[0]
    assert state.get('partial_failure_streak') == 3
    assert 'last_partial_failure_alert' not in state


def test_total_failure_alert_invalid_decision_clock_skips_alert_exit3():
    # Round3：全掛決策取樣未驗有限正數時，NaN 比較恆 False 會誤判冷卻期內回 rc2；
    # 非有限/非正決策戳須經 validator 視同取時例外 → 略過告警、視同未送出 rc3、不寫冷卻
    _expired = 1_700_000_000 - scraper.FAILURE_ALERT_COOLDOWN_SECONDS - 1
    for _v in (float('nan'), float('inf'), float('-inf'), 0, -1):
        out = []
        code, sends, _q, state = _main_exit_case(
            (False, None, 'boom'), True, clock_box={'now': _v}, stdout_out=out,
            seed_state={'partial_failure_streak': 2, 'last_failure_alert': _expired})
        assert code == 3, (_v, code, out)
        assert sends == [], _v
        assert '全部查詢失敗時間取得例外（ValueError）' in out[0], _v
        assert '冷卻期內' not in out[0], _v
        assert state['last_failure_alert'] == _expired, _v
        assert state.get('partial_failure_streak') == 2, _v


def test_partial_failure_alert_invalid_decision_clock_skips_alert_exit8():
    # Round3：部分失敗決策取樣同理——NaN/負/零比較恆 False 誤判冷卻期內 rc0、+Inf 誤送告警；
    # 經 validator 無效後走既有時間取得失敗路徑：略過告警、尾段遞增落盤、rc8（優先序抑制見末段）
    for _v in (float('nan'), float('inf'), float('-inf'), 0, -1):
        out = []
        code, sends, _q, state = _main_exit_case(
            _partial_day_query, True, clock_box={'now': _v}, stdout_out=out,
            seed_state={'partial_failure_streak': 2})
        assert code == 8, (_v, code, out)
        assert sends == [], _v
        assert '部分失敗告警時間取得例外（ValueError），略過本輪告警' in out[0], _v
        assert '冷卻期內' not in out[0], _v
        assert '計數歸零' not in out[0], _v
        assert state.get('partial_failure_streak') == 3, _v
        assert 'last_partial_failure_alert' not in state, _v
    # (a) rc7 抑制 8：3 日 stopped 降級序列（day1 雙源失敗、day2 Ct ok-empty+Ez429）決策 NaN → code 7
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    _d0 = datetime.strptime(FUTURE, '%Y-%m-%d')
    _dates = [(_d0 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(3)]
    out = []
    code, sends, _q, state = _main_exit_case(
        [(False, None, 'boom'), (False, None, 'boom'), (True, None, None), stop],
        True, start_date=_dates[0], end_date=_dates[2], stdout_out=out,
        clock_box={'now': float('nan')}, seed_state={'partial_failure_streak': 2})
    assert code == 7
    assert sends == []
    assert state.get('partial_failure_streak') == 3
    assert 'last_partial_failure_alert' not in state
    assert '部分失敗告警時間取得例外（ValueError），略過本輪告警' in out[0]
    # (b) rc4 抑制 8：單日 Ct 有價（便宜批送出失敗先行）決策 +Inf → 不送部分告警、code 仍 4
    out = []
    code, sends, _q, state = _main_exit_case(
        [(True, 3999.0, None), (False, None, 'boom')], False, stdout_out=out,
        clock_box={'now': float('inf')}, seed_state={'partial_failure_streak': 2})
    assert code == 4
    assert len(sends) == 1 and '連續部分失敗輪數' not in sends[0]
    assert state.get('partial_failure_streak') == 3
    assert '部分失敗告警時間取得例外（ValueError），略過本輪告警' in out[0]


def test_partial_alert_clock_rollback_during_send_persists_post_send_cooldown():
    # 新 P2：告警決策戳 T0、送出期間時鐘回撥至 T0-120 → 冷卻錨點須為送達後戳且精確落盤，
    # 之後 6 小時內（T0-60 與 T0+60）連續降級不得重發部分失敗告警
    _t0 = 1_700_000_000.0
    box = {'now': _t0}
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    try:
        def _send_flip(text):
            box['now'] = _t0 - 120
            return True

        out = []
        code, sends, _q, state = _main_exit_case(
            _partial_day_query, _send_flip, seed_state={'partial_failure_streak': 2},
            clock_box=box, reuse_state_path=state_path, stdout_out=out)
        assert box['now'] == _t0 - 120
        assert len(sends) == 1
        assert code == 0
        assert state.get('partial_failure_streak') == 0
        assert state.get('last_partial_failure_alert') == _t0 - 120
        assert '_partial_failure_streak_absolute' not in state
        assert '_partial_failure_alert_absolute' not in state
        assert '計數歸零' in out[0]
        assert '未落盤' not in out[0]
        # 續跑（不 seed）：回撥後大幅未逾 6h 冷卻，連續降級僅遞增、不重告警；
        # 自歸零後需三輪才達門檻，故 T0-60 連跑兩輪至 streak=2，T0+60 第三輪達門檻被冷卻擋下
        code, sends, _q, state = _main_exit_case(
            _partial_day_query, True, fixed_time=_t0 - 60,
            reuse_state_path=state_path)
        assert code == 0 and sends == []
        assert state.get('partial_failure_streak') == 1
        assert state.get('last_partial_failure_alert') == _t0 - 120
        code, sends, _q, state = _main_exit_case(
            _partial_day_query, True, fixed_time=_t0 - 60,
            reuse_state_path=state_path)
        assert sends == []
        assert state.get('partial_failure_streak') == 2
        assert state.get('last_partial_failure_alert') == _t0 - 120
        code, sends, _q, state = _main_exit_case(
            _partial_day_query, True, fixed_time=_t0 + 60,
            reuse_state_path=state_path)
        assert sends == []
        assert state.get('partial_failure_streak') == 3
        assert state.get('last_partial_failure_alert') == _t0 - 120
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_partial_alert_intent_future_paired_with_streak_rejected_atomically():
    # 新 P2：成對 intent（streak 歸零 + 未來冷卻戳）相對 merge 時鐘為已知未來值 → 整筆拒絕、
    # 原子不寫檔；僅 alert intent 未來（無 streak intent）則維持回退自癒
    real_state = scraper.STATE_FILE
    real_time = scraper.time
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.STATE_FILE = state_path
    _t0 = 1_700_000_000.0
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2, 'sentinel_keep': 'x'}, f)
        with open(state_path, 'r', encoding='utf-8') as f:
            _original_text = f.read()
        scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _t0)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert scraper.save_state(
                {'_partial_failure_streak_absolute': 0,
                 '_partial_failure_alert_absolute': _t0 + 120}) is False
        assert '無法寫入狀態檔' in buf.getvalue()
        with open(state_path, 'r', encoding='utf-8') as f:
            assert f.read() == _original_text
        # 鎖已釋放：正常存檔仍可成功
        assert scraper.save_state({'partial_failure_streak': 3}) is True
        # 對照子情境：僅 alert intent 未來（無 streak intent）→ 回 True、回退自癒：
        # streak 保留 3、無冷卻鍵、sentinel 保留、intent 鍵不落盤
        assert scraper.save_state(
            {'_partial_failure_alert_absolute': _t0 + 120}) is True
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged.get('partial_failure_streak') == 3
        assert merged.get('sentinel_keep') == 'x'
        assert 'last_partial_failure_alert' not in merged
        assert '_partial_failure_alert_absolute' not in merged
        assert '_partial_failure_streak_absolute' not in merged
        # (i) 成對 + alert intent 型別無效（'bad'）→ fail-closed 整筆拒絕、檔案逐字不變（獨立種子）
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2, 'sentinel_keep': 'x'}, f)
        with open(state_path, 'r', encoding='utf-8') as f:
            _seed_text = f.read()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            assert scraper.save_state(
                {'_partial_failure_streak_absolute': 0,
                 '_partial_failure_alert_absolute': 'bad'}) is False
        assert '無法寫入狀態檔' in buf.getvalue()
        with open(state_path, 'r', encoding='utf-8') as f:
            assert f.read() == _seed_text
        # (ii) 成對 + 合法戳但 merge 取時拋例外 → 同樣整筆拒絕、檔案不變（patch 期間結束還原）
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2, 'sentinel_keep': 'x'}, f)
        with open(state_path, 'r', encoding='utf-8') as f:
            _seed_text = f.read()

        def _raising_time():
            raise RuntimeError('merge clock broken')

        scraper.time.time = _raising_time
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert scraper.save_state(
                    {'_partial_failure_streak_absolute': 0,
                     '_partial_failure_alert_absolute': _t0 + 120}) is False
            assert '無法寫入狀態檔' in buf.getvalue()
        finally:
            scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _t0)
        with open(state_path, 'r', encoding='utf-8') as f:
            assert f.read() == _seed_text
        # (iii) 既有子情境不受擴張影響：獨立種子下成對未來戳仍拒絕、僅 standalone 未來 intent 仍回 True 回退
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2, 'sentinel_keep': 'x'}, f)
        with open(state_path, 'r', encoding='utf-8') as f:
            _seed_text = f.read()
        assert scraper.save_state(
            {'_partial_failure_streak_absolute': 0,
             '_partial_failure_alert_absolute': _t0 + 120}) is False
        with open(state_path, 'r', encoding='utf-8') as f:
            assert f.read() == _seed_text
        assert scraper.save_state(
            {'_partial_failure_alert_absolute': _t0 + 120}) is True
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged.get('partial_failure_streak') == 2
        assert merged.get('sentinel_keep') == 'x'
        assert 'last_partial_failure_alert' not in merged
        assert '_partial_failure_alert_absolute' not in merged
        # (iv) 成對 + 合法戳但 merge 時鐘回傳 NaN → 經有限性把關視同取時失敗整筆拒絕、檔案不變
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2, 'sentinel_keep': 'x'}, f)
        with open(state_path, 'r', encoding='utf-8') as f:
            _seed_text = f.read()
        scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: float('nan'))
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert scraper.save_state(
                    {'_partial_failure_streak_absolute': 0,
                     '_partial_failure_alert_absolute': _t0 + 120}) is False
            assert '無法寫入狀態檔' in buf.getvalue()
        finally:
            scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _t0)
        with open(state_path, 'r', encoding='utf-8') as f:
            assert f.read() == _seed_text
        assert scraper.save_state({'partial_failure_streak': 3}) is True
        # (v) standalone alert intent + merge 時鐘回 0 → validator 視同取時失敗（None 不過濾）：回 True 且冷卻保留該戳
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2, 'sentinel_keep': 'x'}, f)
        scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: 0)
        try:
            assert scraper.save_state(
                {'_partial_failure_alert_absolute': _t0}) is True
        finally:
            scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _t0)
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged.get('last_partial_failure_alert') == _t0
        assert merged.get('partial_failure_streak') == 2
        assert merged.get('sentinel_keep') == 'x'
        assert '_partial_failure_alert_absolute' not in merged
        # (vi) 成對 + merge 時鐘回 0 → _partial_now=None 觸發 fail-closed：回 False、檔案逐字不變
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2, 'sentinel_keep': 'x'}, f)
        with open(state_path, 'r', encoding='utf-8') as f:
            _seed_text = f.read()
        scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: 0)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                assert scraper.save_state(
                    {'_partial_failure_streak_absolute': 0,
                     '_partial_failure_alert_absolute': _t0}) is False
            assert '無法寫入狀態檔' in buf.getvalue()
        finally:
            scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _t0)
        with open(state_path, 'r', encoding='utf-8') as f:
            assert f.read() == _seed_text
    finally:
        scraper.STATE_FILE = real_state
        scraper.time = real_time
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_partial_streak_clean_round_resets_to_zero():
    # B2/F2：完全乾淨輪（partial=0、failed=0、incomplete=0）→ streak 歸 0，冷卻時間戳保留
    fixed = 1_700_000_000.0
    code, sends, _q, state = _main_exit_case(
        (True, None, None), True, fixed_time=fixed,
        seed_state={'partial_failure_streak': 2,
                    'last_partial_failure_alert': fixed - 100000})
    assert code == 0 and sends == []
    assert state.get('partial_failure_streak') == 0
    assert state.get('last_partial_failure_alert') == fixed - 100000


def test_partial_streak_untouched_when_rate_limit_cooldown_early_exit():
    # 整合（PR16 冷卻早退 × B2 streak）：Retry-After 冷卻配對未到期時，main() 開輪檢查
    # 零查詢直接 rc7、不印涵蓋統計、不異動 streak 與冷卻配對
    _t0 = 1_700_000_000.0
    out = []
    code, sends, queries, state = _main_exit_case(
        _partial_day_query, True, fixed_time=_t0, stdout_out=out,
        seed_state={'partial_failure_streak': 2,
                    'rate_limit_until': _t0 + 600,
                    'rate_limit_issued_at': _t0 - 10})
    assert code == 7
    assert queries == []
    assert sends == []
    assert state.get('partial_failure_streak') == 2
    assert state.get('rate_limit_until') == _t0 + 600
    assert state.get('rate_limit_issued_at') == _t0 - 10
    assert '涵蓋統計' not in out[0]


def test_partial_streak_untouched_on_total_failure_and_early_return():
    # B2/F2：全掛輪不遞增不歸零（streak 原值保留）；config 早期返回輪（exit1）同樣不異動。
    # 檔內植入 intent 鍵時 load_state 已剔除，全掛輪僅寫 last_failure_alert delta 不得消費 intent（streak 不異動）
    code, sends, _q, state = _main_exit_case(
        (False, None, 'boom'), True,
        seed_state={'partial_failure_streak': 2,
                    '_partial_failure_streak_absolute': 999,
                    '_partial_failure_alert_absolute': 1234567890})
    assert code == 2 and len(sends) == 1 and '全部查詢失敗' in sends[0]
    assert state.get('partial_failure_streak') == 2
    assert 'last_partial_failure_alert' not in state
    assert '_partial_failure_streak_absolute' not in state
    assert '_partial_failure_alert_absolute' not in state
    code, sends, queries, state = _main_exit_case(
        (True, None, None), True, start_date='2020-01-01', end_date='2020-01-02',
        seed_state={'partial_failure_streak': 2})
    assert code == 1 and sends == [] and queries == []
    assert state.get('partial_failure_streak') == 2


def test_partial_streak_mixed_failed_day_counts_as_degraded_round():
    # Phase 2：降級輪定義——有失敗日（ok>0）亦遞增 streak；seed 2 + 本輪降級達門檻 3 → 告警送達歸 0 並寫冷卻
    fixed = 1_700_000_000.0
    code, sends, _q, state = _main_exit_case(
        [(False, None, 'boom'), (False, None, 'boom'),
         (True, None, None), (True, None, None)],
        True, start_date=FUTURE, end_date=FUTURE2, fixed_time=fixed,
        seed_state={'partial_failure_streak': 2})
    assert code == 0
    assert len(sends) == 1 and '連續部分失敗輪數: 3' in sends[0]
    assert f"航線: {fake_config.FROM_CITY}->{fake_config.TO_CITY}" in sends[0]
    assert '觀察到的失敗原因：其他查詢失敗' in sends[0]
    assert '請檢查網路連線與 ezTravel API 狀態' in sends[0]
    assert '遇限流/拒絕停止' not in sends[0]
    assert _coverage_tuple(sends[0]) == (1, 0, 1, 0)
    assert state.get('partial_failure_streak') == 0
    assert state.get('last_partial_failure_alert') == fixed
    # 第二子情境（3 日）：day1 兩源失敗、day2 Ct ok-empty 後 Ez 429 停止 → failed>0 即遞增（streak 1）、code 7
    # （day2 首源 ok-empty 使 ok>0 而非全掛輪；涵蓋仍 failed 1 + incomplete 2，斷言不變）
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    _d0 = datetime.strptime(FUTURE, '%Y-%m-%d')
    _dates = [(_d0 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(3)]
    out = []
    code, sends, _q, state = _main_exit_case(
        [(False, None, 'boom'), (False, None, 'boom'), (True, None, None), stop],
        True, start_date=_dates[0], end_date=_dates[2], fixed_time=fixed, stdout_out=out)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert sends == []
    assert _coverage_tuple(out[0]) == (0, 0, 1, 2)
    assert state.get('partial_failure_streak') == 1
    # 第三子情境（3 日）：同第二子情境序列但 seed streak=2 達門檻 → stopped 告警送達歸 0，exit 仍 7
    out = []
    code, sends, _q, state = _main_exit_case(
        [(False, None, 'boom'), (False, None, 'boom'), (True, None, None), stop],
        True, start_date=_dates[0], end_date=_dates[2], fixed_time=fixed, stdout_out=out,
        seed_state={'partial_failure_streak': 2})
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(sends) == 1
    assert f"航線: {fake_config.FROM_CITY}->{fake_config.TO_CITY}" in sends[0]
    assert f"本輪並於 {_dates[1]} 遇限流/拒絕停止（HTTP 429，Retry-After: 無）" in sends[0]
    assert _coverage_tuple(sends[0]) == (0, 0, 1, 2)
    assert state.get('partial_failure_streak') == 0
    assert state.get('last_partial_failure_alert') == fixed


def test_partial_streak_degraded_three_rounds_alert_third():
    # Phase 2：同狀態檔連跑三輪降級混合序列（day1 全失敗 + day2 ok-empty）→ streak 1→2→第3輪告警歸 0
    fixed = 1_700_000_000.0
    _seq = [(False, None, 'boom'), (False, None, 'boom'),
            (True, None, None), (True, None, None)]
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    try:
        out1, out2, out3 = [], [], []
        code1, sends1, _q1, state1 = _main_exit_case(
            list(_seq), True, start_date=FUTURE, end_date=FUTURE2, fixed_time=fixed,
            reuse_state_path=state_path, stdout_out=out1)
        assert code1 == 0 and sends1 == []
        assert _coverage_tuple(out1[0]) == (1, 0, 1, 0)
        assert state1.get('partial_failure_streak') == 1
        code2, sends2, _q2, state2 = _main_exit_case(
            list(_seq), True, start_date=FUTURE, end_date=FUTURE2, fixed_time=fixed,
            reuse_state_path=state_path, stdout_out=out2)
        assert code2 == 0 and sends2 == []
        assert _coverage_tuple(out2[0]) == (1, 0, 1, 0)
        assert state2.get('partial_failure_streak') == 2
        code3, sends3, _q3, state3 = _main_exit_case(
            list(_seq), True, start_date=FUTURE, end_date=FUTURE2, fixed_time=fixed,
            reuse_state_path=state_path, stdout_out=out3)
        assert code3 == 0
        assert len(sends3) == 1 and '連續部分失敗輪數: 3' in sends3[0]
        assert _coverage_tuple(sends3[0]) == (1, 0, 1, 0)
        assert state3.get('partial_failure_streak') == 0
        assert state3.get('last_partial_failure_alert') == fixed
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_total_failure_alert_save_payload_only_last_failure_alert():
    # Phase 2：全掛告警已送達只寫冷卻 delta，payload 不得含全快照（含舊 plain streak）
    fixed = 1_700_000_000.0
    calls, out = [], []
    code, sends, _q, state = _main_exit_case(
        (False, None, 'boom'), True, fixed_time=fixed,
        seed_state={'partial_failure_streak': 2}, save_calls_out=calls, stdout_out=out)
    assert code == 2
    assert calls
    assert len(calls) == 1 and calls[0] == {'last_failure_alert': fixed}
    assert all(set(c.keys()) == {'last_failure_alert'} for c in calls)
    assert state.get('partial_failure_streak') == 2


def test_total_failure_alert_clock_rollback_during_send_writes_post_send_cooldown():
    # Round2：全掛告警決策戳 T0、送出期間時鐘回撥至 T0-120 → 冷卻 delta 須為送達後戳精確落盤，
    # 續跑在冷卻期內（T0-60）略過告警；送達後取樣例外時不呼叫 save、舊冷卻值不被覆寫
    _t0 = 1_700_000_000.0
    _old = _t0 - scraper.FAILURE_ALERT_COOLDOWN_SECONDS - 1
    box = {'now': _t0}
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    try:
        def _send_flip(text):
            box['now'] = _t0 - 120
            return True

        code, sends, _q, state = _main_exit_case(
            (False, None, 'boom'), _send_flip, reuse_state_path=state_path,
            clock_box=box,
            seed_state={'partial_failure_streak': 2, 'last_failure_alert': _old})
        assert code == 2
        assert len(sends) == 1
        assert state['last_failure_alert'] == _t0 - 120
        assert state.get('partial_failure_streak') == 2
        assert 'last_partial_failure_alert' not in state
        # 續跑：同狀態檔、fixed_time=T0-60 仍在 6h 冷卻期內 → 略過告警（exit 2 語意不變）、冷卻不變
        code, sends, _q, state = _main_exit_case(
            (False, None, 'boom'), True, fixed_time=_t0 - 60,
            reuse_state_path=state_path)
        assert code == 2
        assert sends == []
        assert state['last_failure_alert'] == _t0 - 120
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    # 第二子情境（送達後取樣例外）：翻轉為 RuntimeError 後回 True → 不寫冷卻、舊值保留、exit 仍 2
    _box2 = {'now': _t0}

    def _send_break_clock(text):
        _box2['now'] = RuntimeError('clock broken')
        return True

    out = []
    code, sends, _q, state = _main_exit_case(
        (False, None, 'boom'), _send_break_clock, stdout_out=out, clock_box=_box2,
        seed_state={'partial_failure_streak': 2, 'last_failure_alert': _old})
    assert code == 2
    assert len(sends) == 1
    assert '冷卻時間未取得（RuntimeError）' in out[0]
    assert state['last_failure_alert'] == _old
    # 第三子情境（送達後取樣非法戳）：翻轉為 0 後回 True → validator 拒絕視同 ValueError 同樣不寫冷卻、舊值保留
    _box3 = {'now': _t0}

    def _send_zero_clock(text):
        _box3['now'] = 0
        return True

    out = []
    code, sends, _q, state = _main_exit_case(
        (False, None, 'boom'), _send_zero_clock, stdout_out=out, clock_box=_box3,
        seed_state={'partial_failure_streak': 2, 'last_failure_alert': _old})
    assert code == 2
    assert len(sends) == 1
    assert '冷卻時間未取得（ValueError）' in out[0]
    assert state['last_failure_alert'] == _old


def test_main_exit_oversized_skipped_mixed_delivery_code4():
    # B2/F5：含最後一天的批次訊息超限被跳過（undelivered）而其餘批次送達 → exit 4（舊語意為 0）；
    # 已送達批次照常標記，超限日不標記。build 替身僅令「含最後日期的批次」超限，模擬單筆超限。
    start, end, dates = _cheap_range_dates(25)
    sends = []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_build = scraper.build_found_message
    real_state = scraper.STATE_FILE
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    real_rt = fake_config.RESOURCE_TYPES
    real_delay = fake_config.REQUEST_DELAY_SECONDS
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')

    def fake_build(batch, **kwargs):
        if any(f['date'] == dates[-1] for f in batch):
            return 'x' * (scraper.MAX_MESSAGE_CHARS + 1)
        return real_build(batch, **kwargs)

    scraper.build_found_message = fake_build
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.STATE_FILE = state_path
    fake_config.RESOURCE_TYPES = ['Ct', 'EzTravel']
    fake_config.REQUEST_DELAY_SECONDS = 0  # N3：本測不驗延遲值，歸零避免 25 天 × 地板 sleep
    fake_config.START_DATE, fake_config.END_DATE = start, end
    code = None
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            code = scraper.main()
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
    finally:
        scraper.build_found_message = real_build
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        fake_config.RESOURCE_TYPES = real_rt
        fake_config.REQUEST_DELAY_SECONDS = real_delay
        shutil.rmtree(tmpdir, ignore_errors=True)
    assert code == 4 == scraper.EXIT_CHEAP_UNDELIVERED
    assert len(sends) >= 1
    assert scraper.dedup_key(dates[0]) in state.get('notified', {})
    assert scraper.dedup_key(dates[-1]) not in state.get('notified', {})
    # 送達統計：chunk 依 build 實測長度分批，含末日候選超限即切出前 24 件兩批送達、末日單獨一批超限未送出
    assert '通知送達統計：已送達 24 件 / 未送達 1 件' in buf.getvalue()


def test_main_rate_limited_ok_empty_then_429_incomplete_not_success():
    # B2/F9：首源 ok 空、次源 429 → 當日 incomplete（不計成功），exit 7、無通知
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    out = []
    code, sends, queries, state = _main_exit_case(
        [(True, None, None), stop], True, stdout_out=out,
        seed_state={'partial_failure_streak': 2})
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 2 and sends == []
    assert '未完成 1 天' in out[0] and '成功 0 天' in out[0] and '部分失敗 0 天' in out[0]
    assert _coverage_tuple(out[0]) == (0, 0, 0, 1)
    # 僅 incomplete 輪為不合格輪：streak 不增不歸零（sends==[] 已於上行斷言）
    assert state.get('partial_failure_streak') == 2


def test_main_rate_limited_price_then_429_partial_notified_code7():
    # B2/F9：首源有價、次源 429 → 當日 partial，便宜票通知照常送達標記，exit 7
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    out = []
    code, sends, queries, state = _main_exit_case(
        [(True, 3999.0, None), stop], True, stdout_out=out)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 2 and len(sends) == 1 and FUTURE in sends[0]
    assert state.get('notified', {}).get(scraper.dedup_key(FUTURE)) == 3999.0
    assert '部分失敗 1 天' in out[0] and '未完成 0 天' in out[0] and '成功 0 天' in out[0]
    assert _coverage_tuple(out[0]) == (0, 1, 0, 0)


def test_main_rate_limited_day1_price_then_429_tail_incomplete():
    # Phase 1：3 日範圍、day1 首源有價 9999（高於門檻不通知）、次源 429 →
    # day1 計 partial、未走訪的 day2/day3 全計 incomplete，queries 僅 2 筆、code 7
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    _d0 = datetime.strptime(FUTURE, '%Y-%m-%d')
    _dates = [(_d0 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(3)]
    out = []
    code, sends, queries, state = _main_exit_case(
        [(True, 9999, None), stop,
         (True, None, None), (True, None, None), (True, None, None), (True, None, None)],
        True, start_date=_dates[0], end_date=_dates[2], stdout_out=out)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 2
    assert [(d.strftime('%Y-%m-%d'), rt) for d, rt in queries] == [
        (_dates[0], 'Ct'), (_dates[0], 'EzTravel')]
    assert sends == []
    _coverage = _coverage_tuple(out[0])
    assert _coverage == (0, 1, 0, 2)
    assert sum(_coverage) == 3


def test_main_rate_limited_first_query_stop_all_incomplete():
    # Phase 1：3 日範圍第一筆即 429 停止 → 全數 incomplete、全掛告警 code 2、streak 不異動
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    _d0 = datetime.strptime(FUTURE, '%Y-%m-%d')
    _dates = [(_d0 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(3)]
    out = []
    code, sends, queries, state = _main_exit_case(
        [stop, (True, None, None), (True, None, None)],
        True, start_date=_dates[0], end_date=_dates[2], stdout_out=out,
        seed_state={'partial_failure_streak': 2})
    assert code == 2 == scraper.EXIT_TOTAL_FAILURE_ALERTED
    assert len(queries) == 1
    assert len(sends) == 1 and '全部查詢失敗' in sends[0]
    assert _coverage_tuple(out[0]) == (0, 0, 0, 3)
    assert state.get('partial_failure_streak') == 2
    # 第二子情境：同序列全掛告警送出失敗 → exit 3，涵蓋仍全未完成、streak 不異動
    out = []
    code, sends, queries, state = _main_exit_case(
        [stop, (True, None, None), (True, None, None)],
        False, start_date=_dates[0], end_date=_dates[2], stdout_out=out,
        seed_state={'partial_failure_streak': 2})
    assert code == 3
    assert len(sends) == 1
    assert _coverage_tuple(out[0]) == (0, 0, 0, 3)
    assert state.get('partial_failure_streak') == 2


def test_main_rate_limited_last_day_stop_no_double_count():
    # Phase 1：末日限流停止不雙計、尾段補計為 0——
    # (a) 前兩日 ok-empty、末日 Ct ok-empty + Ez 限流 → (2,0,0,1)、code 7
    # (b) 前兩日 ok-empty、末日 Ct 有價 9999 + Ez 限流 → (2,1,0,0)、code 7
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    _d0 = datetime.strptime(FUTURE, '%Y-%m-%d')
    _dates = [(_d0 + timedelta(days=i)).strftime('%Y-%m-%d') for i in range(3)]
    out_a = []
    code, sends, queries, state = _main_exit_case(
        [(True, None, None), (True, None, None),
         (True, None, None), (True, None, None),
         (True, None, None), stop],
        True, start_date=_dates[0], end_date=_dates[2], stdout_out=out_a)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 6
    assert sends == []
    assert _coverage_tuple(out_a[0]) == (2, 0, 0, 1)
    out_b = []
    code, sends, queries, state = _main_exit_case(
        [(True, None, None), (True, None, None),
         (True, None, None), (True, None, None),
         (True, 9999, None), stop],
        True, start_date=_dates[0], end_date=_dates[2], stdout_out=out_b)
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(queries) == 6
    assert sends == []
    assert _coverage_tuple(out_b[0]) == (2, 1, 0, 0)


def test_partial_fields_merge_max_and_preserve_other_saves():
    # B2：save_state 合併：streak/last_partial 兩側取 max；只含 notified 的批次存檔不得覆蓋新欄位；
    # 明確 0 的 plain save 在 max 語意下不沖掉較大 current（主流程重置走 absolute intent，不經此路徑）
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.STATE_FILE = state_path
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2, 'last_partial_failure_alert': 1000}, f)
        scraper.save_state({'partial_failure_streak': 1, 'last_partial_failure_alert': 900})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['partial_failure_streak'] == 2
        assert merged['last_partial_failure_alert'] == 1000
        scraper.save_state({'partial_failure_streak': 5, 'last_partial_failure_alert': 2000})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['partial_failure_streak'] == 5
        assert merged['last_partial_failure_alert'] == 2000
        scraper.save_state({'version': 2, 'notified': {scraper.dedup_key(FUTURE): 3999.0}})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['partial_failure_streak'] == 5
        assert merged['last_partial_failure_alert'] == 2000
        scraper.save_state({'partial_failure_streak': 0})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['partial_failure_streak'] == 5
        # absolute intent 例外：streak 絕對歸 0（不經 max）、alert 與 current 取 max；
        # intent 鍵僅供合併時消費，狀態檔內容不得含兩 intent 鍵
        scraper.save_state({'_partial_failure_streak_absolute': 0,
                            '_partial_failure_alert_absolute': 3000})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['partial_failure_streak'] == 0
        assert merged['last_partial_failure_alert'] == 3000
        assert '_partial_failure_streak_absolute' not in merged
        assert '_partial_failure_alert_absolute' not in merged
        # 無效 absolute intent 不得刪除 current 合法 streak：回退 plain max，current=5 保留、intent 鍵不落盤
        scraper.save_state({'partial_failure_streak': 5})
        scraper.save_state({'_partial_failure_streak_absolute': '3'})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['partial_failure_streak'] == 5
        assert '_partial_failure_streak_absolute' not in merged
        # 無效 alert intent 比照 streak 回退 plain 候選：current 與 state plain 取 max（1700001000 僅回退路徑取得）、intent 鍵不落盤
        scraper.save_state({'last_partial_failure_alert': 1700000000})
        scraper.save_state({'_partial_failure_alert_absolute': 'bad',
                            'last_partial_failure_alert': 1700001000})
        with open(state_path, 'r', encoding='utf-8') as f:
            merged = json.load(f)
        assert merged['last_partial_failure_alert'] == 1700001000
        assert '_partial_failure_alert_absolute' not in merged
    finally:
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_partial_fields_merge_invalid_self_heals():
    # B2：型別無效→視同不存在/0 參與 max；streak>1_000_000 視為損壞；未來/非正時間戳視同不存在（current 側未來值被 save 側覆蓋）；
    # 兩側皆無效→鍵自癒移除（下輪讀取視同 0）
    import time as _time_mod
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.STATE_FILE = state_path
    cases = (
        # (檔內, save 參數, 期望 streak, 期望 last_partial)；None 表示鍵應不存在
        ({'partial_failure_streak': 'bogus', 'last_partial_failure_alert': 'bogus'},
         {'partial_failure_streak': 2, 'last_partial_failure_alert': 1234}, 2, 1234),
        ({'partial_failure_streak': 3, 'last_partial_failure_alert': 1500},
         {'partial_failure_streak': 'bogus', 'last_partial_failure_alert': True}, 3, 1500),
        ({'partial_failure_streak': 2_000_000,
          'last_partial_failure_alert': _time_mod.time() + 100000},
         {'partial_failure_streak': 2, 'last_partial_failure_alert': 1000}, 2, 1000),
        ({'partial_failure_streak': -1, 'last_partial_failure_alert': None},
         {'partial_failure_streak': 2, 'last_partial_failure_alert': 1000}, 2, 1000),
        ({'partial_failure_streak': 'x', 'last_partial_failure_alert': 'y'},
         {'partial_failure_streak': True, 'last_partial_failure_alert': float('inf')}, None, None),
        ({'partial_failure_streak': 3, 'last_partial_failure_alert': -10**12},
         {'partial_failure_streak': 3, 'last_partial_failure_alert': -1}, 3, None),
        ({'partial_failure_streak': 3, 'last_partial_failure_alert': 0},
         {'partial_failure_streak': 3, 'last_partial_failure_alert': 0}, 3, None),
    )
    try:
        for file_state, save_arg, exp_streak, exp_alert in cases:
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump(file_state, f)
            scraper.save_state(save_arg)
            with open(state_path, 'r', encoding='utf-8') as f:
                merged = json.load(f)
            if exp_streak is None:
                assert 'partial_failure_streak' not in merged, (file_state, save_arg)
            else:
                assert merged['partial_failure_streak'] == exp_streak, (file_state, save_arg)
            if exp_alert is None:
                assert 'last_partial_failure_alert' not in merged, (file_state, save_arg)
            else:
                assert merged['last_partial_failure_alert'] == exp_alert, (file_state, save_arg)
    finally:
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_partial_streak_invalid_seed_treated_as_zero_plus_one():
    # B2：主流程讀到無效 streak 時視同 0，partial 輪遞增為 1 並自癒落盤
    code, sends, _q, state = _main_exit_case(
        _partial_day_query, True,
        seed_state={'partial_failure_streak': 'bogus',
                    'last_partial_failure_alert': 'bogus'})
    assert code == 0 and sends == []
    assert state.get('partial_failure_streak') == 1




def test_send_notification_blocks_when_config_version_changes_before_send():
    # P2-B：config 原子替換/版本漂移（非僅權限變寬）時，發送前版本驗證必須阻斷未開始的 send。
    import importlib.util
    import sanitize_util
    tmp = tempfile.mkdtemp()
    config_path = os.path.join(tmp, 'config.py')
    config_src = """LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
LINE_USER_ID = 'U' + '0' * 32
GMAIL_USER = 'sender@gmail.com'
GMAIL_PASSWORD = 'fake_app_password_value_123456'
TO_EMAIL = 'receiver12345@example.com'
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
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib

    def _load_module():
        spec = importlib.util.spec_from_file_location('config', config_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules['config'] = mod
        sanitize_util.pin_loaded_config()
        return mod

    post_calls = []
    def fake_post(*a, **k):
        post_calls.append((a, k))
        return types.SimpleNamespace(status_code=200, text='{"ok":true}', json=lambda: {'ok': True})

    smtp_instances = []
    class FakeSMTP:
        def __init__(self, *a, **k): self.sent = 0; smtp_instances.append(self)
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, *a, **k): pass
        def login(self, *a, **k): pass
        def send_message(self, *a, **k): self.sent += 1
        def quit(self): pass
        def close(self): pass
    fake_smtplib = types.SimpleNamespace(SMTP=lambda *a, **k: FakeSMTP(*a, **k))

    try:
        _load_module()
        scraper.requests.post = fake_post
        notification_util.smtplib = fake_smtplib

        # Case 1: 原子替換 config（版本/內容變更）於發送前 -> 應阻斷、零 send
        # get_config() 會 reload 新版本（版本一致可送）；我們驗證的是：讀取憑證後、發送前檔案再漂移 => 阻斷。
        _load_module()
        real_get = scraper.get_config
        def get_then_replace():
            m = real_get()
            # simulate: creds read from this module, but file is atomically replaced before permission/send check
            tmp2 = config_path + '.new'
            with open(tmp2, 'w', encoding='utf-8') as f:
                f.write(config_src + "\n# rotated\n")
            os.chmod(tmp2, 0o600)
            os.replace(tmp2, config_path)
            return m
        post_calls.clear(); smtp_instances.clear()
        out = []
        import io, contextlib
        buf = io.StringIO()
        scraper.get_config = get_then_replace
        try:
            with contextlib.redirect_stdout(buf):
                result = scraper.send_notification_text('hello')
        finally:
            scraper.get_config = real_get
        out = buf.getvalue()
        assert result is False
        assert post_calls == []
        assert smtp_instances == []
        assert '阻斷本次通知發送' in out

        # Case 2: LINE 送達後、SMTP login 前 config 被原子替換 -> LINE 已送達不回滾，Email/Telegram 不送
        _load_module()
        post_calls.clear(); smtp_instances.clear()
        # make email login trigger replacement
        class FakeSMTPReplace(FakeSMTP):
            def login(self, *a, **k):
                tmp3 = config_path + '.new2'
                with open(tmp3, 'w', encoding='utf-8') as f:
                    f.write(config_src + "\n# rotated2\n")
                os.chmod(tmp3, 0o600)
                os.replace(tmp3, config_path)
        fake_smtplib2 = types.SimpleNamespace(SMTP=lambda *a, **k: FakeSMTPReplace(*a, **k))
        notification_util.smtplib = fake_smtplib2
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('hello')
        out = buf.getvalue()
        # LINE was sent (first channel) before replacement happened at email login
        assert any('api.line.me' in str(c[0][0]) for c in post_calls)
        # Telegram must not be sent; email send_message must not happen
        assert not any('api.telegram.org' in str(c[0][0]) for c in post_calls)
        assert all(s.sent == 0 for s in smtp_instances)
        assert result is True  # LINE already delivered
        assert '阻斷本次通知發送' in out or '版本' in out or '已變更' in out
    finally:
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib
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

def test_send_notification_pre_send_recheck_blocks_mid_call_real_config():
    # P2-1：同一次通知呼叫中 config 在 entry 後變寬時，發送前再驗證必須阻斷未開始的 send。
    # 真實 temp config.py (0600) + module __file__ origin（production-like），不靠 find_spec patch。
    import importlib.util
    import sanitize_util
    tmp = tempfile.mkdtemp()
    config_path = os.path.join(tmp, 'config.py')
    config_src = """LINE_CHANNEL_ACCESS_TOKEN = 'FAKE_LINE_TOKEN_FOR_TESTS_0123456789abcdef'
LINE_USER_ID = 'U' + '0' * 32
GMAIL_USER = 'sender@gmail.com'
GMAIL_PASSWORD = 'fake_app_password_value_123456'
TO_EMAIL = 'receiver12345@example.com'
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
    real_post = scraper.requests.post
    real_smtplib = notification_util.smtplib
    real_blocked = scraper.config_permission_blocked

    def _load_module():
        spec = importlib.util.spec_from_file_location('config', config_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        sys.modules['config'] = mod
        sanitize_util.pin_loaded_config()
        return mod

    post_calls = []
    smtp_instances = []

    class R:
        status_code = 200
        text = '{"ok": true}'
        def json(self):
            return {'ok': True}

    def fake_post(url, *a, **k):
        post_calls.append((url, k))
        return R()

    class FakeSMTP:
        def __init__(self, *a, **k):
            smtp_instances.append(self)
            self.sent = 0
            self.login_calls = 0
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return None
        def starttls(self, *a, **k):
            return None
        def login(self, *a, **k):
            self.login_calls += 1
            return None
        def send_message(self, msg, to_addrs=None, *a, **k):
            self.sent += 1
            return {}
        def quit(self): return None
        def close(self): return None

    try:
        # Case A: entry 通過(0600)，但 LINE 實際 post 前變寬 -> pre-send recheck 阻斷，零送出。
        _load_module()
        os.chmod(config_path, 0o600)
        post_calls.clear(); smtp_instances.clear()
        calls = {'n': 0}
        def wrapped_blocked_a(*a, **k):
            calls['n'] += 1
            res = real_blocked(*a, **k)
            if calls['n'] == 1:
                # entry 已通過後立刻變寬；下一次（LINE pre-send recheck）會看到 0644
                os.chmod(config_path, 0o644)
            return res
        scraper.config_permission_blocked = wrapped_blocked_a
        scraper.requests.post = fake_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.send_notification_text('測試')
        assert result is False
        assert post_calls == [], post_calls
        assert smtp_instances == [], smtp_instances
        out = buf.getvalue()
        assert '阻斷' in out and 'chmod 600' in out
        assert out.count('chmod 600') == 1, out

        # Case B: LINE 送達後、inter-channel recheck 仍 0600，但 Email login 前變寬
        # -> pre-email-login recheck 阻斷；LINE 已送達不回滾，Email/Telegram 不送。
        _load_module()
        os.chmod(config_path, 0o600)
        post_calls.clear(); smtp_instances.clear()
        calls = {'n': 0}
        def wrapped_blocked_b(*a, **k):
            calls['n'] += 1
            # call 1: entry, call 2: pre-LINE-send, call 3: inter-channel(after LINE)
            # call 4: pre-email-login recheck -> should block
            if calls['n'] == 3:
                res = real_blocked(*a, **k)
                os.chmod(config_path, 0o644)
                return res
            return real_blocked()
        scraper.config_permission_blocked = wrapped_blocked_b
        scraper.requests.post = fake_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            result2 = scraper.send_notification_text('測試')
        assert result2 is True
        assert len(post_calls) == 1 and 'api.line.me' in post_calls[0][0], post_calls
        # Email SMTP 物件可能已建立(連線在 recheck 前)，但 login/send 不得發生
        assert all(s.login_calls == 0 and s.sent == 0 for s in smtp_instances), [(s.login_calls, s.sent) for s in smtp_instances]
        # Telegram 不得送出
        assert not any('api.telegram.org' in u for u, _ in post_calls), post_calls
        out2 = buf2.getvalue()
        assert '阻斷' in out2 and out2.count('chmod 600') == 1, out2

        # Case C: LINE+Email 送達後，Telegram post 前變寬 -> pre-Telegram recheck 阻斷；
        # 已送達 LINE/Email 不回滾，回 True。
        _load_module()
        os.chmod(config_path, 0o600)
        post_calls.clear(); smtp_instances.clear()
        calls = {'n': 0}
        def wrapped_blocked_c(*a, **k):
            calls['n'] += 1
            # 1 entry,2 pre-LINE,3 inter-channel after LINE,4 pre-email-login,5 pre-email-sendmsg,6 inter-channel after email,7 pre-telegram
            if calls['n'] == 6:
                res = real_blocked(*a, **k)
                os.chmod(config_path, 0o644)
                return res
            return real_blocked()
        scraper.config_permission_blocked = wrapped_blocked_c
        scraper.requests.post = fake_post
        notification_util.smtplib = types.SimpleNamespace(SMTP=FakeSMTP)
        buf3 = io.StringIO()
        with contextlib.redirect_stdout(buf3):
            result3 = scraper.send_notification_text('測試')
        assert result3 is True
        assert len([u for u, _ in post_calls if 'api.line.me' in u]) == 1
        assert not any('api.telegram.org' in u for u, _ in post_calls), post_calls
        assert len(smtp_instances) == 1 and smtp_instances[0].login_calls == 1 and smtp_instances[0].sent == 1
        out3 = buf3.getvalue()
        assert '阻斷' in out3 and out3.count('chmod 600') == 1, out3
    finally:
        scraper.config_permission_blocked = real_blocked
        scraper.requests.post = real_post
        notification_util.smtplib = real_smtplib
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


def test_send_notification_text_systemexit_from_config_attr_does_not_propagate():
    # SystemExit from hostile config attribute access must not escape send_notification_text
    # Patch scraper-bound names (send_notification_text imports/calls these directly).
    from unittest.mock import patch, Mock
    post_calls = []
    smtp_calls = []

    class Bad:
        def __getattr__(self, name):
            raise SystemExit('boom-secret')

    def fake_post(*a, **k):
        post_calls.append((a, k))
        return types.SimpleNamespace(status_code=200, text='ok', json=lambda: {'ok': True})

    class FakeSMTP:
        def __init__(self, *a, **k):
            smtp_calls.append(('init', a, k))
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def starttls(self, *a, **k): pass
        def login(self, *a, **k): smtp_calls.append(('login',))
        def send_message(self, *a, **k): smtp_calls.append(('send',))
        def quit(self): pass
        def close(self): pass

    get_config_mock = Mock(return_value=Bad())
    with patch.object(scraper, 'get_config', get_config_mock), \
         patch.object(scraper, 'config_version', return_value=None), \
         patch.object(scraper, 'config_permission_blocked', return_value=(False, None)), \
         patch.object(scraper.requests, 'post', side_effect=fake_post), \
         patch.object(notification_util, 'smtplib', types.SimpleNamespace(SMTP=FakeSMTP)):
        result = scraper.send_notification_text('hello')  # should not raise
    assert result is False
    assert get_config_mock.called
    assert post_calls == []
    assert smtp_calls == []


def _run_scraper_tuple_case(query_result, send_result=True, seed_state=None, save_result=None,
                            start_date=None, end_date=None, state_out=None):
    """以 run_scraper 跑單一情境，回傳 (result 原值, sends, queries)。

    query_result：(ok, price, err) 常數 | callable(date, rt)（回傳值為
    Exception 實例時拋出）| list 序列（逐筆取用，耗盡後重用最後一筆；
    元素可為 tuple 或 Exception 實例）。
    seed_state 非 None 時先寫入暫存狀態檔；save_result 非 None 時 stub
    save_state 恆回該值（不落盤）；start_date／end_date 未給時用 FUTURE／FUTURE。
    state_out 為 list 時附加執行後狀態檔 dict（不存在時 {}）。
    每子案例使用全新暫存狀態檔，避免全滅告警冷卻跨子案例污染。
    """
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_save = scraper.STATE_FILE, scraper.save_state
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    if seed_state is not None:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump(seed_state, f)
    _seq = list(query_result) if isinstance(query_result, list) else None
    _last = [None]

    def fake_query(date, rt):
        queries.append((date, rt))
        if callable(query_result):
            result = query_result(date, rt)
        elif _seq is not None:
            if _seq:
                _last[0] = _seq.pop(0)
            result = _last[0]
        else:
            result = query_result
        if isinstance(result, Exception):
            raise result
        return result

    scraper.query_one_resource = fake_query
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), send_result)[1]
    scraper.STATE_FILE = state_path
    if save_result is not None:
        scraper.save_state = lambda _state: save_result
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper(start_date if start_date is not None else FUTURE,
                                         end_date if end_date is not None else FUTURE)
        if state_out is not None:
            _state_after = {}
            if os.path.exists(state_path):
                try:
                    with open(state_path, 'r', encoding='utf-8') as f:
                        _loaded = json.load(f)
                    _state_after = _loaded if isinstance(_loaded, dict) else {}
                except Exception:
                    _state_after = {}
            state_out.append(_state_after)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.save_state = real_save
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)
    return result, sends, queries


def test_run_scraper_returns_tuple_success_and_total_failure_codes():
    # N1 新契約：run_scraper 回 (found, exit_code) 元組，成功 0、全掛告警送達 2、未送出 3、便宜票未送達 4
    result, sends, queries = _run_scraper_tuple_case((True, 9999.0, None))
    assert isinstance(result, tuple), result
    found, code = result
    assert found == [] and code == 0 == scraper.EXIT_OK
    assert len(queries) == 2 and sends == []

    result, sends, _queries = _run_scraper_tuple_case((False, None, 'boom'), send_result=True)
    found, code = result
    assert found == [] and code == 2 == scraper.EXIT_TOTAL_FAILURE_ALERTED
    assert len(sends) == 1

    result, sends, _queries = _run_scraper_tuple_case((False, None, 'boom'), send_result=False)
    found, code = result
    assert found == [] and code == 3 == scraper.EXIT_TOTAL_FAILURE_UNALERTED
    assert len(sends) == 1

    # 便宜票未送達：經 run_scraper（非 main）回 ([便宜票], 4)
    result, sends, _queries = _run_scraper_tuple_case((True, 3999.0, None), send_result=False)
    found, code = result
    assert code == 4 == scraper.EXIT_CHEAP_UNDELIVERED
    assert len(found) == 1 and found[0]['date'] == FUTURE and found[0]['price'] == 3999.0
    assert len(sends) == 1


def test_run_scraper_returns_tuple_rate_limited_code_7():
    # N1 新契約：run_scraper 回元組，限流停輪（已有成功日）→ 7
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
    _seq = [(True, None, None), (True, None, None), stop]
    _last = [None]

    def fake_query(date, rt):
        queries.append((date, rt))
        if _seq:
            _last[0] = _seq.pop(0)
        result = _last[0]
        if isinstance(result, Exception):
            raise result
        return result

    scraper.query_one_resource = fake_query
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper(FUTURE, FUTURE2)
        found, code = result
        assert found == [] and code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert len(queries) == 3 and sends == []
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_lock_busy_returns_5_zero_queries():
    # N1：執行鎖被占用時第二個 run_scraper 回 ([], 5) 且零查詢、保留既有跳過訊息
    import state_util
    if state_util.fcntl is None:
        if os.environ.get('PYTEST_CURRENT_TEST'):
            import pytest
            pytest.skip('無 fcntl（不支援 flock）平台退化為無互斥，略過需真實 flock 的 busy 斷言')
        return
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    holder_fd = None
    try:
        scraper.STATE_FILE = state_path
        scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
        with open(state_path, 'wb') as f:
            f.write(b'{"partial_failure_streak": 2, "sentinel": "keep"}\n')
        with open(state_path, 'rb') as f:
            _seed_bytes = f.read()
        holder_fd = state_util.try_acquire_lock(state_path)
        assert holder_fd is not None
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper(FUTURE, FUTURE)
        assert result == ([], 5)
        assert result[1] == scraper.EXIT_SKIPPED_ALREADY_RUNNING
        assert queries == [] and sends == []
        with open(state_path, 'rb') as f:
            assert f.read() == _seed_bytes
        assert '已有另一個爬蟲執行中，跳過本次執行' in buf.getvalue()
    finally:
        if holder_fd is not None:
            try:
                os.close(holder_fd)
            except OSError:
                pass
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_without_fcntl_no_mutex_proceeds():
    # Stage4 退化契約：無 fcntl 時 try_acquire_lock 退化為無互斥（連續取鎖皆回 fd），
    # run_scraper 照常執行回 ([], 0)；此測在任何平台（含無 fcntl 平台）皆應通過。
    import state_util
    real_fcntl = state_util.fcntl
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    fd1 = fd2 = None
    try:
        state_util.fcntl = None
        scraper.STATE_FILE = state_path
        scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
        fd1 = state_util.try_acquire_lock(state_path)
        fd2 = state_util.try_acquire_lock(state_path)
        assert fd1 is not None and fd2 is not None and fd1 != fd2
        os.close(fd2)
        fd2 = None
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper(FUTURE, FUTURE)
        assert result == ([], 0) == ([], scraper.EXIT_OK)
        assert len(queries) == 2 and sends == []
    finally:
        state_util.fcntl = real_fcntl
        for fd in (fd1, fd2):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_lock_oserror_returns_6_zero_queries():
    # N1：try_acquire_lock 拋 OSError → run_scraper 回 ([], 6)、零查詢、保留既有訊息
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_lock = scraper.STATE_FILE, scraper.try_acquire_lock
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.STATE_FILE = state_path
    scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]

    def _raising_lock(_path):
        raise OSError('lock boom')

    scraper.try_acquire_lock = _raising_lock
    try:
        with open(state_path, 'wb') as f:
            f.write(b'{"partial_failure_streak": 2, "sentinel": "keep"}\n')
        with open(state_path, 'rb') as f:
            _seed_bytes = f.read()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper(FUTURE, FUTURE)
        assert result == ([], 6)
        assert result[1] == scraper.EXIT_LOCK_ERROR
        assert queries == [] and sends == []
        with open(state_path, 'rb') as f:
            assert f.read() == _seed_bytes
        assert '無法取得執行鎖' in buf.getvalue()

        # (a) stub query 拋 KeyboardInterrupt 經 run_scraper 向上拋，鎖已由 finally 釋放、可再取
        scraper.try_acquire_lock = real_lock

        def _ki_query(_date, _rt):
            raise KeyboardInterrupt

        scraper.query_one_resource = _ki_query
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(FUTURE, FUTURE)
        except KeyboardInterrupt:
            pass
        else:
            raise AssertionError('KeyboardInterrupt 應經 run_scraper 向上拋，不得被吞沒')
        lock_fd = scraper.try_acquire_lock(scraper.STATE_FILE)
        assert lock_fd is not None
        os.close(lock_fd)

        # (b) stub os.close 對 lock fd 拋 OSError → run_scraper 回傳值不受影響
        lock_fds, close_attempts = [], []

        def _capturing_lock(path):
            fd = real_lock(path)
            if fd is not None:
                lock_fds.append(fd)
            return fd

        real_close = os.close

        def _close_raising_on_lock(fd):
            if fd in lock_fds:
                close_attempts.append(fd)
                raise OSError('close boom')
            return real_close(fd)

        scraper.query_one_resource = lambda date, rt: (True, 9999.0, None)
        scraper.try_acquire_lock = _capturing_lock
        os.close = _close_raising_on_lock
        try:
            captured = io.StringIO()
            with contextlib.redirect_stdout(captured):
                result = scraper.run_scraper(FUTURE, FUTURE)
        finally:
            os.close = real_close
            scraper.try_acquire_lock = real_lock
        assert result == ([], 0) == ([], scraper.EXIT_OK)
        assert '執行鎖釋放失敗' in captured.getvalue()
        assert len(lock_fds) == 1 and close_attempts == lock_fds
        for fd in lock_fds:  # stub 未真正關閉，補關避免洩漏
            real_close(fd)
    finally:
        scraper.try_acquire_lock = real_lock
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_date_validation_returns_1_not_systemexit():
    # N1：日期/範圍驗證錯誤經 run_scraper 回 ([], 1) 非 SystemExit，保留訊息、零查詢
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    calls = []

    def bomb(*a, **k):
        calls.append((a, k))
        raise AssertionError('query 不應被呼叫')

    scraper.query_one_resource = bomb
    scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper('2026/01/01', FUTURE)
        assert result == ([], 1)
        assert result[1] == scraper.EXIT_CONFIG_ERROR
        assert '日期格式錯誤' in buf.getvalue()
        assert calls == []

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper(FUTURE2, FUTURE)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
        assert '晚於 END_DATE' in buf.getvalue()
        assert calls == []
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_date_refusal_never_touches_default_lock_path():
    # P2 確定性主驗收：包裝 scraper.try_acquire_lock 記錄 path 參數；對呼叫前
    # 記錄的 default_path 回 None 不委派真實函式，對暫存（tmp）路徑委派真實
    # 函式（tmp 鎖檔在 tmpdir 內，無副作用）。STATE_FILE 指 tmp 後呼叫壞日期
    # run_scraper，斷言回 ([], 1)、零查詢、且從未以 default_path 取鎖但有以
    # tmp state 路徑取鎖。
    real_query = scraper.query_one_resource
    real_lock = scraper.try_acquire_lock
    default_path = scraper.STATE_FILE
    real_state = default_path
    tmpdir = tempfile.mkdtemp()
    tmp_state_path = os.path.join(tmpdir, 'state.json')
    seen = []
    calls = []

    def bomb(*a, **k):
        calls.append((a, k))
        raise AssertionError('query 不應被呼叫')

    def recording_lock(path):
        seen.append(path)
        if path == default_path:
            return None
        return real_lock(path)

    try:
        scraper.try_acquire_lock = recording_lock
        scraper.query_one_resource = bomb
        scraper.STATE_FILE = tmp_state_path
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            result = scraper.run_scraper('2026/01/01', FUTURE)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
        assert '日期格式錯誤' in buf.getvalue()
        assert calls == []
        assert default_path not in seen
        assert tmp_state_path in seen
    finally:
        scraper.try_acquire_lock = real_lock
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_main_date_validation_returns_1_and_releases_lock():
    # N1 維持 main 行為：日期錯誤 main() 回 1（非 SystemExit 逸出）、訊息不變、鎖已釋放可再取
    import state_util
    real_query = scraper.query_one_resource
    real_state = scraper.STATE_FILE
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    calls = []
    scraper.query_one_resource = lambda date, rt: (calls.append((date, rt)), (True, 9999.0, None))[1]
    scraper.STATE_FILE = state_path
    fake_config.START_DATE = '2026/01/01'
    fake_config.END_DATE = FUTURE
    try:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = scraper.main()
        assert code == 1 == scraper.EXIT_CONFIG_ERROR
        assert '日期格式錯誤' in buf.getvalue()
        assert calls == []
        lock_fd = state_util.try_acquire_lock(state_path)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_core_lock_held_param_skips_reacquire_and_keeps_caller_lock():
    # N1：core(lock_held=True) 不重複取鎖（main 已持鎖路徑），且不釋放呼叫端持有的鎖
    import state_util
    if state_util.fcntl is None:
        if os.environ.get('PYTEST_CURRENT_TEST'):
            import pytest
            pytest.skip('無 fcntl（不支援 flock）平台退化為無互斥，略過需真實 flock 的 busy 斷言')
        return
    queries = []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    holder_fd = None
    try:
        scraper.STATE_FILE = state_path
        scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: True
        holder_fd = state_util.try_acquire_lock(state_path)
        assert holder_fd is not None
        with contextlib.redirect_stdout(io.StringIO()):
            found, code = scraper._run_scraper_core(FUTURE, FUTURE, lock_held=True)
        assert found == [] and code == 0 == scraper.EXIT_OK
        assert len(queries) == 2
        # 呼叫端鎖仍被持有：未持鎖標示的 run_scraper 仍回 busy 5
        queries.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            assert scraper.run_scraper(FUTURE, FUTURE) == ([], 5)
        assert queries == []
    finally:
        if holder_fd is not None:
            try:
                os.close(holder_fd)
            except OSError:
                pass
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_streak_persist_failure_returns_8():
    # Stage3-1：種入 streak=2、ok-empty 乾淨輪歸零落盤失敗（save 回 False）→ ([], 8)、無通知、streak 仍 2
    state_out = []
    result, sends, _queries = _run_scraper_tuple_case(
        (True, None, None), True, seed_state={'partial_failure_streak': 2},
        save_result=False, state_out=state_out)
    assert result == ([], 8) == ([], scraper.EXIT_STREAK_PERSIST_FAILED)
    assert sends == []
    assert len(state_out) == 1 and state_out[0].get('partial_failure_streak') == 2


def test_run_scraper_cheap_delivered_but_persist_failed_is_4():
    # Stage3-2：便宜票送達但去重落盤失敗（save 回 False）經 run_scraper → found 含該票、code 4
    result, sends, _queries = _run_scraper_tuple_case(
        (True, 3999.0, None), True, save_result=False)
    found, code = result
    assert code == 4 == scraper.EXIT_CHEAP_UNDELIVERED
    assert len(found) == 1
    assert found[0]['date'] == FUTURE and found[0]['price'] == 3999.0
    assert len(sends) == 1


def test_run_scraper_rate_limited_day2_after_cheap_code7_notified():
    # Stage3-3：day1 便宜票、day2 限流停止經 run_scraper → ([票], 7)、已通知、notified 落盤
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)
    state_out = []
    result, sends, queries = _run_scraper_tuple_case(
        [(True, 3999.0, None), (True, None, None), stop], True,
        start_date=FUTURE, end_date=FUTURE2, state_out=state_out)
    found, code = result
    assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE
    assert len(found) == 1
    assert found[0]['date'] == FUTURE and found[0]['price'] == 3999.0
    assert len(queries) == 3
    assert len(sends) == 1
    assert len(state_out) == 1
    assert state_out[0].get('notified', {}).get(scraper.dedup_key(FUTURE)) == 3999.0


def test_run_scraper_cooldown_persisted_second_round_zero_queries():
    # Stage3-4：第一輪 run 以已驗證冷卻欄位的限流停止落盤 rate_limit_until；同狀態檔
    # 第二輪 run（凍結時間）→ ([], 7)、零查詢零發送、狀態檔原文不變
    import time as _time_mod
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_time = scraper.STATE_FILE, scraper.time
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    _fixed = _time_mod.time()
    _stop = scraper._RateLimitedError(
        'HTTP 429 限流/拒絕停止（Retry-After: 120，片段: limited）', 429, '120',
        retry_after_seconds=120, retry_after_deadline=_fixed + 120,
        retry_after_issued_at=_fixed, retry_after_clamped=False)
    scraper.STATE_FILE = state_path
    scraper.time = types.SimpleNamespace(sleep=lambda s: None, time=lambda: _fixed)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]

    def _stop_query(_date, _rt):
        queries.append((_date, _rt))
        raise _stop

    scraper.query_one_resource = _stop_query
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            found1, _code1 = scraper.run_scraper(FUTURE, FUTURE)
        assert found1 == []
        assert len(queries) == 1
        with open(state_path, 'r', encoding='utf-8') as f:
            _state1 = json.load(f)
        assert 'rate_limit_until' in _state1
        assert abs(_state1['rate_limit_until'] - (_fixed + 120)) < 5
        with open(state_path, 'rb') as f:
            _raw_after_first = f.read()
        queries.clear()
        sends.clear()
        scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
        with contextlib.redirect_stdout(io.StringIO()):
            result2 = scraper.run_scraper(FUTURE, FUTURE)
        assert result2 == ([], 7) == ([], scraper.EXIT_RATE_LIMITED_INCOMPLETE)
        assert queries == [] and sends == []
        with open(state_path, 'rb') as f:
            assert f.read() == _raw_after_first
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.time = real_time
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_main_running_nested_run_scraper_returns_5():
    # Stage3-5(a)：main 執行中（query 首呼叫）重入 run_scraper → ([], 5)、inner 零額外查詢、outer code 0、鎖可重取
    import state_util
    if state_util.fcntl is None:
        if os.environ.get('PYTEST_CURRENT_TEST'):
            import pytest
            pytest.skip('無 fcntl（不支援 flock）平台退化為無互斥，略過需真實 flock 的 busy 斷言')
        return
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    inner = {}
    _attempted = [False]

    def fake_query(date, rt):
        queries.append((date, rt))
        if not _attempted[0]:
            _attempted[0] = True
            _before = len(queries)
            inner['result'] = scraper.run_scraper(FUTURE, FUTURE)
            inner['extra_queries'] = len(queries) - _before
        return (True, 9999.0, None)

    scraper.STATE_FILE = state_path
    fake_config.START_DATE = FUTURE
    fake_config.END_DATE = FUTURE
    scraper.query_one_resource = fake_query
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            code = scraper.main()
        assert code == 0 == scraper.EXIT_OK
        assert inner.get('result') == ([], 5) == ([], scraper.EXIT_SKIPPED_ALREADY_RUNNING)
        assert inner.get('extra_queries') == 0
        assert len(queries) == 2 and sends == []
        lock_fd = state_util.try_acquire_lock(state_path)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_running_nested_main_returns_5():
    # Stage3-5(b)：run_scraper 執行中（query 首呼叫）重入 main → 5、inner 零額外查詢、outer code 0、鎖可重取
    import state_util
    if state_util.fcntl is None:
        if os.environ.get('PYTEST_CURRENT_TEST'):
            import pytest
            pytest.skip('無 fcntl（不支援 flock）平台退化為無互斥，略過需真實 flock 的 busy 斷言')
        return
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    inner = {}
    _attempted = [False]

    def fake_query(date, rt):
        queries.append((date, rt))
        if not _attempted[0]:
            _attempted[0] = True
            _before = len(queries)
            inner['code'] = scraper.main()
            inner['extra_queries'] = len(queries) - _before
        return (True, 9999.0, None)

    scraper.STATE_FILE = state_path
    fake_config.START_DATE = FUTURE
    fake_config.END_DATE = FUTURE
    scraper.query_one_resource = fake_query
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper(FUTURE, FUTURE)
        assert result == ([], 0) == ([], scraper.EXIT_OK)
        assert inner.get('code') == 5 == scraper.EXIT_SKIPPED_ALREADY_RUNNING
        assert inner.get('extra_queries') == 0
        assert len(queries) == 2 and sends == []
        lock_fd = state_util.try_acquire_lock(state_path)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_query_runtime_error_releases_lock_and_keeps_state():
    # Stage3-7(a)：query 第二筆拋 RuntimeError 經 run 穿透、零發送、狀態原文不變、鎖可重取
    import state_util
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')

    def fake_query(date, rt):
        queries.append((date, rt))
        if len(queries) == 2:
            raise RuntimeError('boom2')
        return (True, 9999.0, None)

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = fake_query
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    try:
        with open(state_path, 'wb') as f:
            f.write(b'{"sentinel": "keep"}\n')
        with open(state_path, 'rb') as f:
            _seed_bytes = f.read()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(FUTURE, FUTURE)
        except RuntimeError as e:
            _exc = e
        else:
            raise AssertionError('RuntimeError 應經 run_scraper 向上拋')
        assert str(_exc) == 'boom2'
        assert sends == [] and len(queries) == 2
        with open(state_path, 'rb') as f:
            assert f.read() == _seed_bytes
        lock_fd = state_util.try_acquire_lock(state_path)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_notify_keyboard_interrupt_first_batch_persisted_releases_lock():
    # Stage3-7(b)：25 天便宜票 send=[True, KI] 經 run → KI 穿透、notified 恰第一批 20 筆、鎖可重取
    import state_util
    sends = []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    start, end, dates = _cheap_range_dates(25)

    def fake_send(text, subject=None):
        sends.append(text)
        if len(sends) == 2:
            raise KeyboardInterrupt
        return True

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.send_notification_text = fake_send
    try:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(start, end)
        except KeyboardInterrupt as e:
            _exc = e
        else:
            raise AssertionError('KeyboardInterrupt 應經 run_scraper 向上拋')
        assert isinstance(_exc, KeyboardInterrupt)
        assert len(sends) == 2
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert set(state.get('notified', {})) == {scraper.dedup_key(d) for d in dates[:20]}
        lock_fd = state_util.try_acquire_lock(state_path)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_save_keyboard_interrupt_keeps_state_releases_lock():
    # Stage3-7(c)：便宜票送達後首次 save（update_state stub）拋 KI 經 run 穿透、狀態原文不變、鎖可重取
    import state_util
    sends, save_attempts = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_update = scraper.update_state
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')

    def _ki_update(*_a, **_k):
        save_attempts.append((_a, _k))
        raise KeyboardInterrupt

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = lambda date, rt: (True, 3999.0, None)
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.update_state = _ki_update
    try:
        with open(state_path, 'wb') as f:
            f.write(b'{"sentinel": "keep"}\n')
        with open(state_path, 'rb') as f:
            _seed_bytes = f.read()
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(FUTURE, FUTURE)
        except KeyboardInterrupt as e:
            _exc = e
        else:
            raise AssertionError('KeyboardInterrupt 應經 run_scraper 向上拋')
        assert isinstance(_exc, KeyboardInterrupt)
        assert len(sends) == 1 and len(save_attempts) == 1
        with open(state_path, 'rb') as f:
            assert f.read() == _seed_bytes
        lock_fd = state_util.try_acquire_lock(state_path)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.update_state = real_update
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_partial_alert_systemexit_treated_as_unsent():
    # Stage3-8：部分失敗告警 send 拋 SystemExit(99) 經 run → 視同未送出、正常回 ([], 0)、streak 落盤 3、鎖可重取
    import state_util
    sends = []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')

    def fake_send(text, subject=None):
        sends.append(text)
        raise SystemExit(99)

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = _partial_day_query
    scraper.send_notification_text = fake_send
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2}, f)
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper(FUTURE, FUTURE)
        assert result == ([], 0) == ([], scraper.EXIT_OK)
        assert len(sends) == 1
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state.get('partial_failure_streak') == 3
        lock_fd = state_util.try_acquire_lock(state_path)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_partial_alert_keyboardinterrupt_propagates_releases_lock():
    # Stage3-8 KI 變體：部分失敗告警 send 拋 KI 不在 (Exception, SystemExit) 之列 → KI 穿透、狀態不變、鎖已釋放
    import state_util
    sends = []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')

    def fake_send(text, subject=None):
        sends.append(text)
        raise KeyboardInterrupt

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = _partial_day_query
    scraper.send_notification_text = fake_send
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'partial_failure_streak': 2}, f)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(FUTURE, FUTURE)
        except KeyboardInterrupt as e:
            _exc = e
        else:
            raise AssertionError('KeyboardInterrupt 應經 run_scraper 向上拋')
        assert isinstance(_exc, KeyboardInterrupt)
        assert len(sends) == 1
        with open(state_path, 'r', encoding='utf-8') as f:
            state = json.load(f)
        assert state.get('partial_failure_streak') == 2
        lock_fd = state_util.try_acquire_lock(state_path)
        assert lock_fd is not None
        os.close(lock_fd)
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_busy_beats_bad_date_returns_5():
    # Stage3-9：鎖占用優先於日期驗證 → ([], 5)、零查詢零發送
    import state_util
    if state_util.fcntl is None:
        if os.environ.get('PYTEST_CURRENT_TEST'):
            import pytest
            pytest.skip('無 fcntl（不支援 flock）平台退化為無互斥，略過需真實 flock 的 busy 斷言')
        return
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    holder_fd = None
    try:
        scraper.STATE_FILE = state_path
        scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
        holder_fd = state_util.try_acquire_lock(state_path)
        assert holder_fd is not None
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper('2026/01/01', FUTURE)
        assert result == ([], 5) == ([], scraper.EXIT_SKIPPED_ALREADY_RUNNING)
        assert queries == [] and sends == []
    finally:
        if holder_fd is not None:
            try:
                os.close(holder_fd)
            except OSError:
                pass
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_lock_oserror_beats_bad_date_returns_6():
    # Stage3-9：取鎖 OSError 優先於日期驗證 → ([], 6)、零查詢零發送
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_lock = scraper.STATE_FILE, scraper.try_acquire_lock
    tmpdir = tempfile.mkdtemp()
    scraper.STATE_FILE = os.path.join(tmpdir, 'state.json')
    scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]

    def _raising_lock(_path):
        raise OSError('lock boom')

    scraper.try_acquire_lock = _raising_lock
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper('2026/01/01', FUTURE)
        assert result == ([], 6) == ([], scraper.EXIT_LOCK_ERROR)
        assert queries == [] and sends == []
    finally:
        scraper.try_acquire_lock = real_lock
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_busy_beats_cooldown_returns_5():
    # Stage3-9：鎖占用優先於落盤冷卻檢查 → ([], 5)、零查詢零發送
    import state_util
    if state_util.fcntl is None:
        if os.environ.get('PYTEST_CURRENT_TEST'):
            import pytest
            pytest.skip('無 fcntl（不支援 flock）平台退化為無互斥，略過需真實 flock 的 busy 斷言')
        return
    import time as _time_mod
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    holder_fd = None
    _now = _time_mod.time()
    try:
        scraper.STATE_FILE = state_path
        scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'rate_limit_until': _now + 120, 'rate_limit_issued_at': _now}, f)
        holder_fd = state_util.try_acquire_lock(state_path)
        assert holder_fd is not None
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper(FUTURE, FUTURE)
        assert result == ([], 5) == ([], scraper.EXIT_SKIPPED_ALREADY_RUNNING)
        assert queries == [] and sends == []
    finally:
        if holder_fd is not None:
            try:
                os.close(holder_fd)
            except OSError:
                pass
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_bad_date_beats_cooldown_returns_1():
    # Stage5：日期錯誤優先於落盤冷卻 → ([], 1)、零查詢零發送、狀態檔原文不變
    import time as _time_mod
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    _now = _time_mod.time()
    scraper.STATE_FILE = state_path
    scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'rate_limit_until': _now + 120, 'rate_limit_issued_at': _now}, f)
        with open(state_path, 'rb') as f:
            _seed_bytes = f.read()
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper('2026/01/01', FUTURE)
        assert result == ([], 1) == ([], scraper.EXIT_CONFIG_ERROR)
        assert queries == [] and sends == []
        with open(state_path, 'rb') as f:
            assert f.read() == _seed_bytes
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_lock_oserror_beats_cooldown_returns_6():
    # Stage5：取鎖 OSError 優先於落盤冷卻 → ([], 6)、零查詢零發送、狀態檔原文不變
    import time as _time_mod
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_lock = scraper.STATE_FILE, scraper.try_acquire_lock
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    _now = _time_mod.time()

    def _raising_lock(_path):
        raise OSError('lock boom')

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.try_acquire_lock = _raising_lock
    try:
        with open(state_path, 'w', encoding='utf-8') as f:
            json.dump({'rate_limit_until': _now + 120, 'rate_limit_issued_at': _now}, f)
        with open(state_path, 'rb') as f:
            _seed_bytes = f.read()
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper(FUTURE, FUTURE)
        assert result == ([], 6) == ([], scraper.EXIT_LOCK_ERROR)
        assert queries == [] and sends == []
        with open(state_path, 'rb') as f:
            assert f.read() == _seed_bytes
    finally:
        scraper.try_acquire_lock = real_lock
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_acquire_keyboardinterrupt_propagates():
    # Stage5：取鎖層 stub 拋 KeyboardInterrupt → 經 run_scraper 原樣穿透（不回 rc）、零查詢
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_lock = scraper.STATE_FILE, scraper.try_acquire_lock
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')

    def _ki_lock(_path):
        raise KeyboardInterrupt

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.try_acquire_lock = _ki_lock
    try:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(FUTURE, FUTURE)
        except KeyboardInterrupt as e:
            _exc = e
        else:
            raise AssertionError('KeyboardInterrupt 應經 run_scraper 向上拋，不得被吞沒或轉成回傳碼')
        assert isinstance(_exc, KeyboardInterrupt)
        assert queries == [] and sends == []
    finally:
        scraper.try_acquire_lock = real_lock
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_run_scraper_close_oserror_does_not_mask_query_keyboardinterrupt():
    # Stage3-10：釋鎖 os.close 拋 OSError 不得遮蔽 body 的 KeyboardInterrupt（run 路徑）
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_lock = scraper.STATE_FILE, scraper.try_acquire_lock
    real_close = os.close
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    lock_fds, close_attempts = [], []

    def _capturing_lock(path):
        fd = real_lock(path)
        if fd is not None:
            lock_fds.append(fd)
        return fd

    def _close_raising_on_lock(fd):
        if fd in lock_fds:
            close_attempts.append(fd)
            raise OSError('close boom')
        return real_close(fd)

    def _ki_query(date, rt):
        queries.append((date, rt))
        raise KeyboardInterrupt

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = _ki_query
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.try_acquire_lock = _capturing_lock
    os.close = _close_raising_on_lock
    _exc = None
    try:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(FUTURE, FUTURE)
        except BaseException as e:
            _exc = e
    finally:
        os.close = real_close
        scraper.try_acquire_lock = real_lock
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        for fd in lock_fds:  # stub 未真正關閉，補關避免洩漏
            try:
                real_close(fd)
            except OSError:
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)
    assert isinstance(_exc, KeyboardInterrupt)
    assert not isinstance(_exc, OSError)
    assert len(queries) == 1 and sends == []
    assert len(lock_fds) == 1 and close_attempts == lock_fds


def test_main_close_oserror_does_not_mask_query_keyboardinterrupt():
    # Stage3-10 main 變體：釋鎖 os.close 拋 OSError 不得遮蔽 body 的 KeyboardInterrupt（main 路徑）
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_lock = scraper.STATE_FILE, scraper.try_acquire_lock
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    real_close = os.close
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    lock_fds, close_attempts = [], []

    def _capturing_lock(path):
        fd = real_lock(path)
        if fd is not None:
            lock_fds.append(fd)
        return fd

    def _close_raising_on_lock(fd):
        if fd in lock_fds:
            close_attempts.append(fd)
            raise OSError('close boom')
        return real_close(fd)

    def _ki_query(date, rt):
        queries.append((date, rt))
        raise KeyboardInterrupt

    scraper.STATE_FILE = state_path
    fake_config.START_DATE = FUTURE
    fake_config.END_DATE = FUTURE
    scraper.query_one_resource = _ki_query
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    scraper.try_acquire_lock = _capturing_lock
    os.close = _close_raising_on_lock
    _exc = None
    try:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.main()
        except BaseException as e:
            _exc = e
    finally:
        os.close = real_close
        scraper.try_acquire_lock = real_lock
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
        for fd in lock_fds:  # stub 未真正關閉，補關避免洩漏
            try:
                real_close(fd)
            except OSError:
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)
    assert isinstance(_exc, KeyboardInterrupt)
    assert not isinstance(_exc, OSError)
    assert len(queries) == 1 and sends == []
    assert len(lock_fds) == 1 and close_attempts == lock_fds


def test_release_run_lock_warning_keyboard_interrupt_propagates_when_body_succeeds():
    # P3-2：body 正常完成 + os.close 拋 OSError + 警告輸出階段「新收到」KeyboardInterrupt
    # → 新取消應穿透返回（既有 body-KI 測 :10889/:10945 是既有例外優先，情境不同）。
    queries = []
    real_query = scraper.query_one_resource
    real_state, real_lock = scraper.STATE_FILE, scraper.try_acquire_lock
    real_close = os.close
    real_print = print
    had_print = hasattr(scraper, 'print')  # 預期 False：scraper.py 無自己的 print，用 builtin
    prev_print = getattr(scraper, 'print', None)
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    lock_fds, close_attempts = [], []

    def _capturing_lock(path):
        fd = real_lock(path)
        if fd is not None:
            lock_fds.append(fd)
        return fd

    def _close_raising_on_lock(fd):
        if fd in lock_fds:
            close_attempts.append(fd)
            raise OSError('close boom')
        return real_close(fd)

    def _ok_query(date, rt):
        queries.append((date, rt))
        return (True, 9999.0, None)  # body 正常完成；9999 > TARGET_PRICE → 零通知

    def _print_ki_on_warning(text):
        # 以 marker 限定只在新警告輸出時注入 KI，避免 body 其他 print 誤觸發
        if '警告：執行鎖釋放失敗' in str(text):
            raise KeyboardInterrupt
        return real_print(text)

    scraper.STATE_FILE = state_path
    scraper.query_one_resource = _ok_query
    scraper.try_acquire_lock = _capturing_lock
    scraper.print = _print_ki_on_warning  # 遮蔽 builtin print，scraper 模組內 print 走此 stub
    os.close = _close_raising_on_lock
    _exc = None
    try:
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                scraper.run_scraper(FUTURE, FUTURE)
        except BaseException as e:
            _exc = e  # 測試自己接住 KI，不讓它傳到 run_all（run_all 只 catch Exception）
    finally:
        os.close = real_close
        if had_print:
            scraper.print = prev_print
        else:
            del scraper.print
        scraper.query_one_resource = real_query
        scraper.STATE_FILE = real_state
        scraper.try_acquire_lock = real_lock
        for fd in lock_fds:  # stub 未真正關閉，補關避免洩漏
            try:
                real_close(fd)
            except OSError:
                pass
        shutil.rmtree(tmpdir, ignore_errors=True)
    assert isinstance(_exc, KeyboardInterrupt)
    assert not isinstance(_exc, OSError)
    assert len(queries) == len(fake_config.RESOURCE_TYPES)  # 兩來源皆查完 → body 確實完成
    assert len(lock_fds) == 1 and close_attempts == lock_fds


# --- #6 滾動每日請求預算帳本整合測試（決策 D3：自然日／800 次／exit 7）---
# 優先序釘選：取鎖 5/6 > 日期錯誤 1（含單輪 62/400/800 預檢）> Retry-After
# 冷卻 7 > 每日帳本預算 7；record 在每次 query_one_resource 之前、失敗（含
# 限流那次）亦計入；record 寫入失敗 fail-closed 停輪（exit 7 語意）。

def _ledger_today_str(offset_days=0):
    return (datetime.now() + timedelta(days=offset_days)).strftime('%Y-%m-%d')


def _ledger_run_case(*, seed_ledger=None, seed_ledger_raw=None, seed_state=None,
                     query_behavior=None, rounds=1, start=None, end=None,
                     record_stub=None, use_main=False, send_result=True,
                     save_result=None, check_stub=None, policy=None):
    """跑一至多輪 run_scraper（或 main），回傳 (results, outs, sends, queries, ledger_after, ledger_path, tmpdir)。

    seed_ledger：dict 時寫入 version/date_local/used/updated_at 帳本種子；
    seed_ledger_raw：字串時原樣寫入（損壞帳本情境）。ledger_after 為執行後帳本
    dict（不存在或不可解析時 None）；ledger_path 為帳本路徑；tmpdir 為暫存目錄。
    outs 為每輪 stdout+stderr 合併文字。
    """
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_ledger = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
    real_start, real_end = fake_config.START_DATE, fake_config.END_DATE
    import request_ledger as _ledger_mod
    real_record = _ledger_mod.record_attempt
    real_check = _ledger_mod.check_planned
    real_save = scraper.save_state
    tmpdir = tempfile.mkdtemp()
    try:
        state_path = os.path.join(tmpdir, 'state.json')
        ledger_path = os.path.join(tmpdir, '.request_ledger.json')
        if seed_state is not None:
            with open(state_path, 'w', encoding='utf-8') as f:
                json.dump(seed_state, f)
        if seed_ledger_raw is not None:
            with open(ledger_path, 'w', encoding='utf-8') as f:
                f.write(seed_ledger_raw)
        elif seed_ledger is not None:
            with open(ledger_path, 'w', encoding='utf-8') as f:
                json.dump(seed_ledger, f)

        if policy is not None:
            _ledger_mod.update_policy(ledger_path, **policy)

        def fake_query(date, rt):
            queries.append((date, rt))
            if query_behavior is None:
                return (True, 9999.0, None)
            result = query_behavior(date, rt, len(queries))
            if isinstance(result, Exception):
                raise result
            return result

        scraper.query_one_resource = fake_query
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), send_result)[1]
        scraper.STATE_FILE = state_path
        scraper.REQUEST_LEDGER_FILE = ledger_path
        if record_stub is not None:
            _ledger_mod.record_attempt = record_stub
        if check_stub is not None:
            _ledger_mod.check_planned = check_stub
        if save_result is not None:
            scraper.save_state = lambda _state: save_result
        if use_main:
            fake_config.START_DATE = start or FUTURE
            fake_config.END_DATE = end or FUTURE
        results, outs = [], []
        try:
            for _ in range(rounds):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    if use_main:
                        results.append(([], scraper.main()))
                    else:
                        results.append(scraper.run_scraper(start or FUTURE, end or FUTURE))
                outs.append(buf.getvalue())
            ledger_after = None
            if os.path.exists(ledger_path):
                try:
                    with open(ledger_path, 'r', encoding='utf-8') as f:
                        ledger_after = json.load(f)
                except Exception:
                    ledger_after = None
            return results, outs, sends, queries, ledger_after, ledger_path, tmpdir
        finally:
            _ledger_mod.record_attempt = real_record
            _ledger_mod.check_planned = real_check
            scraper.save_state = real_save
            scraper.query_one_resource = real_query
            scraper.send_notification_text = real_send
            scraper.STATE_FILE = real_state
            scraper.REQUEST_LEDGER_FILE = real_ledger
            fake_config.START_DATE, fake_config.END_DATE = real_start, real_end
    except BaseException:
        shutil.rmtree(tmpdir, ignore_errors=True)
        raise


def test_cli_default_general_budget_protects_reserve():
    seed = {'version': 1, 'date_local': _ledger_today_str(), 'used': 719, 'updated_at': 1.0}
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(seed_ledger=seed)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        assert ledger == seed
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_cross_round_accumulation_two_rounds():
    # 同一 ledger 檔兩輪：每輪 1 天 × 2 來源 = 2 次，兩輪累計 used==4
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(rounds=2)
    try:
        assert results == [([], 0), ([], 0)], (results, outs)
        assert len(queries) == 4 and sends == []
        assert ledger is not None and ledger['used'] == 4
        assert ledger['date_local'] == _ledger_today_str() and ledger['version'] == 1
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_over_budget_second_round_zero_queries_rc7():
    # 種子 used=718：首輪 planned=2 恰滿 720 放行；次輪 planned=2 超限整輪拒絕 rc7、零額外查詢
    seed = {'version': 1, 'date_local': _ledger_today_str(), 'used': 718, 'updated_at': 1.0}
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(seed_ledger=seed, rounds=2)
    try:
        assert results[0] == ([], 0), outs
        assert results[1] == ([], 7) == ([], scraper.EXIT_RATE_LIMITED_INCOMPLETE), outs
        assert len(queries) == 2 and sends == []
        assert '每日請求預算' in outs[1]
        assert ledger['used'] == 720
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_cli_honors_configured_general_budget():
    seed = {'version': 1, 'date_local': _ledger_today_str(), 'used': 8, 'updated_at': 1.0}
    policy = {'version': 0, 'daily_limit': 10, 'warning_percent': 80, 'reserve_percent': 10}
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(seed_ledger=seed, policy=policy)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        assert ledger['used'] == 8
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_planned_over_from_start_zero_queries_rc7():
    seed = {'version': 1, 'date_local': _ledger_today_str(), 'used': 799, 'updated_at': 1.0}
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(seed_ledger=seed)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        assert ledger['used'] == 799  # 拒絕輪不 record、不查詢
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_yesterday_seed_resets_and_proceeds():
    # 跨日重置（整合）：昨日 used=800 不阻擋今日，今日 record 後 used==2、date==today
    seed = {'version': 1, 'date_local': _ledger_today_str(-1), 'used': 800, 'updated_at': 1.0}
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(seed_ledger=seed)
    try:
        assert results == [([], 0)], outs
        assert len(queries) == 2
        assert ledger['used'] == 2 and ledger['date_local'] == _ledger_today_str()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_future_seed_carries_and_refuses():
    # 回撥時鐘（整合）：ledger date 在明天且無 history（無可驗證用量）→ fail-closed rc7 零查詢
    seed = {'version': 1, 'date_local': _ledger_today_str(1), 'used': 800, 'updated_at': 1.0}
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(seed_ledger=seed)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        assert '回撥' in outs[0] and 'UnverifiableClockRollbackError' in outs[0]
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE}' in outs[0]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_corrupt_refuses_and_preserves_original():
    raw = 'garbage{{'
    results, outs, sends, queries, ledger, path, tmpdir = _ledger_run_case(seed_ledger_raw=raw)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_LEDGER_READ_FAILED}' in outs[0]
        assert raw not in outs[0] and ledger is None
        with open(path, 'rb') as f:
            assert f.read() == raw.encode()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_records_failed_and_rate_limited_attempts():
    # record 在查詢前：一般失敗那次與限流停止那次都計入（used==2），
    # 限流停輪且 ok==0 → 既有優先序 2/3 > 7（告警送達回 2），帳本仍完整計數。
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 無，片段: limited）', 429, None)

    def behavior(_date, _rt, n):
        return (False, None, 'boom') if n == 1 else stop

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(query_behavior=behavior)
    try:
        assert len(queries) == 2
        assert ledger is not None and ledger['used'] == 2, outs
        assert results == [([], 2)], outs  # 全掛告警送達優先於限流 7（既有優先序）
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_record_failure_first_attempt_fail_closed_rc7():
    # record 失敗 fail-closed：第一下即停輪，零查詢、零通知、rc7（不走全掛告警）
    def boom_record(*_a, **_k):
        raise OSError('ledger write boom')

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(record_stub=boom_record)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        assert 'record' in outs[0] and 'fail-closed' in outs[0]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_record_failure_mid_round_stops_rc7():
    # 首下 record+查詢成功（ok-empty），第二下 record 失敗 → 停輪不再查詢、
    # 已記帳 used==1、保留既有結果語意回 rc7，且未完成 1 天、部分失敗 0 天、streak 不變
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 2:
            raise OSError('ledger write boom')
        return _real_record(path, *a, **k)

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        seed_state={'partial_failure_streak': 2},
        query_behavior=lambda _d, _rt, _n: (True, None, None),
        record_stub=flaky_record)
    try:
        assert len(queries) == 1, outs
        assert ledger is not None and ledger['used'] == 1
        assert results == [([], 7)], outs
        assert 'record' in outs[0]
        assert '未完成 1 天' in outs[0], outs
        assert '部分失敗 0 天' in outs[0], outs
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_LEDGER_RECORD_FAILED}' in outs[0], outs
        with open(os.path.join(tmpdir, 'state.json'), 'r', encoding='utf-8') as f:
            assert json.load(f).get('partial_failure_streak') == 2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_bad_date_beats_budget_rc1():
    # 優先序：日期錯誤 rc1 優先於帳本預算 rc7（帳本已滿也不影響）
    seed = {'version': 1, 'date_local': _ledger_today_str(), 'used': 800, 'updated_at': 1.0}
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        seed_ledger=seed, start='2026/01/01')
    try:
        assert results == [([], 1)], outs
        assert '日期格式錯誤' in outs[0]
        assert queries == [] and sends == []
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_cooldown_beats_budget_rc7():
    # 優先序：Retry-After 冷卻中 rc7 優先於帳本預算 rc7（訊息為冷卻而非預算）
    import time as _time_mod
    _fixed = _time_mod.time()
    seed_state = {'rate_limit_until': _fixed + 120, 'rate_limit_issued_at': _fixed}
    seed = {'version': 1, 'date_local': _ledger_today_str(), 'used': 800, 'updated_at': 1.0}
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        seed_ledger=seed, seed_state=seed_state)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        assert '限流冷卻中' in outs[0]
        assert '每日請求預算' not in outs[0]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_single_round_over_800_and_400_beats_cooldown_and_budget_rc1():
    # 既有單輪預檢不變：>400 天（且 >800 次）rc1 優先於冷卻與帳本預算
    import time as _time_mod
    _fixed = _time_mod.time()
    seed_state = {'rate_limit_until': _fixed + 120, 'rate_limit_issued_at': _fixed}
    seed = {'version': 1, 'date_local': _ledger_today_str(), 'used': 800, 'updated_at': 1.0}
    end = (datetime.now() + timedelta(days=30 + 400)).strftime('%Y-%m-%d')
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        seed_ledger=seed, seed_state=seed_state, end=end)
    try:
        assert results == [([], 1)], outs
        assert queries == [] and sends == []
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_default_path_derived_from_state_file_dir():
    # REQUEST_LEDGER_FILE=None（生產預設）時帳本與 STATE_FILE 同目錄 .request_ledger.json
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_ledger = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.STATE_FILE = state_path
    scraper.REQUEST_LEDGER_FILE = None
    scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            result = scraper.run_scraper(FUTURE, FUTURE)
        assert result == ([], 0)
        assert len(queries) == 2
        ledger_path = os.path.join(tmpdir, '.request_ledger.json')
        assert os.path.exists(ledger_path)
        assert stat.S_IMODE(os.stat(ledger_path).st_mode) == 0o600
        with open(ledger_path, 'r', encoding='utf-8') as f:
            assert json.load(f)['used'] == 2
    finally:
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        scraper.REQUEST_LEDGER_FILE = real_ledger
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_main_shares_same_file_as_run_scraper():
    # 手動 main 與 run_scraper 共用同一 ledger：main 一輪 used==2
    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(use_main=True)
    try:
        assert results == [([], 0)], outs
        assert len(queries) == 2
        assert ledger is not None and ledger['used'] == 2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_record_failure_evil_exception_name_no_log_injection():
    # 例外類名硬化：__name__ 含換行偽造行且超長，自訂例外經 record 失敗路徑後
    # 輸出不得出現原始換行偽造行、類名片段以 100 字截斷（one_line 比照 :1008）。
    import request_ledger as _ledger_mod
    _evil_name = 'BadLedger\nFORGEDLEDGERLINE ' + 'X' * 300
    EvilLedgerError = type(_evil_name, (Exception,), {})
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 2:
            raise EvilLedgerError('boom')
        return _real_record(path, *a, **k)

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(record_stub=flaky_record)
    try:
        assert results == [([], 7)], outs
        assert len(queries) == 1
        out = outs[0]
        assert '\nFORGEDLEDGERLINE' not in out
        assert all(not _line.startswith('FORGEDLEDGERLINE') for _line in out.splitlines())
        assert 'X' * 101 not in out
        assert 'record_attempt' in out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_planned_read_failure_evil_exception_name_no_injection():
    # 預檢讀帳例外路徑同樣清洗類名（換行→空白、截斷 100），仍 rc7 零查詢。
    _evil_name = 'BadPlanned\nFORGEDPLANNEDLINE ' + 'Y' * 300
    EvilPlannedError = type(_evil_name, (Exception,), {})

    def boom_check(*_a, **_k):
        raise EvilPlannedError('boom')

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(check_stub=boom_check)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        out = outs[0]
        assert '\nFORGEDPLANNEDLINE' not in out
        assert all(not _line.startswith('FORGEDPLANNEDLINE') for _line in out.splitlines())
        assert 'Y' * 101 not in out
        assert '讀取失敗' in out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_empty_string_path_fail_closed_no_silent_fallback():
    # 路徑契約：REQUEST_LEDGER_FILE='' 不再靜默回落同目錄推導；
    # check_planned 預檢即 fail-closed rc7、零查詢、無 .lock 且狀態目錄不生推導帳本。
    sends, queries = [], []
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_ledger = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    scraper.STATE_FILE = state_path
    scraper.REQUEST_LEDGER_FILE = ''
    scraper.query_one_resource = lambda date, rt: (queries.append((date, rt)), (True, 9999.0, None))[1]
    scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
    _cwd = os.getcwd()
    try:
        os.chdir(tmpdir)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            result = scraper.run_scraper(FUTURE, FUTURE)
        out = buf.getvalue()
        assert result == ([], 7), (result, out)
        assert queries == [] and sends == []
        assert '讀取失敗' in out, out
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_LEDGER_READ_FAILED}' in out, out
        assert not os.path.exists(os.path.join(tmpdir, '.lock'))
        assert not os.path.exists(os.path.join(tmpdir, '.request_ledger.json'))
    finally:
        os.chdir(_cwd)
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        scraper.REQUEST_LEDGER_FILE = real_ledger
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_stopped_cheap_delivered_then_stop_code7_notified():
    # exit 組合 A（帳本停輪版）：同日首源便宜已送達並標記、次源 record 失敗停輪 → 7。
    # 限流 stopped 等價測已有 test_main_rate_limited_same_day_cheap_then_429_code7_notified，
    # 本測釘選 ledger_stopped 獨立旗標在便宜票尾段後的 exit 轉換。
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 2:
            raise OSError('ledger write boom')
        return _real_record(path, *a, **k)

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        query_behavior=lambda _d, _rt, n: (True, 3999.0, None) if n == 1 else (True, 9999.0, None),
        record_stub=flaky_record)
    try:
        found, code = results[0]
        assert code == 7 == scraper.EXIT_RATE_LIMITED_INCOMPLETE, outs
        assert len(found) == 1 and found[0]['price'] == 3999.0
        assert len(queries) == 1 and len(sends) == 1
        with open(os.path.join(tmpdir, 'state.json'), 'r', encoding='utf-8') as f:
            _state = json.load(f)
        assert _state.get('notified', {}).get(scraper.dedup_key(FUTURE)) == 3999.0
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_stopped_cheap_undelivered_code4_beats_7():
    # exit 組合 B（帳本停輪版）：便宜票送出失敗（未送達）→ 4 優先於帳本停輪 7。
    # 限流 stopped 等價測已有 test_main_rate_limited_stop_cheap_undelivered_code4。
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 2:
            raise OSError('ledger write boom')
        return _real_record(path, *a, **k)

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        query_behavior=lambda _d, _rt, n: (True, 3999.0, None) if n == 1 else (True, 9999.0, None),
        record_stub=flaky_record, send_result=False)
    try:
        found, code = results[0]
        assert code == 4 == scraper.EXIT_CHEAP_UNDELIVERED, outs
        assert len(found) == 1 and len(queries) == 1 and len(sends) == 1
        state_path = os.path.join(tmpdir, 'state.json')
        if os.path.exists(state_path):
            with open(state_path, 'r', encoding='utf-8') as f:
                _state = json.load(f)
        else:
            _state = {}
        assert not _state.get('notified')
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_stopped_streak_persist_failure_code7_not_8():
    # exit 組合 C（帳本停輪版）：降級輪（day1 全失敗、day2 首源 ok 後 record 失敗）
    # streak 落盤失敗 → 仍 7、不被最低優先序 8 取代。
    # 限流 stopped 等價測見 test_partial_streak_persist_failure_exit8_and_warnings
    # 子案例 (d)「rc7 抑制 8」；本測釘選 ledger_stopped 轉換先於 8 的順序。
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 4:
            raise OSError('ledger write boom')
        return _real_record(path, *a, **k)

    def behavior(_d, _rt, n):
        return (False, None, 'boom') if n <= 2 else (True, 9999.0, None)

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        query_behavior=behavior, record_stub=flaky_record,
        seed_state={'partial_failure_streak': 0}, save_result=False,
        start=FUTURE, end=FUTURE2)
    try:
        assert results == [([], 7)], outs
        assert len(queries) == 3
        assert ledger is not None and ledger['used'] == 3
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_clock_rollback_record_to_800_then_restored_rejects_rc7():
    # 整合驗證時鐘回撥三階段語意：
    # (a) 無 history 之回撥（orig_today 799 回撥至 orig_today - 1）→ fail-closed rc7、零查詢、檔不改動；
    # (b) 有 history 之回撥（orig_today 滿 800、next_day 記 1 形成 history={orig_today: 800}，
    #     回撥至 orig_today）→ rc7 + EZTRAVEL_STOP_REASON=daily_budget_exhausted、零查詢；
    # (c) 還原至 orig_today（used=799）→ planned_fits_budget(1) True、
    #     planned_fits_budget(len(RESOURCE_TYPES)) False，run_scraper rc7 + daily_budget_exhausted。
    import time as _time_mod
    import request_ledger as _ledger_mod
    assert len(fake_config.RESOURCE_TYPES) == 2
    real_localtime = _ledger_mod.time.localtime
    orig_today = _ledger_today_str(0)
    base_dt = datetime.strptime(orig_today, '%Y-%m-%d')
    prev_dt = base_dt - timedelta(days=1)
    next_dt = base_dt + timedelta(days=1)

    def _tm_for(dt):
        return _time_mod.struct_time((
            dt.year, dt.month, dt.day, 12, 0, 0, dt.weekday(), 1, -1,
        ))

    tmpdir = tempfile.mkdtemp()
    ledger_path = os.path.join(tmpdir, '.request_ledger.json')
    state_path = os.path.join(tmpdir, 'state.json')
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_ledger = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
    queries, sends = [], []
    try:
        scraper.STATE_FILE = state_path
        scraper.REQUEST_LEDGER_FILE = ledger_path
        scraper.query_one_resource = lambda d, rt: (queries.append((d, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]

        def _run_expect_rc7(expected_reason):
            stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                result = scraper.run_scraper(FUTURE, FUTURE)
            assert result == ([], 7), (result, stdout_buf.getvalue(), stderr_buf.getvalue())
            assert queries == [] and sends == []
            assert f'{scraper.STOP_REASON_PREFIX}{expected_reason}' in stderr_buf.getvalue()
            return stdout_buf.getvalue(), stderr_buf.getvalue()

        # (a) 無可驗證歷史之回撥：orig_today 有 799（無 history），時鐘回撥至 orig_today - 1
        with open(ledger_path, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'date_local': orig_today, 'used': 799, 'updated_at': 1.0}, f)
        with open(ledger_path, 'rb') as f:
            before_bytes = f.read()
        _ledger_mod.time.localtime = lambda *_a: _tm_for(prev_dt)
        out_a, err_a = _run_expect_rc7(scraper.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE)
        assert 'UnverifiableClockRollbackError' in out_a
        assert '無可驗證用量' in err_a
        with open(ledger_path, 'rb') as f:
            raw_after_a = f.read()
        assert raw_after_a == before_bytes
        data_a = json.loads(raw_after_a)
        assert data_a['date_local'] == orig_today and data_a['used'] == 799

        # (b) 可驗證歷史之回撥：orig_today 滿 800，隔日 next_day 記 1 推入 history={orig_today: 800}，
        #     再回撥至 orig_today → 依 history 判定已滿 800，拒絕並輸出 daily_budget_exhausted。
        with open(ledger_path, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'date_local': orig_today, 'used': 800, 'updated_at': 1.0}, f)
        _ledger_mod.time.localtime = lambda *_a: _tm_for(next_dt)
        assert _ledger_mod.record_attempt(ledger_path) == 1
        _ledger_mod.time.localtime = lambda *_a: _tm_for(base_dt)
        with contextlib.redirect_stderr(io.StringIO()):
            assert _ledger_mod.read_used(ledger_path) == 800
        _run_expect_rc7(scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED)
        with open(ledger_path, 'r', encoding='utf-8') as f:
            data_b = json.load(f)
        assert data_b['used'] == 1 and data_b['history'] == {orig_today: 800}

        # (c) 恢復真實時鐘 orig_today（used=799）：單次餘裕為 True、一輪 len(RESOURCE_TYPES)==2 為 False，
        #     run_scraper 拒絕並輸出 daily_budget_exhausted。
        _ledger_mod.time.localtime = real_localtime
        with open(ledger_path, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'date_local': orig_today, 'used': 799, 'updated_at': 1.0}, f)
        assert _ledger_mod.read_used(ledger_path) == 799
        assert _ledger_mod.planned_fits_budget(ledger_path, 1) is True
        assert _ledger_mod.planned_fits_budget(ledger_path, len(fake_config.RESOURCE_TYPES)) is False
        _run_expect_rc7(scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED)
        with open(ledger_path, 'r', encoding='utf-8') as f:
            assert json.load(f)['used'] == 799
    finally:
        _ledger_mod.time.localtime = real_localtime
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        scraper.REQUEST_LEDGER_FILE = real_ledger
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_real_transient_io_errors_preflight_and_mid_round_fail_closed():
    # 不 mock check_planned/record_attempt：真實注入 os.open/os.fstat 暫態
    # PermissionError / EIO（預檢與輪中各一）→ 皆 fail-closed rc7、原帳本位元組不變、
    # 並於 stderr 輸出對應 ledger_read_failed / ledger_record_failed 標記。
    import errno as _errno
    real_open = os.open
    real_fstat = os.fstat
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state = scraper.STATE_FILE
    real_ledger = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
    tmpdir = tempfile.mkdtemp()
    try:
        state_path = os.path.join(tmpdir, 'state.json')
        ledger_path = os.path.join(tmpdir, '.request_ledger.json')
        seed_bytes = json.dumps({
            'version': 1, 'date_local': _ledger_today_str(), 'used': 5, 'updated_at': 1.0,
        }).encode('utf-8')
        with open(ledger_path, 'wb') as f:
            f.write(seed_bytes)

        queries, sends = [], []
        scraper.STATE_FILE = state_path
        scraper.REQUEST_LEDGER_FILE = ledger_path
        scraper.query_one_resource = lambda d, rt: (queries.append((d, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]

        # (a) 預檢階段：os.open 針對帳本檔拋 PermissionError
        def fail_open(path, flags, *args, **kwargs):
            if os.fspath(path) == ledger_path:
                raise PermissionError(_errno.EACCES, 'perm denied', path)
            return real_open(path, flags, *args, **kwargs)

        os.open = fail_open
        try:
            stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                res_preflight = scraper.run_scraper(FUTURE, FUTURE)
        finally:
            os.open = real_open
        assert res_preflight == ([], 7)
        assert queries == [] and sends == []
        with open(ledger_path, 'rb') as f:
            assert f.read() == seed_bytes
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_LEDGER_READ_FAILED}' in stderr_buf.getvalue()

        # (b) 輪中第二下 record_attempt：os.fstat 針對第 3 次開啟的帳本 fd（預檢 1、首筆 2、次筆 3）拋 EIO
        ledger_fds = set()
        fstat_calls = [0]

        def track_open(path, flags, *args, **kwargs):
            fd = real_open(path, flags, *args, **kwargs)
            if os.fspath(path) == ledger_path:
                ledger_fds.add(fd)
            return fd

        def flaky_fstat(fd):
            if fd in ledger_fds:
                ledger_fds.discard(fd)
                fstat_calls[0] += 1
                if fstat_calls[0] == 3:
                    raise OSError(_errno.EIO, 'transient EIO')
            return real_fstat(fd)

        os.open = track_open
        os.fstat = flaky_fstat
        try:
            stdout_buf, stderr_buf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout_buf), contextlib.redirect_stderr(stderr_buf):
                res_mid = scraper.run_scraper(FUTURE, FUTURE)
        finally:
            os.open = real_open
            os.fstat = real_fstat
        assert res_mid == ([], 7)
        assert len(queries) == 1 and sends == []
        with open(ledger_path, 'r', encoding='utf-8') as f:
            mid_data = json.load(f)
        assert mid_data['used'] == 6  # 首筆記 1 次後次筆 EIO 未改寫帳本
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_LEDGER_RECORD_FAILED}' in stderr_buf.getvalue()
    finally:
        os.open = real_open
        os.fstat = real_fstat
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        scraper.REQUEST_LEDGER_FILE = real_ledger
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_all_failed_mixed_connection_and_ledger_record_attribution():
    # 全失敗混合情境 (a)：首源 ConnectionError（_CAUSE_OTHER）、次源 record_attempt 拋含密/路徑 OSError →
    # rc=2、通知含非空 失敗範例 與固定字樣「本地請求帳本寫入失敗，剩餘查詢未執行」，
    # 絕不外洩路徑/例外原文/類別名，且本地 stdout 含 日期: <date>。
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 2:
            raise OSError('secret /abs/path/boom')
        return _real_record(path, *a, **k)

    def behavior(_d, _rt, _n):
        return scraper._QueryResult(
            False, None, '請求失敗: ConnectionError: network down', {scraper._CAUSE_OTHER})

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        query_behavior=behavior, record_stub=flaky_record)
    try:
        assert results == [([], 2)], outs
        assert len(queries) == 1 and len(sends) == 1
        msg = sends[0]
        assert f'失敗範例: {FUTURE}' in msg, msg
        assert '本地請求帳本寫入失敗，剩餘查詢未執行' in msg, msg
        assert '/abs/path' not in msg and 'OSError' not in msg and 'secret' not in msg, msg
        assert f'日期: {FUTURE}' in outs[0], outs[0]
        assert scraper.STOP_REASON_PREFIX not in outs[0]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_all_failed_mixed_currency_and_ledger_record_attribution():
    # 全失敗混合情境 (b)：首源 _CAUSE_CURRENCY、次源 record_attempt 拋 OSError →
    # rc=2、不得誤報「全部資料皆因幣別不支援」，同時包含「幣別排除」「本地請求帳本寫入失敗」、
    # 本地停止原因行與非空 失敗範例。
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 2:
            raise OSError('secret /abs/path/boom')
        return _real_record(path, *a, **k)

    def behavior(_d, _rt, _n):
        return scraper._QueryResult(
            False, None, f'{scraper._CURRENCY_EXCLUDED_PREFIX}：非 TWD', {scraper._CAUSE_CURRENCY})

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        query_behavior=behavior, record_stub=flaky_record)
    try:
        assert results == [([], 2)], outs
        assert len(queries) == 1 and len(sends) == 1
        msg = sends[0]
        assert '全部資料皆因幣別不支援' not in msg, msg
        assert '幣別排除' in msg and '本地請求帳本寫入失敗' in msg, msg
        assert f'本地停止原因: 本地請求帳本寫入失敗，剩餘查詢未執行（日期: {FUTURE}）' in msg, msg
        assert f'失敗範例: {FUTURE}' in msg, msg
        assert '/abs/path' not in msg and 'OSError' not in msg and 'secret' not in msg, msg
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_rate_limit_partial_alert_marker_tracks_delivery_even_if_persistence_fails():
    from unittest.mock import patch

    now = 1_700_000_000.0
    stop = scraper._RateLimitedError(
        'HTTP 429', 429, '120', retry_after_seconds=120,
        retry_after_deadline=now + 120, retry_after_issued_at=now, retry_after_clamped=False)
    save = scraper.save_state
    for delivered, persisted in ((True, True), (False, True), (True, False)):
        def save_alert(payload):
            if not persisted and '_partial_failure_alert_absolute' in payload:
                return False
            return save(payload)

        err = io.StringIO()
        with contextlib.redirect_stderr(err), patch.object(scraper, 'save_state', save_alert):
            code, sends, queries, state = _main_exit_case(
                [(True, 9999.0, None), stop], delivered, fixed_time=now,
                seed_state={'partial_failure_streak': 2})
        assert code == scraper.EXIT_RATE_LIMITED_INCOMPLETE
        assert len(queries) == 2 and len(sends) == 1
        assert '部分查詢失敗持續' in sends[0] and 'HTTP 429' in sends[0]
        assert state['rate_limit_until'] == now + 120
        if delivered and persisted:
            assert state['last_partial_failure_alert'] == now
        else:
            assert 'last_partial_failure_alert' not in state
        expected = (scraper.STOP_REASON_PARTIAL_ALERT_DELIVERED if delivered
                    else scraper.STOP_REASON_RATE_LIMITED_STOP)
        assert err.getvalue().splitlines() == [scraper.STOP_REASON_PREFIX + expected]


def test_ledger_partial_failure_alert_attributes_ledger_only_no_path_or_exc():
    # 真實查詢失敗 + ledger record 失敗停輪（streak==2 種子）：
    # 真實失敗推進 partial streak，告警可送出；通知歸因含「本地請求帳本寫入失敗」與固定停輪句，
    # 且不外洩路徑與例外類別，stderr 輸出 ledger_record_failed。
    # （若僅有 ledger stop、無真實查詢失敗，則不應觸發健康告警——見 budget-only case。）
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 3:
            raise OSError('/secret/ledger.json')
        return _real_record(path, *a, **k)

    # 來源1: 真實查詢失敗（other_query_failure）→ real failure
    # 來源2: 成功有價
    # 來源3: ledger record 失敗 → stop（非真實查詢失敗）
    def _query(d, rt, n):
        if n == 1:
            return scraper._QueryResult(False, None, '模擬查詢失敗', {scraper._CAUSE_OTHER})
        return (True, 9999.0, None)

    with _override_settings(RESOURCE_TYPES=('A', 'B', 'C')):
        results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
            seed_state={'partial_failure_streak': 2},
            query_behavior=_query,
            record_stub=flaky_record)
    try:
        assert results == [([], 7)], outs
        assert len(queries) == 2 and len(sends) == 1  # 3rd blocked before query
        msg = sends[0]
        assert '本地請求帳本寫入失敗' in msg, msg
        assert '因本地請求帳本寫入失敗提前停止，剩餘查詢未執行' in msg, msg
        assert '其他查詢失敗' in msg, msg  # real failure also present
        assert '/secret/ledger.json' not in msg and 'OSError' not in msg, msg
        # 告警已送達：排程器應被抑制重複通知（改發 partial_failure_alert_delivered 標記）
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_PARTIAL_ALERT_DELIVERED}' in ''.join(outs), outs
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_lock_priority_5_and_6_beat_exhausted_budget():
    # 優先序：鎖占用 rc5 與取鎖 OSError rc6 皆高於已滿帳本（used=800）的 rc7，
    # 兩者皆零查詢、零通知且不輸出 STOP_REASON 標記。
    import state_util
    real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
    real_state, real_lock = scraper.STATE_FILE, scraper.try_acquire_lock
    real_ledger = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
    tmpdir = tempfile.mkdtemp()
    state_path = os.path.join(tmpdir, 'state.json')
    ledger_path = os.path.join(tmpdir, '.request_ledger.json')
    holder_fd = None
    queries, sends = [], []
    try:
        with open(ledger_path, 'w', encoding='utf-8') as f:
            json.dump({'version': 1, 'date_local': _ledger_today_str(), 'used': 800, 'updated_at': 1.0}, f)
        scraper.STATE_FILE = state_path
        scraper.REQUEST_LEDGER_FILE = ledger_path
        scraper.query_one_resource = lambda d, rt: (queries.append((d, rt)), (True, 9999.0, None))[1]
        scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]

        # (a) OSError rc6 優先於 used=800
        scraper.try_acquire_lock = lambda _p: (_ for _ in ()).throw(OSError('lock boom'))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            res6 = scraper.run_scraper(FUTURE, FUTURE)
        assert res6 == ([], 6)
        assert queries == [] and sends == []
        assert scraper.STOP_REASON_PREFIX not in buf.getvalue()

        # (b) Lock busy rc5 優先於 used=800（需平台支援 fcntl）
        scraper.try_acquire_lock = real_lock
        if state_util.fcntl is not None:
            holder_fd = state_util.try_acquire_lock(state_path)
            assert holder_fd is not None
            buf5 = io.StringIO()
            with contextlib.redirect_stdout(buf5), contextlib.redirect_stderr(buf5):
                res5 = scraper.run_scraper(FUTURE, FUTURE)
            assert res5 == ([], 5)
            assert queries == [] and sends == []
            assert scraper.STOP_REASON_PREFIX not in buf5.getvalue()
    finally:
        if holder_fd is not None:
            try:
                os.close(holder_fd)
            except OSError:
                pass
        scraper.try_acquire_lock = real_lock
        scraper.query_one_resource = real_query
        scraper.send_notification_text = real_send
        scraper.STATE_FILE = real_state
        scraper.REQUEST_LEDGER_FILE = real_ledger
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_keyboard_interrupt_propagates_from_check_and_record():
    # KeyboardInterrupt（BaseException）從 check_planned 與 record_attempt 皆須乾淨穿透，不得被吞成 rc7。
    raised_check = False
    try:
        _ledger_run_case(check_stub=lambda *_a, **_k: (_ for _ in ()).throw(KeyboardInterrupt()))
    except KeyboardInterrupt:
        raised_check = True
    assert raised_check

    raised_record = False
    try:
        _ledger_run_case(record_stub=lambda *_a, **_k: (_ for _ in ()).throw(KeyboardInterrupt()))
    except KeyboardInterrupt:
        raised_record = True
    assert raised_record


def test_ledger_stopped_cheap_delivered_dedup_save_failed_rc4_beats_7():
    # 便宜票已送達但去重 save_state 失敗（rc4）優先於後續 ledger_stopped（rc7），且不輸出 STOP_REASON。
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def flaky_record(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 2:
            raise OSError('ledger write boom')
        return _real_record(path, *a, **k)

    results, outs, sends, queries, ledger, _path, tmpdir = _ledger_run_case(
        query_behavior=lambda _d, _rt, n: (True, 3999.0, None) if n == 1 else (True, 9999.0, None),
        record_stub=flaky_record,
        send_result=True,
        save_result=False)
    try:
        found, code = results[0]
        assert code == 4 == scraper.EXIT_CHEAP_UNDELIVERED, outs
        assert len(found) == 1 and len(queries) == 1 and len(sends) == 1
        assert scraper.STOP_REASON_PREFIX not in outs[0]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_stop_reason_marker_emitted_for_all_5_rc7_reasons():
    # 驗證 5 種 rc=7 停輪原因皆向 stderr 輸出精確的 EZTRAVEL_STOP_REASON=... 標記。
    import time as _time_mod
    import request_ledger as _ledger_mod

    def _run_with_stderr(*, seed_ledger=None, seed_state=None, query_behavior=None,
                         check_stub=None, record_stub=None, closed_stdout=False):
        real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
        real_state = scraper.STATE_FILE
        real_ledger = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
        real_check = _ledger_mod.check_planned
        real_record = _ledger_mod.record_attempt
        tmpdir = tempfile.mkdtemp()
        state_path = os.path.join(tmpdir, 'state.json')
        ledger_path = os.path.join(tmpdir, '.request_ledger.json')
        try:
            if seed_state is not None:
                with open(state_path, 'w', encoding='utf-8') as f:
                    json.dump(seed_state, f)
            if seed_ledger is not None:
                with open(ledger_path, 'w', encoding='utf-8') as f:
                    json.dump(seed_ledger, f)
            scraper.STATE_FILE = state_path
            scraper.REQUEST_LEDGER_FILE = ledger_path
            calls = [0]

            def fake_q(d, rt):
                calls[0] += 1
                if query_behavior is None:
                    return (True, 9999.0, None)
                r = query_behavior(d, rt, calls[0])
                if isinstance(r, Exception):
                    raise r
                return r

            scraper.query_one_resource = fake_q
            scraper.send_notification_text = lambda text, subject=None: True
            if check_stub is not None:
                _ledger_mod.check_planned = check_stub
            if record_stub is not None:
                _ledger_mod.record_attempt = record_stub
            out_buf, err_buf = io.StringIO(), io.StringIO()
            if closed_stdout:
                out_buf.close()
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                res = scraper.run_scraper(FUTURE, FUTURE)
            return res, err_buf.getvalue()
        finally:
            _ledger_mod.check_planned = real_check
            _ledger_mod.record_attempt = real_record
            scraper.query_one_resource = real_query
            scraper.send_notification_text = real_send
            scraper.STATE_FILE = real_state
            scraper.REQUEST_LEDGER_FILE = real_ledger
            shutil.rmtree(tmpdir, ignore_errors=True)

    now = _time_mod.time()
    # 1a. rate_limit_cooldown (paired active)
    res, err = _run_with_stderr(seed_state={'rate_limit_until': now + 120, 'rate_limit_issued_at': now})
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_RATE_LIMIT_COOLDOWN}\n' in err

    # 1b. rate_limit_cooldown (paired clock rollback)
    res, err = _run_with_stderr(seed_state={'rate_limit_until': now + 2000, 'rate_limit_issued_at': now + 1000})
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_RATE_LIMIT_COOLDOWN}\n' in err

    # 1c. rate_limit_cooldown (legacy active)
    res, err = _run_with_stderr(seed_state={'rate_limit_until': now + 120})
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_RATE_LIMIT_COOLDOWN}\n' in err

    # 2. ledger_read_failed
    for closed in (False, True):
        res, err = _run_with_stderr(check_stub=lambda *_a, **_k: (_ for _ in ()).throw(OSError('read fail')),
                                    closed_stdout=closed)
        assert res == ([], 7)
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_LEDGER_READ_FAILED}\n' in err

    # 3. daily_budget_exhausted
    res, err = _run_with_stderr(
        seed_ledger={'version': 1, 'date_local': _ledger_today_str(), 'used': 800, 'updated_at': 1.0})
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED}\n' in err

    # 4a. ledger_record_failed (first attempt attempted==0)
    res, err = _run_with_stderr(record_stub=lambda *_a, **_k: (_ for _ in ()).throw(OSError('rec fail')))
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_LEDGER_RECORD_FAILED}\n' in err

    # 4b. ledger_record_failed (mid-round attempted>0)
    _rec_calls = [0]
    _orig_rec = _ledger_mod.record_attempt

    def _mid_fail_rec(p, *a, **k):
        _rec_calls[0] += 1
        if _rec_calls[0] == 2:
            raise OSError('mid rec fail')
        return _orig_rec(p, *a, **k)

    res, err = _run_with_stderr(
        query_behavior=lambda _d, _rt, _n: (True, None, None),
        record_stub=_mid_fail_rec)
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_LEDGER_RECORD_FAILED}\n' in err

    # 5. rate_limited_stop (end-of-round after ok query)
    stop = scraper._RateLimitedError('HTTP 429 限流/拒絕停止（Retry-After: 60）', 429, '60')
    res, err = _run_with_stderr(
        query_behavior=lambda _d, _rt, n: (True, None, None) if n == 1 else stop)
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_RATE_LIMITED_STOP}\n' in err

    # 3b. daily_budget_exhausted (mid-round BudgetExhausted, attempted==0 & attempted>0)
    res, err = _run_with_stderr(
        record_stub=lambda *_a, **_k: (_ for _ in ()).throw(_ledger_mod.BudgetExhausted(800, 800)))
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED}\n' in err

    _budget_calls = [0]

    def _mid_budget_rec(p, *a, **k):
        _budget_calls[0] += 1
        if _budget_calls[0] == 2:
            raise _ledger_mod.BudgetExhausted(800, 800)
        return _orig_rec(p, *a, **k)

    res, err = _run_with_stderr(
        query_behavior=lambda _d, _rt, _n: (True, None, None),
        record_stub=_mid_budget_rec)
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED}\n' in err

    # 6a. clock_rollback_unverifiable (preflight)
    res, err = _run_with_stderr(
        seed_ledger={'version': 1, 'date_local': _ledger_today_str(1), 'used': 10, 'updated_at': 1.0})
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE}\n' in err

    # 6b. clock_rollback_unverifiable (mid-round attempted==0 & attempted>0)
    res, err = _run_with_stderr(
        record_stub=lambda *_a, **_k: (_ for _ in ()).throw(
            _ledger_mod.UnverifiableClockRollbackError('2026-01-01', '2026-01-02')))
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE}\n' in err

    _rb_calls = [0]

    def _mid_rb_rec(p, *a, **k):
        _rb_calls[0] += 1
        if _rb_calls[0] == 2:
            raise _ledger_mod.UnverifiableClockRollbackError('2026-01-01', '2026-01-02')
        return _orig_rec(p, *a, **k)

    res, err = _run_with_stderr(
        query_behavior=lambda _d, _rt, _n: (True, None, None),
        record_stub=_mid_rb_rec)
    assert res == ([], 7)
    assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE}\n' in err


def test_ledger_cli_budget_exhausted_hint_parity():
    # 用量不足時應保留當日紀錄與鎖檔，不能以刪檔重置額度。
    seed = {'version': 1, 'date_local': _ledger_today_str(), 'used': 800, 'updated_at': 1.0}
    results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(seed_ledger=seed)
    try:
        assert results == [([], 7)], outs
        assert queries == [] and sends == []
        out = outs[0]
        assert '停止' in out and '保留帳本' in out and '鎖檔' in out, out
        assert '手動重置' not in out and '刪除帳本' not in out
        assert os.path.basename(ledger_path) in out, out
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def test_ledger_preflight_vs_record_date_change_gate():
    # ChatGPT P2：預檢與 record_attempt 之間若發生時鐘回撥或正常跨日，鎖內 budget 閘門仍精準把關。
    import time as _time_mod
    import request_ledger as _ledger_mod
    assert len(fake_config.RESOURCE_TYPES) == 2
    real_localtime = _ledger_mod.time.localtime
    base_dt = datetime.strptime(_ledger_today_str(0), '%Y-%m-%d')
    next_dt = base_dt + timedelta(days=1)
    d_str = base_dt.strftime('%Y-%m-%d')
    d_plus_1_str = next_dt.strftime('%Y-%m-%d')

    def _tm_for(dt):
        return _time_mod.struct_time((
            dt.year, dt.month, dt.day, 12, 0, 0, dt.weekday(), 1, -1,
        ))

    real_check = _ledger_mod.check_planned
    try:
        # (a) 預檢在 D+1 (used=0, history={D: 800}) 通過，但在第 1 次 attempt 前時鐘回撥到 D →
        #     record_attempt(budget='general') 拋 BudgetExhausted，零查詢、rc=7、daily_budget_exhausted、帳本不動。
        current_dt = [next_dt]
        _ledger_mod.time.localtime = lambda *_a: _tm_for(current_dt[0])

        def _rollback_after_check(*a, **k):
            res = real_check(*a, **k)
            current_dt[0] = base_dt
            return res

        seed_a = {'version': 1, 'date_local': d_plus_1_str, 'used': 0, 'updated_at': 1.0, 'history': {d_str: 800}}
        results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
            seed_ledger=seed_a, check_stub=_rollback_after_check)
        try:
            assert results == [([], 7)], outs
            assert queries == [] and sends == []
            assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED}' in outs[0], outs[0]
            assert ledger == seed_a
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        # (b) 預檢在 D+1 (used=0, history={D: 800}) 通過；第 1 筆取得便宜機票並通知（D+1 used=1），
        #     第 2 筆 attempt 前時鐘回撥到 D → 第 2 筆遭 BudgetExhausted 攔截（只送出 1 次查詢），
        #     已取得便宜票保留並送達（len(sends)==1）、rc=7、daily_budget_exhausted，history[D]==800 且 D+1 used==1。
        current_dt = [next_dt]
        _ledger_mod.time.localtime = lambda *_a: _tm_for(current_dt[0])

        def _cheap_then_rollback(_d, _rt, n):
            assert n == 1
            current_dt[0] = base_dt
            return (True, 3999.0, None)

        seed_b = {'version': 1, 'date_local': d_plus_1_str, 'used': 0, 'updated_at': 1.0, 'history': {d_str: 800}}
        results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
            seed_ledger=seed_b, query_behavior=_cheap_then_rollback)
        try:
            found, code = results[0]
            assert code == 7, outs
            assert len(queries) == 1 and len(sends) == 1
            assert len(found) == 1 and found[0]['price'] == 3999.0
            assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED}' in outs[0], outs[0]
            assert ledger['date_local'] == d_plus_1_str
            assert ledger['used'] == 1
            assert ledger['history'] == {d_str: 800}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        # (c) 正常跨日：預檢在 D (used=718) 通過，查詢開始時跨午夜進入 D+1 → rc=0、D+1 used=2、history[D]==718。
        current_dt = [base_dt]
        _ledger_mod.time.localtime = lambda *_a: _tm_for(current_dt[0])

        def _midnight_after_check(*a, **k):
            res = real_check(*a, **k)
            current_dt[0] = next_dt
            return res

        seed_c = {'version': 1, 'date_local': d_str, 'used': 718, 'updated_at': 1.0}
        results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
            seed_ledger=seed_c, check_stub=_midnight_after_check)
        try:
            assert results == [([], 0)], outs
            assert len(queries) == 2 and sends == []
            assert ledger['date_local'] == d_plus_1_str
            assert ledger['used'] == 2
            assert ledger['history'] == {d_str: 718}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    finally:
        _ledger_mod.time.localtime = real_localtime


def test_ledger_mid_round_budget_exhausted_priority_and_alerts():
    # ChatGPT P2 (d)(e)：輪中 BudgetExhausted 之 exit 優先序（2/3/4 > 7）與外發告警歸因／不洩漏驗證。
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt

    # (d1) 首源失敗（_CAUSE_CURRENCY），次源 BudgetExhausted → 全掛告警 rc=2 > 7，
    #      告警含「每日請求預算已達上限」，不含「本地請求帳本寫入失敗」、「其他查詢失敗」、路徑或例外類別。
    _calls = [0]

    def _budget_on_2nd(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 2:
            raise _ledger_mod.BudgetExhausted(800, 800)
        return _real_record(path, *a, **k)

    results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
        query_behavior=lambda _d, _rt, _n: scraper._QueryResult(
            False, None, f'{scraper._CURRENCY_EXCLUDED_PREFIX}：非 TWD', {scraper._CAUSE_CURRENCY}),
        record_stub=_budget_on_2nd)
    try:
        assert results == [([], 2)], outs
        assert len(queries) == 1 and len(sends) == 1
        msg = sends[0]
        assert '每日請求預算已達上限' in msg, msg
        assert '本地請求帳本寫入失敗' not in msg, msg
        assert '其他查詢失敗' not in msg, msg
        assert '全部資料皆因幣別不支援' not in msg, msg
        assert ledger_path not in msg and 'BudgetExhausted' not in msg, msg
        assert scraper.STOP_REASON_PREFIX not in outs[0]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # (d2) 首源便宜票但通知送出失敗（send_result=False），次源 BudgetExhausted → rc=4 > 7，無 STOP_REASON。
    _calls2 = [0]

    def _budget_on_2nd_cheap(path, *a, **k):
        _calls2[0] += 1
        if _calls2[0] == 2:
            raise _ledger_mod.BudgetExhausted(800, 800)
        return _real_record(path, *a, **k)

    results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
        query_behavior=lambda _d, _rt, _n: (True, 3999.0, None),
        record_stub=_budget_on_2nd_cheap,
        send_result=False)
    try:
        found, code = results[0]
        assert code == 4 == scraper.EXIT_CHEAP_UNDELIVERED, outs
        assert len(found) == 1 and len(queries) == 1 and len(sends) == 1
        assert scraper.STOP_REASON_PREFIX not in outs[0]
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

    # (e) partial_failure_streak==2、首源成功(9999.0)、次源 BudgetExhausted（無真實查詢失敗）→
    #     正常預算停止不應被計為「部分查詢失敗」健康告警；不發告警、不推進 streak（incomplete only），
    #     但仍保留已取得票價、rc=7 且 stderr 輸出 daily_budget_exhausted。
    _calls3 = [0]

    def _budget_on_2nd_partial(path, *a, **k):
        _calls3[0] += 1
        if _calls3[0] == 2:
            raise _ledger_mod.BudgetExhausted(800, 800)
        return _real_record(path, *a, **k)

    results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
        seed_state={'partial_failure_streak': 2},
        query_behavior=lambda _d, _rt, _n: (True, 9999.0, None),
        record_stub=_budget_on_2nd_partial)
    try:
        assert results == [([], 7)], outs
        assert len(queries) == 1
        assert sends == [], sends  # budget-only stop: no health-failure alert
        combined = ''.join(outs)
        assert '每日請求預算已達上限' in combined, combined
        assert '不計入失敗計數' in combined, combined
        assert '其他查詢失敗' not in combined and 'ezTravel API' not in combined, combined
        assert '本地請求帳本寫入失敗' not in combined, combined
        assert ledger_path not in combined and 'BudgetExhausted' not in combined, combined
        assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED}' in combined, combined
        # streak 不因 budget-only stop 推進/歸零（incomplete 輪）
        state_path = os.path.join(tmpdir, 'state.json')
        state = json.load(open(state_path, 'r', encoding='utf-8')) if os.path.exists(state_path) else {}
        assert state.get('partial_failure_streak') == 2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)




def test_real_failure_then_budget_stop_no_price_still_advances_streak():
    # P3: 真實查詢失敗後觸頂（當日無價、停輪）不得漏計健康故障（但仍保留 incomplete 覆蓋分類）。
    import request_ledger as _ledger_mod
    _real_record = _ledger_mod.record_attempt
    _calls = [0]

    def _budget_on_3rd(path, *a, **k):
        _calls[0] += 1
        if _calls[0] == 3:
            raise _ledger_mod.BudgetExhausted(800, 800)
        return _real_record(path, *a, **k)

    # 來源1: ok-empty（有成功查詢）; 來源2: 真實失敗（無價）; 來源3: budget stop
    def _query(d, rt, n):
        if n == 1:
            return (True, None, None)  # ok-empty
        if n == 2:
            return scraper._QueryResult(False, None, '模擬查詢失敗', {scraper._CAUSE_OTHER})
        return (True, 9999.0, None)

    with _override_settings(RESOURCE_TYPES=('A', 'B', 'C')):
        results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
            seed_state={'partial_failure_streak': 2},
            query_behavior=_query,
            record_stub=_budget_on_3rd)
    try:
        assert results == [([], 7)], outs
        assert len(queries) == 2  # 3rd blocked before query
        assert len(sends) == 1   # real failure => health alert should fire
        msg = sends[0]
        assert '其他查詢失敗' in msg, msg
        assert '每日請求預算已達上限' in msg, msg
        combined = '\n'.join(outs)
        assert '未完成 1 天' in combined, combined
        # budget-only stop reason still emitted when no delivered partial-alert? alert was delivered now
        assert (f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_PARTIAL_ALERT_DELIVERED}' in combined
                or f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_DAILY_BUDGET_EXHAUSTED}' in combined), combined
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

def test_ledger_unverifiable_clock_rollback_preflight_and_mid_round():
    # ChatGPT P2 (f)：UnverifiableClockRollbackError 於預檢與輪中（attempted==0 / >0）皆 fail-closed rc7、
    # clock_rollback_unverifiable、零未授權查詢、帳本位元組不變。
    import time as _time_mod
    import request_ledger as _ledger_mod
    real_localtime = _ledger_mod.time.localtime
    real_check = _ledger_mod.check_planned
    base_dt = datetime.strptime(_ledger_today_str(0), '%Y-%m-%d')
    prev_dt = base_dt - timedelta(days=1)
    next_dt = base_dt + timedelta(days=1)
    d_str = base_dt.strftime('%Y-%m-%d')
    d_plus_1_str = next_dt.strftime('%Y-%m-%d')

    def _tm_for(dt):
        return _time_mod.struct_time((
            dt.year, dt.month, dt.day, 12, 0, 0, dt.weekday(), 1, -1,
        ))

    try:
        # (f1) 預檢階段：帳本在 D+1（無 history），時鐘在 D → rc7、clock_rollback_unverifiable、零查詢、檔不動
        _ledger_mod.time.localtime = lambda *_a: _tm_for(base_dt)
        seed_f1 = {'version': 1, 'date_local': d_plus_1_str, 'used': 10, 'updated_at': 1.0}
        tmpdir = tempfile.mkdtemp()
        ledger_path = os.path.join(tmpdir, '.request_ledger.json')
        state_path = os.path.join(tmpdir, 'state.json')
        with open(ledger_path, 'w', encoding='utf-8') as f:
            json.dump(seed_f1, f)
        with open(ledger_path, 'rb') as f:
            before_f1 = f.read()
        real_query, real_send = scraper.query_one_resource, scraper.send_notification_text
        real_state = scraper.STATE_FILE
        real_ledger = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
        queries, sends = [], []
        try:
            scraper.STATE_FILE = state_path
            scraper.REQUEST_LEDGER_FILE = ledger_path
            scraper.query_one_resource = lambda d, rt: (queries.append((d, rt)), (True, 9999.0, None))[1]
            scraper.send_notification_text = lambda text, subject=None: (sends.append(text), True)[1]
            out_buf, err_buf = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                res = scraper.run_scraper(FUTURE, FUTURE)
            assert res == ([], 7)
            assert queries == [] and sends == []
            assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE}' in err_buf.getvalue()
            with open(ledger_path, 'rb') as f:
                assert f.read() == before_f1
        finally:
            scraper.query_one_resource = real_query
            scraper.send_notification_text = real_send
            scraper.STATE_FILE = real_state
            scraper.REQUEST_LEDGER_FILE = real_ledger
            shutil.rmtree(tmpdir, ignore_errors=True)

        # (f2) 輪中 attempted==0：預檢在 D+1（used=10，無 history），attempt #1 前時鐘回撥至 D →
        #      rc7、clock_rollback_unverifiable、零查詢、帳本位元組不動。
        current_dt = [next_dt]
        _ledger_mod.time.localtime = lambda *_a: _tm_for(current_dt[0])

        def _rb_after_check(*a, **k):
            res = real_check(*a, **k)
            current_dt[0] = base_dt
            return res

        results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
            seed_ledger=seed_f1, check_stub=_rb_after_check)
        try:
            assert results == [([], 7)], outs
            assert queries == [] and sends == []
            assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE}' in outs[0], outs[0]
            assert ledger == seed_f1
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

        # (f3) 輪中 attempted>0：帳本在 D (used=10)，預檢與第 1 筆在 D+1（推入 history={D: 10}, D+1 used=1），
        #      第 2 筆 attempt 前時鐘回撥至 D-1（不在 history）→ 第 2 筆不執行（len(queries)==1）、
        #      rc=7、clock_rollback_unverifiable、帳本保持 D+1 used=1 與 history={D: 10}。
        current_dt = [next_dt]
        _ledger_mod.time.localtime = lambda *_a: _tm_for(current_dt[0])

        def _ok_then_unverifiable_rb(_d, _rt, n):
            assert n == 1
            current_dt[0] = prev_dt
            return (True, None, None)

        seed_f3 = {'version': 1, 'date_local': d_str, 'used': 10, 'updated_at': 1.0}
        results, outs, sends, queries, ledger, ledger_path, tmpdir = _ledger_run_case(
            seed_ledger=seed_f3, query_behavior=_ok_then_unverifiable_rb)
        try:
            assert results == [([], 7)], outs
            assert len(queries) == 1 and sends == []
            assert f'{scraper.STOP_REASON_PREFIX}{scraper.STOP_REASON_CLOCK_ROLLBACK_UNVERIFIABLE}' in outs[0], outs[0]
            assert ledger['date_local'] == d_plus_1_str
            assert ledger['used'] == 1
            assert ledger['history'] == {d_str: 10}
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    finally:
        _ledger_mod.time.localtime = real_localtime



def test_state_io_failure_stops_before_query_and_preserves_state():
    import builtins
    import errno
    from unittest.mock import patch

    with tempfile.TemporaryDirectory() as directory:
        path = os.path.join(directory, 'state.json')
        original = '{"rate_limit_until": 2000000000}'
        with open(path, 'w', encoding='utf-8') as f:
            f.write(original)
        real_open = builtins.open

        def denied(file, mode='r', *args, **kwargs):
            if os.fspath(file) == path and 'r' in mode:
                raise OSError(errno.EIO, 'private detail')
            return real_open(file, mode, *args, **kwargs)

        with patch.object(scraper, 'STATE_FILE', path), patch('builtins.open', denied), \
             patch.object(scraper, 'query_one_resource', side_effect=AssertionError('unexpected query')):
            _, rc = scraper.run_scraper(FUTURE, FUTURE)
            assert rc == scraper.EXIT_RATE_LIMITED_INCOMPLETE
            assert scraper.save_state({'rate_limit_until': 1}) is False
        with open(path, encoding='utf-8') as f:
            assert f.read() == original


def test_state_reread_io_failure_preserves_failure_exit():
    import errno
    from unittest.mock import patch

    with patch.object(scraper, 'load_state', side_effect=[{}, OSError(errno.EIO, 'private')]):
        code, sends, queries, _state = _main_exit_case((False, None, 'error'), True)
    assert queries
    assert sends
    assert code == scraper.EXIT_TOTAL_FAILURE_ALERTED
    for price, expected in ((9999, 8), (123, 4)):
        stderr, saves = [], []
        with patch.object(scraper, 'load_state', side_effect=[
            {'partial_failure_streak': 2}, scraper.StateFileUnverifiableError('private')
        ]):
            code, sends, queries, _state = _main_exit_case(
                (True, price, None), True, stderr_out=stderr, save_calls_out=saves)
        assert code == expected and queries and not sends and not saves
        assert scraper.STOP_REASON_STATE_REREAD_FAILED in ''.join(stderr)
        assert 'private' not in ''.join(stderr)


def run_all():
    os.environ["EZTRAVEL_ALLOW_SHORT_DELAY"] = "1"
    tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
    failed = 0
    for t in tests:
        _post_snapshot = scraper.requests.post
        _delay_snapshot = fake_config.REQUEST_DELAY_SECONDS
        fake_config.REQUEST_DELAY_SECONDS = 0
        _state_snapshot = scraper.STATE_FILE
        _lock_snapshot = scraper.try_acquire_lock
        # 直接執行路徑等價 pytest autouse：逐測隔離帳本至新暫存目錄
        _ledger_snapshot = getattr(scraper, 'REQUEST_LEDGER_FILE', None)
        _ledger_tmpdir = tempfile.mkdtemp()
        scraper.REQUEST_LEDGER_FILE = os.path.join(_ledger_tmpdir, '.request_ledger.json')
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
            scraper.requests.post = _post_snapshot
            fake_config.REQUEST_DELAY_SECONDS = _delay_snapshot
            scraper.STATE_FILE = _state_snapshot
            scraper.try_acquire_lock = _lock_snapshot
            scraper.REQUEST_LEDGER_FILE = _ledger_snapshot
            shutil.rmtree(_ledger_tmpdir, ignore_errors=True)
    print(f'{len(tests) - failed}/{len(tests)} passed')
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    run_all()
