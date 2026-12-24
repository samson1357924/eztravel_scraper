# -*- coding: utf-8 -*-
"""settings_loader.py 階段一設定載入器的離線測試（以 pytest 執行）。

涵蓋：JSON 優先序與損壞不回退、未知／重複鍵、config.py 的 AST
字面量萃取（含跳過非字面量指派的回報）、絕不執行原檔的副作用證據、
型別檢查矩陣，以及 config.py→config.json 遷移的不覆寫、0600 與
roundtrip。檔案皆寫入 tmp_path，不依賴真實 config。
"""

import ast
import json
import math
import os
import stat
import subprocess
import sys
import warnings
from dataclasses import FrozenInstanceError, asdict
from decimal import Decimal

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import settings_loader  # noqa: E402
from settings_loader import (  # noqa: E402
    CONFIG_MAX_BYTES,
    SETTINGS_FIELDS,
    Settings,
    SettingsError,
    convert_config_py_to_json,
    extract_config_literals,
    load_settings,
)


def _write(directory, name, text):
    path = directory / name
    path.write_text(text, encoding='utf-8')
    return path


def _write_json(directory, payload):
    return _write(directory, 'config.json', json.dumps(payload))


# ---------- 載入優先序與 JSON 路徑 ----------

def test_json_takes_priority_over_py(tmp_path):
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 1111\n')
    _write_json(tmp_path, {'TARGET_PRICE': 2222})
    settings = load_settings(tmp_path)
    assert settings.source == 'json'
    assert settings.TARGET_PRICE == 2222
    assert settings.skipped_fields == ()


def test_broken_json_does_not_fall_back_to_py(tmp_path):
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 1111\n')
    secret = 'BROKEN_JSON_SECRET_SENTINEL'
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": "%s",}' % secret)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert secret not in str(excinfo.value)


def test_broken_symlink_config_json_does_not_fall_back_to_py(tmp_path):
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 1111\n')
    os.symlink(tmp_path / 'missing-target.json', tmp_path / 'config.json')
    assert (tmp_path / 'config.json').is_symlink()
    assert not (tmp_path / 'config.json').exists()
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert 'config.json' in str(excinfo.value)


def test_both_absent_raises(tmp_path):
    with pytest.raises(SettingsError):
        load_settings(tmp_path)


def test_missing_directory_raises(tmp_path):
    with pytest.raises(SettingsError):
        load_settings(tmp_path / 'no-such-dir')


def test_directory_argument_may_be_file(tmp_path):
    file_path = _write(tmp_path, 'config.py', 'TARGET_PRICE = 1\n')
    with pytest.raises(SettingsError):
        load_settings(file_path)


def test_directory_argument_accepts_str(tmp_path):
    _write_json(tmp_path, {'TARGET_PRICE': 3333})
    assert load_settings(str(tmp_path)).TARGET_PRICE == 3333


@pytest.mark.parametrize('text', ['[1, 2]', '"just-a-string"', '42', 'null'])
def test_json_root_must_be_object(tmp_path, text):
    _write(tmp_path, 'config.json', text)
    with pytest.raises(SettingsError):
        load_settings(tmp_path)


def test_json_unknown_keys_counted_not_echoed(tmp_path):
    # 未知鍵只回報件數，不列鍵名（鍵名可能為誤貼憑證，回顯即洩漏入日誌）
    _write_json(tmp_path, {'TARGET_PRICE': 4000, 'ZZZ_UNKNOWN': 1, 'AAA_UNKNOWN': 2})
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert message == 'config.json 含未知鍵（2 件）'
    assert 'AAA_UNKNOWN' not in message
    assert 'ZZZ_UNKNOWN' not in message


def test_json_unknown_key_not_echoed_count_only(tmp_path):
    bad_key = 'BAD\nKEY"X'
    _write_json(tmp_path, {'TARGET_PRICE': 4000, bad_key: 1})
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert message == 'config.json 含未知鍵（1 件）'
    assert json.dumps(bad_key) not in message
    assert bad_key not in message
    assert '\n' not in message


def test_json_duplicate_key_raises(tmp_path):
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": 1, "TARGET_PRICE": 2}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 含重複鍵'


def test_json_duplicate_key_not_echoed(tmp_path):
    bad_key = 'BAD\nKEY'
    text = '{0}: 1, {0}: 2'.format(json.dumps(bad_key))
    _write(tmp_path, 'config.json', '{' + text + '}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    message = str(excinfo.value)
    assert message == 'config.json 含重複鍵'
    assert json.dumps(bad_key) not in message
    assert bad_key not in message
    assert '\n' not in message


def test_json_deep_nesting_recursion_error_becomes_settings_error(tmp_path, monkeypatch):
    # 深巢 JSON 在舊版解析器會耗盡遞迴上限；直接模擬 RecursionError 以確定性
    # 驗證轉換契約（raise ... from None），不依賴各 Python 版本解析器深度行為
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": 1}')

    def _raise_recursion(*args, **kwargs):
        raise RecursionError('simulated deep nesting')

    monkeypatch.setattr(json, 'loads', _raise_recursion)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert excinfo.value.__cause__ is None
    assert 'simulated deep nesting' not in str(excinfo.value)


@pytest.mark.parametrize('text', [
    '{"TARGET_PRICE": NaN}',
    '{"TARGET_PRICE": Infinity}',
    '{"TARGET_PRICE": -Infinity}',
])
def test_json_nonstandard_constants_rejected(tmp_path, text):
    _write(tmp_path, 'config.json', text)
    with pytest.raises(SettingsError):
        load_settings(tmp_path)


def test_json_empty_object_applies_defaults(tmp_path):
    _write_json(tmp_path, {})
    settings = load_settings(tmp_path)
    assert settings.LINE_CHANNEL_ACCESS_TOKEN == ''
    assert settings.LINE_USER_ID == ''
    assert settings.GMAIL_USER == ''
    assert settings.GMAIL_PASSWORD == ''
    assert settings.TO_EMAIL == ''
    assert settings.TARGET_PRICE is None
    assert settings.START_DATE is None
    assert settings.END_DATE is None
    assert settings.FROM_CITY == 'SPK'
    assert settings.TO_CITY == 'TPE'
    assert settings.SCHEDULE_INTERVAL_MINUTES == 60
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')
    assert settings.REQUEST_DELAY_SECONDS == 0.7
    assert settings.TELEGRAM_BOT_TOKEN == ''
    assert settings.TELEGRAM_CHAT_ID == ''


def test_json_explicit_none_treated_as_unset(tmp_path):
    _write_json(tmp_path, {
        'TARGET_PRICE': None,
        'FROM_CITY': None,
        'TELEGRAM_BOT_TOKEN': None,
    })
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE is None
    assert settings.FROM_CITY == 'SPK'
    assert settings.TELEGRAM_BOT_TOKEN == ''


def test_settings_fields_match_template_names():
    # 直接以 AST 讀 config.py.template 實際作用中（非註解）指派欄位清單：
    # 全部作用中欄位須存在於 SETTINGS_FIELDS，且萃取結果恰好涵蓋這批欄位
    template = os.path.join(ROOT, 'config.py.template')
    with open(template, encoding='utf-8') as handle:
        tree = ast.parse(handle.read())
    active = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    active.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            active.add(node.target.id)
    assert active  # 範本必有作用中欄位（避免空集合假綠）
    assert active <= set(SETTINGS_FIELDS)
    values, skipped = extract_config_literals(template)
    assert set(values) == active
    assert skipped == ()


def test_template_as_config_py_loads(tmp_path):
    template_text = open(os.path.join(ROOT, 'config.py.template'), encoding='utf-8').read()
    _write(tmp_path, 'config.py', template_text)
    settings = load_settings(tmp_path)
    assert settings.source == 'py'
    assert settings.TARGET_PRICE == 4000
    assert settings.FROM_CITY == 'SPK'
    assert settings.START_DATE == ''
    assert settings.END_DATE == ''
    # RESOURCE_TYPES 在範本中為註解，套用載入器預設
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')


# ---------- 型別檢查 ----------

@pytest.mark.parametrize('payload,field', [
    ({'TARGET_PRICE': True}, 'TARGET_PRICE'),
    ({'TARGET_PRICE': '4000'}, 'TARGET_PRICE'),
    ({'TARGET_PRICE': [4000]}, 'TARGET_PRICE'),
    ({'LINE_USER_ID': 123}, 'LINE_USER_ID'),
    ({'START_DATE': 20261201}, 'START_DATE'),
    ({'FROM_CITY': ['SPK']}, 'FROM_CITY'),
    ({'SCHEDULE_INTERVAL_MINUTES': True}, 'SCHEDULE_INTERVAL_MINUTES'),
    ({'SCHEDULE_INTERVAL_MINUTES': '60'}, 'SCHEDULE_INTERVAL_MINUTES'),
    ({'SCHEDULE_INTERVAL_MINUTES': 60.5}, 'SCHEDULE_INTERVAL_MINUTES'),
    ({'REQUEST_DELAY_SECONDS': '0.7'}, 'REQUEST_DELAY_SECONDS'),
    ({'REQUEST_DELAY_SECONDS': False}, 'REQUEST_DELAY_SECONDS'),
    ({'RESOURCE_TYPES': 'Ct'}, 'RESOURCE_TYPES'),
    ({'RESOURCE_TYPES': [123]}, 'RESOURCE_TYPES'),
    ({'RESOURCE_TYPES': ['Ct', 1]}, 'RESOURCE_TYPES'),
    ({'TELEGRAM_CHAT_ID': 123}, 'TELEGRAM_CHAT_ID'),
])
def test_type_errors_list_field_only(tmp_path, payload, field):
    _write_json(tmp_path, payload)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert field in str(excinfo.value)


def test_nonfinite_number_rejected(tmp_path):
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": 1e400}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == (
        'TARGET_PRICE 型別錯誤：期望 有限的 int/float')


def test_numeric_variants_normalized(tmp_path):
    _write_json(tmp_path, {
        'TARGET_PRICE': 4000.5,
        'SCHEDULE_INTERVAL_MINUTES': 45.0,
        'REQUEST_DELAY_SECONDS': 0,
        'RESOURCE_TYPES': ['Ct'],
    })
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000.5
    assert settings.SCHEDULE_INTERVAL_MINUTES == 45
    assert isinstance(settings.SCHEDULE_INTERVAL_MINUTES, int)
    assert settings.REQUEST_DELAY_SECONDS == 0.0
    assert isinstance(settings.REQUEST_DELAY_SECONDS, float)
    assert settings.RESOURCE_TYPES == ('Ct',)


# ---------- config.py AST 萃取 ----------

def test_py_only_literals_loaded(tmp_path):
    _write(tmp_path, 'config.py',
           "TARGET_PRICE = 4000\nFROM_CITY = 'TYO'\nRESOURCE_TYPES = ['Ct']\n")
    settings = load_settings(tmp_path)
    assert settings.source == 'py'
    assert settings.TARGET_PRICE == 4000
    assert settings.FROM_CITY == 'TYO'
    assert settings.RESOURCE_TYPES == ('Ct',)
    assert settings.skipped_fields == ()


def test_py_annotated_assignment_loaded(tmp_path):
    _write(tmp_path, 'config.py', 'TARGET_PRICE: int = 4000\n')
    assert load_settings(tmp_path).TARGET_PRICE == 4000


def test_py_last_assignment_wins(tmp_path):
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 1111\nTARGET_PRICE = 2222\n')
    assert load_settings(tmp_path).TARGET_PRICE == 2222


def test_py_nonliteral_assignment_skipped_and_reported(tmp_path):
    _write(tmp_path, 'config.py',
           "TARGET_PRICE = 4000\nSCHEDULE_INTERVAL_MINUTES = int('30')\n")
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ('SCHEDULE_INTERVAL_MINUTES',)
    # 跳過後套用預設（60），而非執行 int('30')
    assert settings.SCHEDULE_INTERVAL_MINUTES == 60
    assert settings.TARGET_PRICE == 4000


def test_py_later_nonliteral_shadows_earlier_literal(tmp_path):
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = 4000\nTARGET_PRICE = compute_price()\n')
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE is None
    assert settings.skipped_fields == ('TARGET_PRICE',)


def test_py_later_literal_clears_skip(tmp_path):
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = compute_price()\nTARGET_PRICE = 4000\n')
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert settings.skipped_fields == ()


def test_py_top_level_code_never_executed(tmp_path):
    marker = tmp_path / 'pwned.txt'
    _write(tmp_path, 'config.py', '\n'.join([
        'import definitely_not_a_real_module_xyz_123',
        f"open({str(marker)!r}, 'w').write('x')",
        f"_side_effect = open({str(marker)!r}, 'w')",
        'TARGET_PRICE = 4000',
        '',
    ]))
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert not marker.exists()


def test_py_syntax_error_raises_without_leaking_line(tmp_path):
    secret = 'SYNTAX_SECRET_SENTINEL'
    _write(tmp_path, 'config.py', f"TARGET_PRICE = '{secret}'\n@@@\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert secret not in str(excinfo.value)


def test_extract_literals_ignores_unknown_names(tmp_path):
    path = _write(tmp_path, 'config.py',
                   'HELPER = 1\nTARGET_PRICE = 4000\nOTHER = compute()\n')
    values, skipped = extract_config_literals(path)
    assert values == {'TARGET_PRICE': 4000}
    assert skipped == ()


def test_extract_literals_tuple_unpack_marked_skipped(tmp_path):
    path = _write(tmp_path, 'config.py',
                   "TARGET_PRICE, FROM_CITY = 4000, 'SPK'\n")
    values, skipped = extract_config_literals(path)
    assert values == {}
    assert set(skipped) == {'TARGET_PRICE', 'FROM_CITY'}


def test_extract_literals_missing_file_raises(tmp_path):
    with pytest.raises(SettingsError):
        extract_config_literals(tmp_path / 'config.py')


# ---------- Settings 物件本身 ----------

def test_settings_rejects_bad_source_and_skipped():
    with pytest.raises(SettingsError):
        Settings(source='yaml')
    with pytest.raises(SettingsError):
        Settings(source='py', skipped_fields=('NOPE',))


def test_settings_skipped_fields_deduplicated_preserving_order():
    settings = Settings(source='py', skipped_fields=(
        'TARGET_PRICE', 'TARGET_PRICE', 'FROM_CITY', 'TARGET_PRICE'))
    assert settings.skipped_fields == ('TARGET_PRICE', 'FROM_CITY')


def test_settings_json_source_forces_skipped_fields_empty():
    settings = Settings(source='json', skipped_fields=('TARGET_PRICE', 'TARGET_PRICE'))
    assert settings.skipped_fields == ()


def test_settings_repr_hides_secret_fields():
    """repr/str 不得洩漏秘密欄位值（逐欄位 sentinel）。

    註明：``dataclasses.asdict`` 為顯式回傳值，仍會含欄位值屬正常語意，
    本次修正僅限 repr 面（``field(..., repr=False)``），不改 asdict 行為；
    故本測試同時斷言 asdict 仍含值以標示此邊界。
    """
    secret_fields = (
        'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER',
        'GMAIL_PASSWORD', 'TO_EMAIL', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
    )
    sentinels = {name: f'SENTINEL_{name}_DO_NOT_LEAK' for name in secret_fields}
    settings = Settings(source='json', **sentinels)
    for name, sentinel in sentinels.items():
        assert getattr(settings, name) == sentinel
        assert sentinel not in repr(settings)
        assert sentinel not in str(settings)
    # 邊界註明：asdict 顯式取值仍含秘密值（正常回傳值，非 repr 洩漏）
    assert asdict(settings)['GMAIL_PASSWORD'] == sentinels['GMAIL_PASSWORD']


def test_settings_direct_construction_type_checked():
    with pytest.raises(SettingsError):
        Settings(source='py', TARGET_PRICE='4000')


def test_settings_is_frozen(tmp_path):
    _write_json(tmp_path, {})
    settings = load_settings(tmp_path)
    with pytest.raises(FrozenInstanceError):
        settings.TARGET_PRICE = 9999  # type: ignore[misc]


# ---------- convert_config_py_to_json ----------

def test_convert_writes_sorted_json_0600_and_only_present_fields(tmp_path):
    src = _write(tmp_path, 'config.py',
                 "TELEGRAM_CHAT_ID = '12345'\n"
                 'TARGET_PRICE = 4000\n'
                 "RESOURCE_TYPES = ['Ct', 'EzTravel']\n")
    dst = tmp_path / 'config.json'
    result = convert_config_py_to_json(src, dst)
    assert result == dst
    if sys.platform != 'win32':
        assert stat.S_IMODE(os.stat(dst).st_mode) == 0o600
    text = dst.read_text(encoding='utf-8')
    payload = json.loads(text)
    assert payload == {
        'RESOURCE_TYPES': ['Ct', 'EzTravel'],
        'TARGET_PRICE': 4000,
        'TELEGRAM_CHAT_ID': '12345',
    }
    assert list(payload) == sorted(payload)


def test_convert_roundtrip_through_load_settings(tmp_path):
    src = _write(tmp_path, 'config.py',
                 "LINE_CHANNEL_ACCESS_TOKEN = 'tokén-ü'\n"
                 'TARGET_PRICE = 4000\n'
                 'REQUEST_DELAY_SECONDS = 1\n')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    settings = load_settings(tmp_path)
    assert settings.source == 'json'
    assert settings.LINE_CHANNEL_ACCESS_TOKEN == 'tokén-ü'
    assert settings.TARGET_PRICE == 4000
    assert settings.REQUEST_DELAY_SECONDS == 1.0
    assert settings.FROM_CITY == 'SPK'


def test_convert_refuses_to_overwrite_without_force(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = _write(tmp_path, 'config.json', '{"TARGET_PRICE": 9999}\n')
    before = dst.read_text(encoding='utf-8')
    with pytest.raises(SettingsError):
        convert_config_py_to_json(src, dst)
    assert dst.read_text(encoding='utf-8') == before


def test_convert_force_overwrites_and_keeps_0600(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = _write(tmp_path, 'config.json', '{"TARGET_PRICE": 9999}\n')
    os.chmod(dst, 0o644)
    convert_config_py_to_json(src, dst, force=True)
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}
    if sys.platform != 'win32':
        assert stat.S_IMODE(os.stat(dst).st_mode) == 0o600


def test_convert_rejects_nonliteral_known_field_and_writes_nothing(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'TARGET_PRICE = 4000\nSCHEDULE_INTERVAL_MINUTES = int("30")\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'SCHEDULE_INTERVAL_MINUTES' in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


def test_convert_does_not_execute_source(tmp_path):
    marker = tmp_path / 'pwned.txt'
    src = _write(tmp_path, 'config.py', '\n'.join([
        f"open({str(marker)!r}, 'w').write('x')",
        'TARGET_PRICE = 4000',
        '',
    ]))
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    assert not marker.exists()
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


def test_convert_type_error_writes_nothing(tmp_path):
    src = _write(tmp_path, 'config.py', "TARGET_PRICE = '4000'\n")
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()


def test_convert_missing_source_raises(tmp_path):
    with pytest.raises(SettingsError):
        convert_config_py_to_json(tmp_path / 'config.py', tmp_path / 'config.json')


def test_convert_same_source_and_target_raises(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    with pytest.raises(SettingsError):
        convert_config_py_to_json(src, src, force=True)
    assert src.read_text(encoding='utf-8') == 'TARGET_PRICE = 4000\n'


def test_convert_missing_parent_dir_raises(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    with pytest.raises(SettingsError):
        convert_config_py_to_json(src, tmp_path / 'no-dir' / 'config.json')


@pytest.mark.skipif(
    sys.platform == 'win32'
    or (hasattr(os, 'geteuid') and os.geteuid() == 0),
    reason='non-root POSIX only (root/win32 can still read mode 000)')
def test_convert_readonly_parent_dir_raises_settings_error(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    readonly_dir = tmp_path / 'ro'
    readonly_dir.mkdir()
    dst = readonly_dir / 'config.json'
    os.chmod(readonly_dir, 0o500)
    try:
        with pytest.raises(SettingsError) as excinfo:
            convert_config_py_to_json(src, dst)
    finally:
        os.chmod(readonly_dir, 0o700)
    message = str(excinfo.value)
    assert str(tmp_path) not in message
    assert str(dst) not in message
    assert excinfo.value.__cause__ is None
    assert not dst.exists()


def test_convert_long_destination_name_succeeds(tmp_path):
    # 目標檔名接近 NAME_MAX：暫存檔前綴須為短固定字串，否則 mkstemp 超限
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = tmp_path / ('x' * 245 + '.json')
    assert len(dst.name) == 250
    result = convert_config_py_to_json(src, dst)
    assert result == dst
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


def test_convert_rejects_if_only_assignment(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'if True:\n    TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()
    # match 與其他 compound 區塊同等掃描：case 體內指派、模式捕獲綁定
    # （MatchAs／MatchStar／MatchMapping.rest）為已知欄位名時皆阻擋；
    # subject／guard 中的 walrus 同樣收集
    match_blocked_sources = [
        # case 體內一般指派
        "_kind = 'x'\n"
        'match _kind:\n'
        "    case 'x':\n"
        '        TARGET_PRICE = 4000\n',
        # MatchAs 捕獲綁定（bare capture pattern）
        "_kind = 'x'\n"
        'match _kind:\n'
        '    case TARGET_PRICE:\n'
        '        pass\n',
        # MatchAs 嵌套捕獲（mapping 值模式綁定）
        "_data = {'price': 4000}\n"
        'match _data:\n'
        "    case {'price': TARGET_PRICE}:\n"
        '        pass\n',
        # MatchStar 綁定
        "_items = [1, 2]\n"
        'match _items:\n'
        '    case [_, *TARGET_PRICE]:\n'
        '        pass\n',
        # MatchMapping rest 綁定
        "_data = {'price': 4000}\n"
        'match _data:\n'
        '    case {**TARGET_PRICE}:\n'
        '        pass\n',
        # subject 中的 walrus
        "_kind = 'x'\n"
        'match (TARGET_PRICE := _kind):\n'
        '    case _:\n'
        '        pass\n',
        # guard 中的 walrus
        "_kind = 'x'\n"
        'match _kind:\n'
        '    case _ if (TARGET_PRICE := 9999):\n'
        '        pass\n',
    ]
    for index, text in enumerate(match_blocked_sources):
        case_dir = tmp_path / f'match-blocked-{index}'
        case_dir.mkdir()
        src = _write(case_dir, 'config.py', text)
        dst = case_dir / 'config.json'
        with pytest.raises(SettingsError) as excinfo:
            convert_config_py_to_json(src, dst)
        assert 'TARGET_PRICE' in str(excinfo.value), text
        assert not dst.exists(), text


def test_convert_rejects_del_assignment(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'TARGET_PRICE = 4000\ndel TARGET_PRICE\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()


def test_convert_rejects_walrus_assignment(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'if (TARGET_PRICE := 4000):\n    pass\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()
    # 作用域求值邊界：函式／類別／lambda 本體不下探，但 decorator、參數
    # defaults／kw_defaults、類別 bases／keywords 在模組作用域求值，
    # 其中的 walrus 已知欄位指派須阻擋（值與頂層字面量不同以突顯靜默遺失）
    scoped_walrus_sources = [
        # def 預設參數 walrus
        'TARGET_PRICE = 4000\n'
        'def _helper(_value=(TARGET_PRICE := 9999)):\n'
        '    pass\n',
        # async def 僅關鍵字預設參數 walrus
        'TARGET_PRICE = 4000\n'
        'async def _helper(*, _value=(TARGET_PRICE := 9999)):\n'
        '    pass\n',
        # lambda 預設參數 walrus
        'TARGET_PRICE = 4000\n'
        '_fn = lambda _value=(TARGET_PRICE := 9999): _value\n',
        # decorator 呼叫中的 walrus（函式）
        'TARGET_PRICE = 4000\n'
        '@_marker((TARGET_PRICE := 9999))\n'
        'def _helper():\n'
        '    pass\n',
        # decorator 呼叫中的 walrus（類別）
        'TARGET_PRICE = 4000\n'
        '@_marker((TARGET_PRICE := 9999))\n'
        'class _Holder:\n'
        '    pass\n',
        # class 基底 walrus
        'TARGET_PRICE = 4000\n'
        'class _Holder((TARGET_PRICE := object)):\n'
        '    pass\n',
        # class keyword（metaclass）walrus
        'TARGET_PRICE = 4000\n'
        'class _Holder(metaclass=(TARGET_PRICE := type)):\n'
        '    pass\n',
    ]
    for index, text in enumerate(scoped_walrus_sources):
        case_dir = tmp_path / f'scoped-walrus-{index}'
        case_dir.mkdir()
        src = _write(case_dir, 'config.py', text)
        dst = case_dir / 'config.json'
        with pytest.raises(SettingsError) as excinfo:
            convert_config_py_to_json(src, dst)
        assert 'TARGET_PRICE' in str(excinfo.value), text
        assert not dst.exists(), text


def test_convert_rejects_assignment_inside_try(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'try:\n    TARGET_PRICE = 4000\nexcept Exception:\n    pass\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()


def test_convert_ignores_function_and_class_scope_same_name(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'def _helper():\n'
                 '    TARGET_PRICE = 9999\n'
                 '    return TARGET_PRICE\n'
                 '\n'
                 'async def _ahelper():\n'
                 '    TARGET_PRICE = 7777\n'
                 '    return TARGET_PRICE\n'
                 '\n'
                 'def _with_local_match(_kind):\n'
                 '    match _kind:\n'
                 '        case TARGET_PRICE:\n'
                 '            return TARGET_PRICE\n'
                 '    return 0\n'
                 '\n'
                 '_local_fn = lambda: (TARGET_PRICE := 5555)\n'
                 '\n'
                 'class _Holder:\n'
                 '    TARGET_PRICE = 8888\n'
                 '    _local = (TARGET_PRICE := 8888)\n'
                 '\n'
                 'TARGET_PRICE = 4000\n'
                 '\n'
                 # match 僅讀取已知欄位（subject 比較／值模式／屬性值模式）
                 # 與未知捕獲綁定，不構成模組層指派，仍允許遷移
                 'match TARGET_PRICE:\n'
                 '    case 4000:\n'
                 '        _seen = 1\n'
                 '\n'
                 'match _holder:\n'
                 '    case _holder.TARGET_PRICE:\n'
                 '        _seen = 2\n'
                 '    case _other:\n'
                 '        _seen = 3\n')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


# ---------- A: scanner/load 擴充（ExceptHandler／alias／Subscript／不透明呼叫） ----------

def test_load_blocked_except_handler_merged_into_skipped(tmp_path):
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = 4000\n'
           'try:\n'
           '    pass\n'
           'except Exception as TARGET_PRICE:\n'
           '    pass\n')
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ('TARGET_PRICE',)
    # 不再靜默套預設也不採用字面量：欄位被阻擋掃描污染，值退回預設並在 skipped 回報
    assert settings.TARGET_PRICE is None


def test_load_blocked_import_aliases_merged_into_skipped(tmp_path):
    _write(tmp_path, 'config.py',
           "TARGET_PRICE = 4000\n"
           "FROM_CITY = 'TYO'\n"
           'import os as TARGET_PRICE\n'
           'from os import path as FROM_CITY\n')
    settings = load_settings(tmp_path)
    assert set(settings.skipped_fields) == {'TARGET_PRICE', 'FROM_CITY'}
    assert settings.TARGET_PRICE is None
    assert settings.FROM_CITY == 'SPK'


def test_load_blocked_subscript_globals_merged_into_skipped(tmp_path):
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = 4000\n'
           "globals()['TARGET_PRICE'] = 9999\n")
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ('TARGET_PRICE',)
    assert settings.TARGET_PRICE is None


def test_load_opaque_setattr_with_known_field_skipped(tmp_path):
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = 4000\n'
           "setattr(globals(), 'TARGET_PRICE', 9999)\n")
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ('TARGET_PRICE',)
    assert settings.TARGET_PRICE is None


def test_load_opaque_exec_without_known_field_raises(tmp_path):
    # 設計選擇：模組層不透明呼叫且常數論證指不出受影響欄位時，load 直接
    # raise SettingsError（fail-closed），不併入 skipped_fields
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = 4000\n'
           "exec('value = 1')\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert '不透明' in str(excinfo.value)


def test_load_blocked_and_extraction_skipped_union(tmp_path):
    # blocked（except-as）與萃取 skipped（非字面量）取聯集，兩欄位皆退回預設並回報
    _write(tmp_path, 'config.py',
           'FROM_CITY = compute_city()\n'
           'TARGET_PRICE = 4000\n'
           'try:\n'
           '    pass\n'
           'except Exception as TARGET_PRICE:\n'
           '    pass\n')
    settings = load_settings(tmp_path)
    assert set(settings.skipped_fields) == {'FROM_CITY', 'TARGET_PRICE'}
    assert settings.FROM_CITY == 'SPK'
    assert settings.TARGET_PRICE is None


def test_convert_rejects_except_handler_and_import_alias(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'TARGET_PRICE = 4000\n'
                 "FROM_CITY = 'TYO'\n"
                 'import os as TARGET_PRICE\n'
                 'try:\n'
                 '    pass\n'
                 'except Exception as FROM_CITY:\n'
                 '    pass\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    message = str(excinfo.value)
    assert 'TARGET_PRICE' in message
    assert 'FROM_CITY' in message
    assert not dst.exists()


def test_convert_rejects_subscript_globals_assignment(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'TARGET_PRICE = 4000\n'
                 "globals()['TARGET_PRICE'] = 9999\n")
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()


@pytest.mark.parametrize('call_text', [
    "exec('value = 1')\n",
    # 屬性形式僅 receiver 為裸名 builtins 時計入（builtins.exec 續擋）
    "import builtins\nbuiltins.exec('value = 1')\n",
    "eval('1 + 1')\n",
    'globals()\n',
    'setattr(some_obj, some_name, 1)\n',
])
def test_convert_rejects_opaque_calls_without_known_field(tmp_path, call_text):
    src = _write(tmp_path, 'config.py', call_text + 'TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert '不透明' in str(excinfo.value)
    assert not dst.exists()


def test_convert_rejects_opaque_globals_subscript_read(tmp_path):
    # 僅讀取 globals()[已知鍵] 非指派目標：仍屬不透明呼叫，保守拒絕遷移
    src = _write(tmp_path, 'config.py',
                 "_value = globals()['TARGET_PRICE']\n"
                 'TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert '不透明' in str(excinfo.value)
    assert not dst.exists()


def test_load_and_convert_ignore_opaque_and_except_in_function_scope(tmp_path):
    _write(tmp_path, 'config.py',
           'def _helper():\n'
           '    try:\n'
           '        pass\n'
           '    except Exception as TARGET_PRICE:\n'
           '        pass\n'
           "    exec('TARGET_PRICE = 1')\n"
           'TARGET_PRICE = 4000\n')
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert settings.skipped_fields == ()
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(tmp_path / 'config.py', dst)
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


# ---------- Required 修正：opaque 收窄／subscript 收窄／AnnAssign／星號匯入 ----------

@pytest.mark.parametrize('call_text', [
    "import re\n_pattern = re.compile('x')\n",
    "obj.eval('1 + 1')\n",
    "obj.exec('value = 1')\n",
])
def test_opaque_narrowed_attribute_calls_allowed_load_and_convert(tmp_path, call_text):
    # 僅裸名呼叫或 receiver 為裸名 builtins 的屬性呼叫才算不透明；
    # re.compile／obj.eval 等自訂物件方法一律放行
    _write(tmp_path, 'config.py', call_text + 'TARGET_PRICE = 4000\n')
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert settings.skipped_fields == ()
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(tmp_path / 'config.py', dst)
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


@pytest.mark.parametrize('call_text', [
    "eval('1 + 1')\n",
    "import builtins\nbuiltins.eval('1 + 1')\n",
    'vars()\n',
    'locals()\n',
])
def test_opaque_bare_and_builtins_calls_blocked_load_and_convert(tmp_path, call_text):
    # 裸 eval 續擋、builtins.eval 續擋；vars/locals 補入不透明集合
    _write(tmp_path, 'config.py', call_text + 'TARGET_PRICE = 4000\n')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert '不透明' in str(excinfo.value)
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(tmp_path / 'config.py', dst)
    assert '不透明' in str(excinfo.value)
    assert not dst.exists()


def test_load_and_convert_allow_ordinary_dict_subscript_assignment(tmp_path):
    # 普通 dict 的常數鍵指派非模組綁定：load 保留字面量、convert 成功
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = 4000\n'
           '_d = {}\n'
           "_d['TARGET_PRICE'] = 9999\n")
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert settings.skipped_fields == ()
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(tmp_path / 'config.py', dst)
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


@pytest.mark.parametrize('target_text', [
    "globals()['TARGET_PRICE'] = 9999\n",
    "vars()['TARGET_PRICE'] = 9999\n",
    "locals()['TARGET_PRICE'] = 9999\n",
    "builtins.globals()['TARGET_PRICE'] = 9999\n",
    "_holder.__dict__['TARGET_PRICE'] = 9999\n",
    "__dict__['TARGET_PRICE'] = 9999\n",
])
def test_subscript_opaque_dict_bases_blocked_load_and_convert(tmp_path, target_text):
    # base 鏈含 globals()/locals()/vars()（裸名或 builtins.*）或 __dict__ 屬性時，
    # 常數鍵命中仍阻擋：load 列入 skipped 並退回預設、convert 以中性前綴拒絕
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = 4000\n' + target_text)
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ('TARGET_PRICE',)
    assert settings.TARGET_PRICE is None
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(tmp_path / 'config.py', dst)
    message = str(excinfo.value)
    assert 'TARGET_PRICE' in message
    assert '模組層綁定（含非字面量指派）' in message
    assert not dst.exists()


@pytest.mark.parametrize('block_header', [
    'if TYPE_CHECKING:\n',
    'if True:\n',
])
def test_annassign_without_value_exempt_from_blocked(tmp_path, block_header):
    # 純標註（無值 AnnAssign）不綁定，含 TYPE_CHECKING 區塊內皆豁免 blocked
    _write(tmp_path, 'config.py',
           'TARGET_PRICE = 4000\n'
           + block_header
           + '    TARGET_PRICE: int\n')
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert settings.skipped_fields == ()
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(tmp_path / 'config.py', dst)
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


def test_annassign_with_value_in_block_still_blocked(tmp_path):
    # 帶值 AnnAssign 在區塊內仍屬綁定，不因無值豁免而放行
    _write(tmp_path, 'config.py',
           'if True:\n'
           '    TARGET_PRICE: int = 9999\n')
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE is None
    assert settings.skipped_fields == ('TARGET_PRICE',)
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(tmp_path / 'config.py', dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()


def test_star_import_is_unresolved_opaque_load_and_convert(tmp_path):
    # 星號匯入無法指名綁定，視為未指名不透明：load raise、convert 拒絕
    _write(tmp_path, 'config.py',
           'from os import *\n'
           'TARGET_PRICE = 4000\n')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert '不透明' in str(excinfo.value)
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(tmp_path / 'config.py', dst)
    assert '不透明' in str(excinfo.value)
    assert not dst.exists()


def test_convert_blocked_message_uses_neutral_module_binding_prefix(tmp_path):
    # if 區塊內的字面量指派並非「非字面量指派」：前綴改中性模組層綁定文案
    src = _write(tmp_path, 'config.py',
                 'if True:\n'
                 '    TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    message = str(excinfo.value)
    assert '模組層綁定（含非字面量指派）' in message
    assert '有非字面量指派的設定欄位' not in message
    assert 'TARGET_PRICE' in message
    assert not dst.exists()


# ---------- C: lone surrogate ----------

def test_load_rejects_lone_surrogate_string_field(tmp_path):
    _write(tmp_path, 'config.json', '{"FROM_CITY": "\\ud800"}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert 'FROM_CITY' in str(excinfo.value)
    assert '\ud800' not in str(excinfo.value)


def test_load_rejects_lone_surrogate_resource_types_element(tmp_path):
    _write(tmp_path, 'config.json', '{"RESOURCE_TYPES": ["\\udcff"]}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert 'RESOURCE_TYPES' in str(excinfo.value)
    assert '\udcff' not in str(excinfo.value)


def test_settings_direct_rejects_lone_surrogate():
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', GMAIL_USER='\ud800')
    assert 'GMAIL_USER' in str(excinfo.value)


def test_convert_rejects_lone_surrogate_and_writes_nothing(tmp_path):
    src = _write(tmp_path, 'config.py', "FROM_CITY = '\\ud800'\n")
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'FROM_CITY' in str(excinfo.value)
    assert excinfo.value.__cause__ is None or '\ud800' not in str(excinfo.value)
    assert not dst.exists()


def test_convert_write_unicode_encode_error_becomes_settings_error(tmp_path, monkeypatch):
    # 寫入段防禦縱深：即使正規化被繞過而 payload 含 lone surrogate，
    # UTF-8 寫入的 UnicodeEncodeError 須轉 SettingsError(from None)、不寫入
    src = _write(tmp_path, 'config.py', "FROM_CITY = 'SPK'\nTARGET_PRICE = 4000\n")
    dst = tmp_path / 'config.json'
    original_validate = settings_loader._validate_and_normalize

    def _with_surrogate(raw):
        normalized = original_validate(raw)
        normalized['FROM_CITY'] = '\ud800'
        return normalized

    monkeypatch.setattr(settings_loader, '_validate_and_normalize', _with_surrogate)
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert excinfo.value.__cause__ is None
    assert '\ud800' not in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


# ---------- D: 發布競態（fchmod 暫存 fd、無路徑 chmod） ----------

def test_convert_uses_fchmod_on_temp_fd_without_path_chmod():
    source_text = open(
        os.path.join(ROOT, 'settings_loader.py'), encoding='utf-8').read()
    # Windows 無 os.fchmod：以 getattr 守衛後呼叫（monkeypatch os.fchmod 仍生效）
    assert "getattr(os, 'fchmod', None)" in source_text
    assert 'fchmod(fd' in source_text
    assert 'os.chmod(dst' not in source_text
    assert 'os.chmod(tmp_path' not in source_text
    assert 'os.chmod(' not in source_text
    # 寫入須為已檢查長度的位元組（'wb'），不得退回 text mode（Windows CRLF 擴張）
    assert "os.fdopen(fd, 'wb')" in source_text
    assert 'handle.write(encoded)' in source_text


# ---------- E: 數值下界與檔案大小上限 ----------

@pytest.mark.parametrize('payload,field_name', [
    ({'TARGET_PRICE': -1}, 'TARGET_PRICE'),
    ({'TARGET_PRICE': -0.5}, 'TARGET_PRICE'),
    ({'REQUEST_DELAY_SECONDS': -1}, 'REQUEST_DELAY_SECONDS'),
    ({'REQUEST_DELAY_SECONDS': -0.1}, 'REQUEST_DELAY_SECONDS'),
    ({'SCHEDULE_INTERVAL_MINUTES': 0}, 'SCHEDULE_INTERVAL_MINUTES'),
    ({'SCHEDULE_INTERVAL_MINUTES': 0.0}, 'SCHEDULE_INTERVAL_MINUTES'),
])
def test_numeric_lower_bounds_rejected(tmp_path, payload, field_name):
    _write_json(tmp_path, payload)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert field_name in str(excinfo.value)


def test_numeric_lower_bounds_boundary_values_accepted(tmp_path):
    _write_json(tmp_path, {
        'TARGET_PRICE': 0,
        'REQUEST_DELAY_SECONDS': 0,
        'SCHEDULE_INTERVAL_MINUTES': 1,
    })
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 0
    assert settings.REQUEST_DELAY_SECONDS == 0.0
    assert settings.SCHEDULE_INTERVAL_MINUTES == 1


def test_oversized_config_json_rejected_without_fallback(tmp_path):
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 1111\n')
    base = '{"TARGET_PRICE": 2222}'
    _write(tmp_path, 'config.json', base + ' ' * (1024 * 1024))
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert 'config.json' in str(excinfo.value)
    assert '上限' in str(excinfo.value)


def test_oversized_config_py_rejected(tmp_path):
    _write(tmp_path, 'config.py',
           '#' + 'x' * (1024 * 1024) + '\nTARGET_PRICE = 4000\n')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert 'config.py' in str(excinfo.value)
    assert '上限' in str(excinfo.value)


def test_config_json_exactly_at_size_limit_accepted(tmp_path):
    base = '{"TARGET_PRICE": 3333}'
    text = base + ' ' * (1024 * 1024 - len(base))
    assert len(text.encode('utf-8')) == 1024 * 1024
    _write(tmp_path, 'config.json', text)
    assert load_settings(tmp_path).TARGET_PRICE == 3333


# ---------- Phase 3: fd 讀取（FIFO／裝置／目錄／symlink／BOM／邊界） ----------

@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='platform without mkfifo')
def test_fifo_config_json_rejected_promptly(tmp_path):
    # 子行程 + timeout：迴歸（阻塞開啟 FIFO）時讓測試失敗而不掛住整個 suite
    os.mkfifo(tmp_path / 'config.json')
    code = (
        'import sys\n'
        f'sys.path.insert(0, {ROOT!r})\n'
        'from settings_loader import SettingsError, load_settings\n'
        'try:\n'
        f'    load_settings({str(tmp_path)!r})\n'
        'except SettingsError as exc:\n'
        "    print('SettingsError:' + str(exc))\n"
        'else:\n'
        '    raise SystemExit(3)\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', code],
        capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert 'config.json 無法讀取' in result.stdout


@pytest.mark.skipif(not os.path.exists('/dev/zero'), reason='no /dev/zero')
def test_symlink_to_dev_zero_config_json_rejected(tmp_path):
    # /dev/zero 的 st_size 為 0：舊實作會無界讀取；fd 實作以非-regular 拒絕
    os.symlink('/dev/zero', tmp_path / 'config.json')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 無法讀取'


def test_symlink_to_regular_config_json_loads(tmp_path):
    _write(tmp_path, 'real-config.json', json.dumps({'TARGET_PRICE': 4444}))
    os.symlink(tmp_path / 'real-config.json', tmp_path / 'config.json')
    settings = load_settings(tmp_path)
    assert settings.source == 'json'
    assert settings.TARGET_PRICE == 4444


def test_config_json_directory_rejected(tmp_path):
    (tmp_path / 'config.json').mkdir()
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 無法讀取'


def test_config_py_exactly_at_size_limit_accepted(tmp_path):
    prefix = 'TARGET_PRICE = 4000\n#'
    text = prefix + 'x' * (CONFIG_MAX_BYTES - len(prefix.encode('utf-8')) - 1) + '\n'
    assert len(text.encode('utf-8')) == CONFIG_MAX_BYTES
    _write(tmp_path, 'config.py', text)
    assert load_settings(tmp_path).TARGET_PRICE == 4000


def test_config_json_one_byte_over_size_limit_rejected(tmp_path):
    base = '{"TARGET_PRICE": 3333}'
    text = base + ' ' * (CONFIG_MAX_BYTES + 1 - len(base))
    assert len(text.encode('utf-8')) == CONFIG_MAX_BYTES + 1
    _write(tmp_path, 'config.json', text)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 超過大小上限'


def test_config_py_one_byte_over_size_limit_rejected(tmp_path):
    prefix = 'TARGET_PRICE = 4000\n#'
    text = prefix + 'x' * (CONFIG_MAX_BYTES + 1 - len(prefix.encode('utf-8')) - 1) + '\n'
    assert len(text.encode('utf-8')) == CONFIG_MAX_BYTES + 1
    _write(tmp_path, 'config.py', text)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 超過大小上限'


def test_bom_prefixed_json_and_py_both_load(tmp_path):
    json_dir = tmp_path / 'json-case'
    json_dir.mkdir()
    (json_dir / 'config.json').write_bytes(
        b'\xef\xbb\xbf' + json.dumps({'TARGET_PRICE': 5555}).encode('utf-8'))
    assert load_settings(json_dir).TARGET_PRICE == 5555
    py_dir = tmp_path / 'py-case'
    py_dir.mkdir()
    (py_dir / 'config.py').write_bytes(b'\xef\xbb\xbfTARGET_PRICE = 6666\n')
    settings = load_settings(py_dir)
    assert settings.source == 'py'
    assert settings.TARGET_PRICE == 6666


def test_deep_unary_py_payload_becomes_settings_error(tmp_path):
    # 8000 層一元減號：parser MemoryError（或等價深度錯誤）須轉 SettingsError
    _write(tmp_path, 'config.py', 'TARGET_PRICE = ' + '-' * 8000 + '1\n')
    with pytest.raises(SettingsError):
        load_settings(tmp_path)


def test_broken_symlink_config_py_raises_unreadable(tmp_path):
    os.symlink(tmp_path / 'missing-target.py', tmp_path / 'config.py')
    assert (tmp_path / 'config.py').is_symlink()
    assert not (tmp_path / 'config.py').exists()
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 無法讀取'


def test_json_sentinel_unknown_and_duplicate_keys_not_echoed(tmp_path):
    sentinel = 'SENTINEL_CREDENTIAL_AS_KEY_DO_NOT_LEAK'
    unknown_dir = tmp_path / 'unknown-case'
    unknown_dir.mkdir()
    _write_json(unknown_dir, {'TARGET_PRICE': 4000, sentinel: 1})
    with pytest.raises(SettingsError) as excinfo:
        load_settings(unknown_dir)
    assert sentinel not in str(excinfo.value)
    assert str(excinfo.value) == 'config.json 含未知鍵（1 件）'
    dup_dir = tmp_path / 'dup-case'
    dup_dir.mkdir()
    key = json.dumps(sentinel)
    _write(dup_dir, 'config.json', '{' + f'{key}: 1, {key}: 2' + '}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(dup_dir)
    assert sentinel not in str(excinfo.value)
    assert str(excinfo.value) == 'config.json 含重複鍵'


def test_json_integer_over_4300_digits_rejected_generically(tmp_path):
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": ' + '1' * 5000 + '}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 解析失敗'


@pytest.mark.skipif(sys.version_info < (3, 11), reason='set_int_max_str_digits requires Python 3.11+')
def test_json_integer_over_4300_digits_rejected_with_raised_host_limit(tmp_path):
    # B3：host 數字上限調高至 10000 後，5000 位整數仍由固定 4300 位
    # 上限拒絕（與 host 無關），訊息精確為解析失敗
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": ' + '1' * 5000 + '}')
    _original = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(10000)
    try:
        with pytest.raises(SettingsError) as excinfo:
            load_settings(tmp_path)
    finally:
        sys.set_int_max_str_digits(_original)
    assert str(excinfo.value) == 'config.json 解析失敗'


# ---------- Phase 3: convert 大小封頂 ----------

def test_convert_output_over_limit_rejected_no_dst_no_temp(tmp_path):
    # \x01 在 JSON 輸出被逃逸放大（1 字元 → \u0001 六字元），輸出必超上限，
    # 但 config.py 原始碼（每 \x01 四字元）仍在自身讀取上限內
    src = _write(tmp_path, 'config.py',
                 'FROM_CITY = "' + ('\\x01' * 200000) + '"\n')
    assert len(src.read_bytes()) <= CONFIG_MAX_BYTES
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert str(excinfo.value) == '轉換後的 config.json 超過大小上限'
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


def test_convert_output_over_limit_force_preserves_existing_dst(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'FROM_CITY = "' + ('\\x01' * 200000) + '"\n')
    dst = _write(tmp_path, 'config.json', '{"TARGET_PRICE": 9999}\n')
    before = dst.read_bytes()
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst, force=True)
    assert str(excinfo.value) == '轉換後的 config.json 超過大小上限'
    assert dst.read_bytes() == before
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


def test_convert_exactly_at_size_limit_roundtrips(tmp_path):
    # 以 convert 的 json.dumps 格式反推 padding，使輸出恰 == CONFIG_MAX_BYTES
    overhead = len(
        (json.dumps({'FROM_CITY': ''}, ensure_ascii=False,
                    sort_keys=True, indent=2) + '\n').encode('utf-8'))
    city = 'A' * (CONFIG_MAX_BYTES - overhead)
    src = _write(tmp_path, 'config.py', f"FROM_CITY = '{city}'\n")
    assert len(src.read_bytes()) <= CONFIG_MAX_BYTES
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    assert len(dst.read_bytes()) == CONFIG_MAX_BYTES
    settings = load_settings(tmp_path)
    assert settings.source == 'json'
    assert settings.FROM_CITY == city


# ---------- Phase 3: 數值 parity／bits 上限、bytes 路徑 ----------

def test_target_price_huge_int_bits_cap():
    # int 恆有限：10**400（bits 1329）接受、10**1400（bits 4651）以 bits 拒絕
    assert Settings(source='json', TARGET_PRICE=10**400).TARGET_PRICE == 10**400
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', TARGET_PRICE=10**1400)
    message = str(excinfo.value)
    assert 'TARGET_PRICE' in message
    assert '有限的 int/float' in message


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_target_price_nonfinite_float_rejected(value):
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', TARGET_PRICE=value)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert '有限的 int/float' in str(excinfo.value)


def test_schedule_huge_int_rejected_direct_and_via_json(tmp_path):
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', SCHEDULE_INTERVAL_MINUTES=10**4000)
    assert 'SCHEDULE_INTERVAL_MINUTES' in str(excinfo.value)
    assert '期望 int' in str(excinfo.value)
    _write(tmp_path, 'config.json',
           '{"SCHEDULE_INTERVAL_MINUTES": ' + '1' + '0' * 4000 + '}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert 'SCHEDULE_INTERVAL_MINUTES' in str(excinfo.value)


def test_request_delay_huge_int_rejected_without_context():
    # bits 內（1329）但 float() OverflowError：失敗例外不得帶 __context__
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', REQUEST_DELAY_SECONDS=10**400)
    assert 'REQUEST_DELAY_SECONDS' in str(excinfo.value)
    assert '有限的 int/float' in str(excinfo.value)
    assert excinfo.value.__context__ is None
    assert excinfo.value.__cause__ is None


def test_schedule_float_1e308_accepted_pinned():
    # 現行契約釘選：有限且整數值的 float 接受並轉 int（bits 1024，未超 cap）
    settings = Settings(source='json', SCHEDULE_INTERVAL_MINUTES=1e308)
    assert settings.SCHEDULE_INTERVAL_MINUTES == int(1e308)
    assert isinstance(settings.SCHEDULE_INTERVAL_MINUTES, int)


def test_bytes_paths_become_settings_errors(tmp_path):
    with pytest.raises(SettingsError) as excinfo:
        load_settings(directory=b'/tmp')
    assert str(excinfo.value) == '設定目錄不存在或不是目錄'
    assert excinfo.value.__cause__ is None
    with pytest.raises(SettingsError) as excinfo:
        extract_config_literals(b'TARGET_PRICE = 4000\n')
    assert str(excinfo.value) == 'config.py 無法讀取'
    assert excinfo.value.__cause__ is None
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(b'config.py', tmp_path / 'config.json')
    assert str(excinfo.value) == '來源 config.py 不存在或不是檔案'
    assert excinfo.value.__cause__ is None
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, b'config.json')
    assert str(excinfo.value) == '來源 config.py 不存在或不是檔案'
    assert not (tmp_path / 'config.json').exists()


# ---------- Phase 3 複審：子類別說謊／NUL 路徑／寫入位元組 ----------

def test_evil_int_bit_length_liar_rejected():
    # int 子類別覆寫 bit_length() 回 0 不得繞過 bits 上限：
    # 正規化須先轉原生 int，10**5000（16610 bits）一律拒絕
    class EvilInt(int):
        def bit_length(self):
            return 0

    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', TARGET_PRICE=EvilInt(10**5000))
    assert 'TARGET_PRICE' in str(excinfo.value)
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', SCHEDULE_INTERVAL_MINUTES=EvilInt(10**5000))
    assert 'SCHEDULE_INTERVAL_MINUTES' in str(excinfo.value)
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', REQUEST_DELAY_SECONDS=EvilInt(10**5000))
    assert 'REQUEST_DELAY_SECONDS' in str(excinfo.value)


def test_evil_int_lt_liar_rejected_for_target_price():
    # int 子類別覆寫 __lt__ 回 False 不得繞過下界：-5 須被拒絕
    class EvilNeg(int):
        def __lt__(self, other):
            return False

    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', TARGET_PRICE=EvilNeg(-5))
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert '__lt__' not in str(excinfo.value)


def test_evil_float_is_integer_liar_rejected_for_schedule():
    # float 子類別覆寫 is_integer() 回 True 不得讓 1.5 過關轉 int(1)
    class EvilFloat(float):
        def is_integer(self):
            return True

    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', SCHEDULE_INTERVAL_MINUTES=EvilFloat(1.5))
    assert 'SCHEDULE_INTERVAL_MINUTES' in str(excinfo.value)


def test_int_float_subclasses_canonicalized_to_plain_types():
    # 範圍內的正常子類別實例：儲存值須為原生 int/float（type is 原生型別）
    class MyInt(int):
        pass

    class MyFloat(float):
        pass

    settings = Settings(
        source='json', TARGET_PRICE=MyInt(5),
        SCHEDULE_INTERVAL_MINUTES=MyInt(60),
        REQUEST_DELAY_SECONDS=MyFloat(0.5))
    assert settings.TARGET_PRICE == 5
    assert type(settings.TARGET_PRICE) is int
    assert type(settings.SCHEDULE_INTERVAL_MINUTES) is int
    assert settings.REQUEST_DELAY_SECONDS == 0.5
    assert type(settings.REQUEST_DELAY_SECONDS) is float
    float_settings = Settings(source='json', TARGET_PRICE=MyFloat(5.5))
    assert float_settings.TARGET_PRICE == 5.5
    assert type(float_settings.TARGET_PRICE) is float


def test_evil_int_dunder_int_raises_settings_error_target_price():
    # int 子類別 __int__ 拋 RuntimeError：canonicalize 收斂為欄位
    # SettingsError（旗標後 _fail，不外洩原例外、不攜帶 __context__）
    class EvilInt(int):
        def __int__(self):
            raise RuntimeError('evil-int')

    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', TARGET_PRICE=EvilInt(5))
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert excinfo.value.__context__ is None
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', SCHEDULE_INTERVAL_MINUTES=EvilInt(60))
    assert 'SCHEDULE_INTERVAL_MINUTES' in str(excinfo.value)
    assert excinfo.value.__context__ is None


def test_evil_float_dunder_float_raises_settings_error_schedule_and_delay():
    # float 子類別 __float__ 拋 RuntimeError：SCHEDULE／REQUEST_DELAY
    # canonicalize 同樣收斂為欄位 SettingsError
    class EvilFloat(float):
        def __float__(self):
            raise RuntimeError('evil-float')

    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', SCHEDULE_INTERVAL_MINUTES=EvilFloat(60.0))
    assert 'SCHEDULE_INTERVAL_MINUTES' in str(excinfo.value)
    assert excinfo.value.__context__ is None
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', REQUEST_DELAY_SECONDS=EvilFloat(0.5))
    assert 'REQUEST_DELAY_SECONDS' in str(excinfo.value)
    assert excinfo.value.__context__ is None


def test_evil_str_encode_raises_settings_error_surrogate_message():
    # str 子類別 encode() 拋 RuntimeError：孤立代理字元試驗收斂為真，
    # 走同欄位 surrogate 錯誤訊息，不外洩原例外
    class EvilStr(str):
        def encode(self, *args, **kwargs):
            raise RuntimeError('evil-encode')

    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', FROM_CITY=EvilStr('SPK'))
    assert 'FROM_CITY' in str(excinfo.value)
    assert '孤立代理字元' in str(excinfo.value)


def test_target_price_bit_cap_boundary_preserved():
    # canonicalization 不得改變既有邊界：2**4095（4096 bits）接受、2**4096 拒絕
    assert Settings(source='json', TARGET_PRICE=2**4095).TARGET_PRICE == 2**4095
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', TARGET_PRICE=2**4096)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert '有限的 int/float' in str(excinfo.value)


def test_nul_byte_paths_become_settings_errors(tmp_path):
    # 含 NUL 路徑的 os.open／Path.resolve 拋 ValueError，須一律轉
    # SettingsError（from None），不得讓原始 ValueError 外洩
    with pytest.raises(SettingsError) as excinfo:
        extract_config_literals('/tmp/\x00x')
    assert excinfo.value.__cause__ is None
    with pytest.raises(SettingsError):
        load_settings('/tmp/\x00x')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError):
        convert_config_py_to_json('/tmp/\x00x', dst)
    assert not dst.exists()
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, f'{tmp_path}/\x00config.json')
    assert excinfo.value.__cause__ is None
    with pytest.raises(SettingsError):
        convert_config_py_to_json(src, f'{tmp_path}/\x00config.json', force=True)
    assert not dst.exists()


def test_convert_json_dumps_memory_error_becomes_settings_error(tmp_path, monkeypatch):
    # dumps＋encode 段的 MemoryError 須轉 SettingsError(from None)、無殘檔
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'

    def _raise_memory(*args, **kwargs):
        raise MemoryError('simulated dumps exhaustion')

    monkeypatch.setattr(json, 'dumps', _raise_memory)
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert str(excinfo.value) == '寫入目標 JSON 失敗'
    assert excinfo.value.__cause__ is None
    assert 'simulated' not in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


@pytest.mark.skipif(
    sys.platform == 'win32' or not hasattr(os, 'fchmod'),
    reason='POSIX with os.fchmod only')
def test_convert_succeeds_without_os_fchmod_and_keeps_0600(tmp_path, monkeypatch):
    # 無 os.fchmod（Windows）守衛的行為：刪除 fchmod 後 convert 仍成功，
    # 且 mkstemp 的 0600 使目標維持 0o600（monkeypatch 於測後自動還原）
    assert 'fchmod' in dir(os)  # 原始平台具備 fchmod（skipif 已排除不具備者）
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'
    monkeypatch.delattr(os, 'fchmod', raising=False)
    assert not hasattr(os, 'fchmod')
    convert_config_py_to_json(src, dst)
    assert stat.S_IMODE(os.stat(dst).st_mode) == 0o600
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


def test_file_grown_after_fstat_rejected_by_read_cap(tmp_path, monkeypatch):
    # TOCTOU 增長：fstat 回傳小尺寸後檔案被追加超過上限，讀取總量封頂
    # 須以「超過大小上限」拒絕（非截斷成功讀取）；monkeypatch 於測後還原
    _write_json(tmp_path, {'TARGET_PRICE': 7777})
    target = tmp_path / 'config.json'
    real_fstat = os.fstat
    state = {'grown': False}

    def _growing_fstat(fd):
        result = real_fstat(fd)
        if not state['grown']:
            state['grown'] = True
            payload = b' ' * (CONFIG_MAX_BYTES + 1)
            append_fd = os.open(str(target), os.O_WRONLY | os.O_APPEND)
            try:
                view = memoryview(payload)
                while view:
                    written = os.write(append_fd, view)
                    view = view[written:]
            finally:
                os.close(append_fd)
        return result

    monkeypatch.setattr(os, 'fstat', _growing_fstat)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 超過大小上限'
    assert state['grown']


def test_multibyte_char_straddling_read_chunk_boundary_loads(tmp_path):
    # '€'（3-byte UTF-8）起始位元組落在 65536 chunk 邊界前 1 byte：
    # 讀取以 bytes 拼接再解碼，跨界字元不得損壞
    prefix = '{"FROM_CITY": "'
    padding = 'A' * (65535 - len(prefix.encode('utf-8')))
    value = padding + '€' + 'tail'
    text = prefix + value + '"}'
    encoded = text.encode('utf-8')
    assert encoded[65535:65538] == '€'.encode('utf-8')
    assert len(encoded) < CONFIG_MAX_BYTES
    _write(tmp_path, 'config.json', text)
    assert load_settings(tmp_path).FROM_CITY == value


# ---------- Phase 4a: AST scanner/extractor 加固（mutating 呼叫／AugAssign／定義重綁） ----------

@pytest.mark.parametrize('call_text', [
    "RESOURCE_TYPES.append('X')\n",
    "RESOURCE_TYPES.extend(['X'])\n",
    "RESOURCE_TYPES.insert(0, 'X')\n",
    "RESOURCE_TYPES.remove('EzTravel')\n",
    'RESOURCE_TYPES.pop()\n',
    '_popped = RESOURCE_TYPES.pop()\n',
    'RESOURCE_TYPES.clear()\n',
    'RESOURCE_TYPES.sort()\n',
    'RESOURCE_TYPES.reverse()\n',
    "RESOURCE_TYPES.__setitem__(0, 'X')\n",
    "if True:\n    RESOURCE_TYPES.append('X')\n",
    "list.append(RESOURCE_TYPES, 'X')\n",
    "builtins.list.append(RESOURCE_TYPES, 'X')\n",
    'RESOURCE_TYPES.popitem()\n',
    "RESOURCE_TYPES.__ior__(['X'])\n",
])
def test_mutating_call_on_known_field_blocked_load_and_convert(tmp_path, call_text):
    # 就地改寫已知欄位：load 退回預設並列入 skipped、convert 拒絕不寫檔
    src = _write(tmp_path, 'config.py',
                 "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + call_text)
    settings = load_settings(tmp_path)
    assert 'RESOURCE_TYPES' in settings.skipped_fields
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'RESOURCE_TYPES' in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


@pytest.mark.parametrize('aug_text', [
    "RESOURCE_TYPES[0] += 'X'\n",
    'RESOURCE_TYPES.x += 1\n',
])
def test_augassign_non_name_target_blocked_load_and_convert(tmp_path, aug_text):
    # Subscript／Attribute 目標的 AugAssign 同樣就地改寫：萃取層記跳過、
    # load 退回預設、convert 拒絕不寫檔
    src = _write(tmp_path, 'config.py',
                 "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + aug_text)
    values, skipped = extract_config_literals(src)
    assert 'RESOURCE_TYPES' not in values
    assert 'RESOURCE_TYPES' in skipped
    settings = load_settings(tmp_path)
    assert 'RESOURCE_TYPES' in settings.skipped_fields
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'RESOURCE_TYPES' in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


@pytest.mark.parametrize('rebind_text', [
    'def TARGET_PRICE():\n    pass\n',
    'async def TARGET_PRICE():\n    pass\n',
    'class TARGET_PRICE:\n    pass\n',
    'if True:\n    def TARGET_PRICE():\n        pass\n',
    'if True:\n    async def TARGET_PRICE():\n        pass\n',
    'if True:\n    class TARGET_PRICE:\n        pass\n',
])
def test_definition_rebinding_known_name_blocked_load_and_convert(tmp_path, rebind_text):
    # def／async def／class 定義名稱即模組層重綁（本體局部同名除外）
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n' + rebind_text)
    settings = load_settings(tmp_path)
    assert 'TARGET_PRICE' in settings.skipped_fields
    assert settings.TARGET_PRICE is None
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


@pytest.mark.skipif(sys.version_info < (3, 12), reason='type statement requires Python 3.12+')
def test_typealias_rebinding_known_name_blocked_load_and_convert(tmp_path):
    src = _write(tmp_path, 'config.py',
                 'TARGET_PRICE = 4000\ntype TARGET_PRICE = int\n')
    settings = load_settings(tmp_path)
    assert 'TARGET_PRICE' in settings.skipped_fields
    assert settings.TARGET_PRICE is None
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


def test_dotted_import_binds_top_level_name_blocked_load_and_convert(tmp_path):
    # import FIELD.sub（無 asname）綁定頂層 FIELD
    src = _write(tmp_path, 'config.py',
                 'TARGET_PRICE = 4000\nimport TARGET_PRICE.sub\n')
    settings = load_settings(tmp_path)
    assert 'TARGET_PRICE' in settings.skipped_fields
    assert settings.TARGET_PRICE is None
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'TARGET_PRICE' in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


@pytest.mark.parametrize('extra_text', [
    '_n = len(RESOURCE_TYPES)\n',
    "', '.join(RESOURCE_TYPES)\n",
    "_n = RESOURCE_TYPES.count('Ct')\n",
    "_copy = RESOURCE_TYPES.copy()\n_copy.append('X')\n",
    "def _f():\n    RESOURCE_TYPES.append('X')\n",
    '_read = RESOURCE_TYPES\n',
])
def test_readonly_and_local_mutating_calls_allowed_load_and_convert(tmp_path, extra_text):
    # 非 mutating 讀取與函式本體內的局部同名不阻擋：load 保留字面量、convert 成功
    src = _write(tmp_path, 'config.py',
                 "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + extra_text)
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ()
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    assert json.loads(dst.read_text(encoding='utf-8')) == {
        'RESOURCE_TYPES': ['EzTravel', 'Ct']}


@pytest.mark.parametrize('extra_text', [
    # 函式預設參數在定義時於模組作用域求值
    'def _f(_x=RESOURCE_TYPES.pop()):\n    pass\n',
    # lambda 預設參數在定義時求值（本體不求值，見下方正向控制）
    '_f = lambda _x=RESOURCE_TYPES.pop(): _x\n',
    # decorator 表達式在定義時求值
    '@RESOURCE_TYPES.pop()\ndef _f():\n    pass\n',
    # 類別基底在定義時求值
    'class _C(RESOURCE_TYPES.pop()):\n    pass\n',
    # 模組層 comprehension 元素表達式在模組載入時求值
    "_x = [RESOURCE_TYPES.append('X') for _ in range(1)]\n",
])
def test_mutating_call_in_executed_at_definition_context_blocked(tmp_path, extra_text):
    # 定義時執行的 mutating 呼叫就地改寫已知欄位（與本體內局部同名不同）：
    # load 退回預設並列入 skipped、convert 拒絕不寫檔
    src = _write(tmp_path, 'config.py',
                 "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + extra_text)
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ('RESOURCE_TYPES',)
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert 'RESOURCE_TYPES' in str(excinfo.value)
    assert not dst.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith('.tmp')] == []


@pytest.mark.parametrize('text,field_name,expected_value,expected_payload', [
    # 函式本體內嵌套定義同名函式為局部名稱，不阻擋模組層字面量
    (
        'TARGET_PRICE = 4000\n'
        'def _outer():\n'
        '    def TARGET_PRICE():\n'
        '        pass\n',
        'TARGET_PRICE', 4000, {'TARGET_PRICE': 4000},
    ),
    # 類別本體內同名方法為類別屬性，不重綁模組層名稱
    (
        'TARGET_PRICE = 4000\n'
        'class _Holder:\n'
        '    def TARGET_PRICE(self):\n'
        '        pass\n',
        'TARGET_PRICE', 4000, {'TARGET_PRICE': 4000},
    ),
    # 非 mutating 讀取方法（指派與裸表達式兩種形式）不阻擋
    (
        "FROM_CITY = 'TYO'\n"
        '_x = FROM_CITY.upper()\n'
        'FROM_CITY.upper()\n',
        'FROM_CITY', 'TYO', {'FROM_CITY': 'TYO'},
    ),
    (
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n"
        "_i = RESOURCE_TYPES.index('Ct')\n",
        'RESOURCE_TYPES', ('EzTravel', 'Ct'),
        {'RESOURCE_TYPES': ['EzTravel', 'Ct']},
    ),
    # lambda 本體內的 mutating 呼叫未被呼叫不執行，屬豁免（預設參數見上方阻擋案例）
    (
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n"
        "_f = lambda: RESOURCE_TYPES.append('X')\n",
        'RESOURCE_TYPES', ('EzTravel', 'Ct'),
        {'RESOURCE_TYPES': ['EzTravel', 'Ct']},
    ),
])
def test_definition_scope_and_readonly_controls_allowed_load_and_convert(
        tmp_path, text, field_name, expected_value, expected_payload):
    # 正向控制：局部同名定義、非 mutating 讀取與未呼叫 lambda 本體
    # 皆不阻擋：load 保留字面量且 skipped 為空、convert 成功
    src = _write(tmp_path, 'config.py', text)
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ()
    assert getattr(settings, field_name) == expected_value
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    assert json.loads(dst.read_text(encoding='utf-8')) == expected_payload


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_chained_subscript_target_scan_terminates_quickly(tmp_path):
    # 鏈式 Subscript 指派目標 x10000（約 160KB，仍在 1MiB 上限內）：
    # 掃描不得二次方耗時；子行程 + timeout 迴歸（DoS）時讓測試失敗
    # 而不掛住整個 suite，預期快速 SettingsError
    chain = "globals()" + "['TARGET_PRICE']" * 10000
    _write(tmp_path, 'config.py', chain + ' = 9999\n')
    code = (
        'import sys\n'
        f'sys.path.insert(0, {ROOT!r})\n'
        'from settings_loader import SettingsError, load_settings\n'
        'try:\n'
        f'    load_settings({str(tmp_path)!r})\n'
        'except SettingsError as exc:\n'
        "    print('SettingsError:' + str(exc))\n"
        'else:\n'
        '    raise SystemExit(3)\n'
    )
    result = subprocess.run(
        [sys.executable, '-c', code],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert 'SettingsError' in result.stdout


# ---------- Phase 4b: AST scanner 間接形式（別名／本地輔助／類別本體／dict 提供者／不透明別名） ----------

def _assert_4b_blocked(tmp_path, text, field_name):
    src = _write(tmp_path, 'config.py', text)
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == (field_name,)
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert field_name in str(excinfo.value)
    assert not dst.exists()
    return settings


def _assert_4b_opaque(tmp_path, text):
    src = _write(tmp_path, 'config.py', text)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert '不透明' in str(excinfo.value)
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert '不透明' in str(excinfo.value)
    assert not dst.exists()


def _assert_4b_allowed(tmp_path, text, expected_payload):
    src = _write(tmp_path, 'config.py', text)
    settings = load_settings(tmp_path)
    assert settings.skipped_fields == ()
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    assert json.loads(dst.read_text(encoding='utf-8')) == expected_payload
    return settings


@pytest.mark.parametrize('extra_text', [
    "_r = RESOURCE_TYPES\n_r.append('X')\n",
    "_r = RESOURCE_TYPES\n_r.remove('EzTravel')\n",
    "_r = RESOURCE_TYPES\n_r.pop()\n",
    "_a = RESOURCE_TYPES\n_b = _a\n_b.append('X')\n",
    "_r = RESOURCE_TYPES\n_r[0] = 'X'\n",
    "_r = RESOURCE_TYPES\n_r[0] += 'X'\n",
    "_r = RESOURCE_TYPES\ndel _r[0]\n",
    "_r = RESOURCE_TYPES\n_r += ['X']\n",
])
def test_indirect_field_alias_mutation_blocked_load_and_convert(tmp_path, extra_text):
    # A：欄位別名（直接／鏈）就地改寫同一可變物件，靜默遺失同
    # 直接 RESOURCE_TYPES.append：load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path,
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + extra_text,
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')


@pytest.mark.parametrize('extra_text', [
    # 參數 mutator 位置傳入
    "def _m(x):\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # 參數 mutator 關鍵字傳入（依參數名對映）
    "def _m(x):\n    x.append('X')\n_m(x=RESOURCE_TYPES)\n",
    # 參數 subscript 指派亦屬就地改寫
    "def _m(x):\n    x[0] = 'X'\n_m(RESOURCE_TYPES)\n",
    # 別名傳入參數 mutator
    "def _m(x):\n    x.append('X')\n_r = RESOURCE_TYPES\n_m(_r)\n",
    # 經函式別名呼叫原 mutator
    "def _m(x):\n    x.append('X')\n_h = _m\n_h(RESOURCE_TYPES)\n",
])
def test_local_helper_param_mutation_blocked_load_and_convert(tmp_path, extra_text):
    # B：本地輔助函式本體不下探、僅在呼叫點依參數改寫分析傳播污點
    settings = _assert_4b_blocked(
        tmp_path,
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + extra_text,
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')


def test_local_helper_global_write_blocked_load_and_convert(tmp_path):
    # B：輔助函式以 global 改寫已知欄位並被呼叫
    settings = _assert_4b_blocked(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'def _m():\n'
        '    global TARGET_PRICE\n'
        '    TARGET_PRICE = 9999\n'
        '_m()\n',
        'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


def test_local_helper_direct_mutation_blocked_load_and_convert(tmp_path):
    # B：輔助函式本體直接就地改寫已知欄位並被呼叫
    settings = _assert_4b_blocked(
        tmp_path,
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n"
        'def _m():\n'
        "    RESOURCE_TYPES.append('X')\n"
        '_m()\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')


@pytest.mark.parametrize('extra_text', [
    # 純讀取輔助函式（len）傳入已知欄位放行
    "def _m(x):\n    return len(x)\n_n = _m(RESOURCE_TYPES)\n",
    # mutator 輔助函式未被呼叫放行
    "def _m(x):\n    x.append('X')\n",
    # mutator 輔助函式以字面量清單呼叫放行
    "def _m(x):\n    x.append('X')\n_m(['X'])\n",
    # 別名重綁至非別名值後 untrack：新清單的 append 放行
    "_r = RESOURCE_TYPES\n_r = ['X']\n_r.append('Y')\n",
    # 函式名重綁至純讀取後 untrack：後續呼叫放行
    "def _m(x):\n    x.append('X')\n_m = len\n_n = _m(RESOURCE_TYPES)\n",
])
def test_local_helper_and_alias_rebind_controls_allowed(tmp_path, extra_text):
    settings = _assert_4b_allowed(
        tmp_path,
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + extra_text,
        {'RESOURCE_TYPES': ['EzTravel', 'Ct']})
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    "class _C:\n    RESOURCE_TYPES.append('X')\n",
    "class _C:\n    _x = RESOURCE_TYPES.pop()\n",
    "class _C:\n"
    "    def _m(self, _v=RESOURCE_TYPES.pop()):\n"
    "        pass\n",
])
def test_class_body_executed_mutation_blocked_load_and_convert(tmp_path, extra_text):
    # C：類別本體建立時執行，其中 mutating 呼叫（含方法 defaults）
    # 就地改寫已知欄位，與純名稱綁定的類別命名空間不同
    settings = _assert_4b_blocked(
        tmp_path,
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + extra_text,
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')


def test_class_body_plain_name_assignment_allowed(tmp_path):
    # C 正向控制：類別本體純名稱指派僅屬類別命名空間，模組層
    # 字面量不受影響（load 保留 4000、convert 成功）
    settings = _assert_4b_allowed(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'class _C:\n'
        '    TARGET_PRICE = 9999\n',
        {'TARGET_PRICE': 4000})
    assert settings.TARGET_PRICE == 4000


@pytest.mark.parametrize('class_text', [
    # 純指派（原始重現）：global 宣告使同名指派改綁模組層而非類別
    # 命名空間，執行期模組值為 4200 而非頂層字面量 4000
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    TARGET_PRICE = 4200\n',
    # walrus 目標
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    _x = (TARGET_PRICE := 4200)\n',
    # tuple 解包目標
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    TARGET_PRICE, _y = 4200, 1\n',
    # starred 解包目標
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    TARGET_PRICE, *_y = [4200, 1, 2]\n',
    # for 目標
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    for TARGET_PRICE in [4200]:\n'
    '        pass\n',
    # with as 目標（nullcontext 僅語法層，執行語意為綁定回傳值）
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    with nullcontext(4200) as TARGET_PRICE:\n'
    '        pass\n',
    # except as 綁定
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    try:\n'
    "        raise ValueError('x')\n"
    '    except ValueError as TARGET_PRICE:\n'
    '        pass\n',
    # match 捕獲綁定
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    match 4200:\n'
    '        case TARGET_PRICE:\n'
    '            pass\n',
    # import asname 綁定
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    import os as TARGET_PRICE\n',
    # from import asname 綁定
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    from os import path as TARGET_PRICE\n',
    # def 名稱重綁（定義時以類別作用域綁定，global 下改綁模組層）
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    def TARGET_PRICE():\n'
    '        pass\n',
    # async def 名稱重綁
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    async def TARGET_PRICE():\n'
    '        pass\n',
    # 巢狀 class 名稱重綁（以外圍類別棧頂判定）
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    class TARGET_PRICE:\n'
    '        pass\n',
    # if 區塊內指派
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    if True:\n'
    '        TARGET_PRICE = 4200\n',
    # 死分支內的 global 宣告：作用域靜態決定，後續指派仍改綁模組層
    'class _C:\n'
    '    if False:\n'
    '        global TARGET_PRICE\n'
    '    TARGET_PRICE = 4200\n',
    # try 內的 global 宣告同屬 static，結束後指派仍改綁模組層
    'class _C:\n'
    '    try:\n'
    '        global TARGET_PRICE\n'
    '    except Exception:\n'
    '        pass\n'
    '    TARGET_PRICE = 4200\n',
    # 內層類別自有 global：以內層棧頂判定（外層無宣告亦阻擋）
    'class _C:\n'
    '    class _D:\n'
    '        global TARGET_PRICE\n'
    '        TARGET_PRICE = 4200\n',
    # 方法 defaults 於定義時以類別作用域求值：其中 walrus 目標
    # 經外圍 global 宣告改綁模組層
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    def _m(self, _v=(TARGET_PRICE := 4200)):\n'
    '        pass\n',
    # 巢狀類別標頭（bases）於外圍作用域求值：外層 global 下標頭
    # walrus 改綁模組層（內層宣告不溯及標頭）
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    class _D((TARGET_PRICE := object)):\n'
    '        pass\n',
    # AugAssign（既有已阻擋的 lock-in：aug 別名／欄位名判定）
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    TARGET_PRICE += 200\n',
    # del（既有已阻擋的 lock-in：delete 別名／欄位名判定）
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    del TARGET_PRICE\n',
])
def test_class_body_global_write_blocked_load_and_convert(
        tmp_path, class_text):
    # R1：類別本體經 global 宣告的同名綁定改綁模組層欄位，頂層
    # 字面量 4000 不再可信，load 退回預設並列入 skipped、convert
    # 以欄位名拒絕（探針：其餘形式執行期模組值皆異於 4000；帶值
    # AnnAssign 形式於 compile 期即 SyntaxError，自 R3 起於解析
    # 階段拒絕，另見 test_r3_class_body_global_annassign...）
    settings = _assert_4b_blocked(
        tmp_path, 'TARGET_PRICE = 4000\n' + class_text, 'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


@pytest.mark.parametrize('class_text', [
    # subscript 指派（既有已阻擋 lock-in：欄位根名判定）
    'class _C:\n'
    '    global RESOURCE_TYPES\n'
    "    RESOURCE_TYPES[0] = 'X'\n",
    # append 就地改寫（既有已阻擋 lock-in：mutating 呼叫判定）
    'class _C:\n'
    '    global RESOURCE_TYPES\n'
    "    RESOURCE_TYPES.append('X')\n",
    # match MatchStar 捕獲綁定
    'class _C:\n'
    '    global RESOURCE_TYPES\n'
    '    match [1, 2]:\n'
    '        case [*RESOURCE_TYPES]:\n'
    '            pass\n',
])
def test_class_body_global_resource_types_blocked_load_and_convert(
        tmp_path, class_text):
    settings = _assert_4b_blocked(
        tmp_path,
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n" + class_text,
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')


@pytest.mark.skipif(
    sys.version_info < (3, 12),
    reason='type statement requires Python 3.12+')
def test_class_body_global_typealias_blocked_load_and_convert(tmp_path):
    # 類別本體內 TypeAlias 名稱經 global 宣告改綁模組層
    settings = _assert_4b_blocked(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'class _C:\n'
        '    global TARGET_PRICE\n'
        '    type TARGET_PRICE = int\n',
        'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


@pytest.mark.parametrize('class_text', [
    # 只讀 global：宣告後僅讀取模組層同名，不重綁
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    _x = TARGET_PRICE\n',
    # global 非已知欄位名：宣告集過濾後為空，同名指派仍屬類別
    # 命名空間（此處綁定非欄位名）
    'class _C:\n'
    '    global OTHER_X\n'
    '    OTHER_X = 1\n',
    # comprehension 目標屬 comprehension 自身作用域，不受類別
    # global 宣告影響
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    _x = [TARGET_PRICE for TARGET_PRICE in [4200]]\n',
    # 外層 global 不及內層本體：內層純指派仍屬內層類別命名空間
    # （棧頂替換而非聯集）
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    class _D:\n'
    '        TARGET_PRICE = 4200\n',
    # 方法本體的 global 不由類別 static 收集下探：類別純指派仍
    # 屬類別命名空間（方法未被呼叫）
    'class _C:\n'
    '    def _m(self):\n'
    '        global TARGET_PRICE\n'
    '        TARGET_PRICE = 4200\n'
    '    TARGET_PRICE = 9999\n',
    # 類別 global＋未呼叫方法內同名指派（方法無 global）：方法
    # 本體不下探，模組層字面量不受影響
    'class _C:\n'
    '    global TARGET_PRICE\n'
    '    def _m(self):\n'
    '        TARGET_PRICE = 4200\n',
    # 內層 global 標頭 walrus 放行側：外層無宣告時，內層標頭於
    # 外圍類別作用域求值，walrus 綁定外圍類別命名空間（內層
    # 本體的 global 宣告不溯及標頭）
    'class _C:\n'
    '    class _D((TARGET_PRICE := object)):\n'
    '        global TARGET_PRICE\n'
    '        pass\n',
    # 同上放行側的無宣告內層版：標頭 walrus 綁定外圍類別命名空間
    'class _C:\n'
    '    class _D((TARGET_PRICE := object)):\n'
    '        pass\n',
])
def test_class_body_global_nonbinding_allowed_load_and_convert(
        tmp_path, class_text):
    # R1 正向控制：未經有效 global 改綁模組層的綁定或讀取，load
    # 保留 4000、convert 成功（探針：執行期模組值皆維持 4000）
    settings = _assert_4b_allowed(
        tmp_path,
        'TARGET_PRICE = 4000\n' + class_text,
        {'TARGET_PRICE': 4000})
    assert settings.TARGET_PRICE == 4000


def test_class_method_body_mutation_uncalled_allowed(tmp_path):
    # C 正向控制：方法本體不下探，未呼叫的方法內 mutating 呼叫放行
    settings = _assert_4b_allowed(
        tmp_path,
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n"
        'class _C:\n'
        '    def _m(self):\n'
        "        RESOURCE_TYPES.append('X')\n",
        {'RESOURCE_TYPES': ['EzTravel', 'Ct']})
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    "_d = __dict__\n_d['TARGET_PRICE'] = 9999\n",
    "_g = globals()\n_g['TARGET_PRICE'] = 9999\n",
    "__dict__.update({'TARGET_PRICE': 9999})\n",
    "__dict__.setdefault('TARGET_PRICE', 9999)\n",
    "__dict__.pop('TARGET_PRICE')\n",
    "__dict__.__setitem__('TARGET_PRICE', 9999)\n",
    "_g = globals()\n_g.update({'TARGET_PRICE': 9999})\n",
    "_d = __dict__\n_d.update({'TARGET_PRICE': 9999})\n",
    "import sys\ngetattr(sys, '__dict__').update({'TARGET_PRICE': 9999})\n",
])
def test_dict_provider_alias_and_method_mutation_blocked(tmp_path, extra_text):
    # D：模組 dict 提供者別名與直接方法改寫的已知鍵命中：load
    # 列入 skipped 並退回預設、convert 以欄位名拒絕
    settings = _assert_4b_blocked(
        tmp_path,
        'TARGET_PRICE = 4000\n' + extra_text,
        'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


@pytest.mark.parametrize('extra_text', [
    "_k = 'TARGET_PRICE'\n__dict__[_k] = 9999\n",
    "_d = __dict__\n_k = 'TARGET_PRICE'\n_d[_k] = 9999\n",
])
def test_dict_provider_nonconstant_key_opaque_load_and_convert(tmp_path, extra_text):
    # D：dict 提供者非 Const 鍵指派無法指認是否命中已知欄位，
    # 按不透明未解析 fail-closed（load raise、convert 拒絕）
    _assert_4b_opaque(tmp_path, 'TARGET_PRICE = 4000\n' + extra_text)


@pytest.mark.parametrize('extra_text', [
    # dict 別名未知常數鍵不命中已知欄位，放行
    "_d = __dict__\n_d['OTHER'] = 9999\n",
    # 普通 dict（未追蹤為提供者）的 update 放行（subscript 形式
    # 已由既有 ordinary-dict 案例涵蓋，此處補方法形式）
    "_d = {}\n_d.update({'TARGET_PRICE': 9999})\n",
    # dict 提供者讀取（非指派目標）維持既有語意放行：探針顯示
    # __dict__['TARGET_PRICE'] 讀取目前不阻擋、不 raise
    "_x = __dict__['TARGET_PRICE']\n",
])
def test_dict_provider_controls_allowed(tmp_path, extra_text):
    settings = _assert_4b_allowed(
        tmp_path,
        'TARGET_PRICE = 4000\n' + extra_text,
        {'TARGET_PRICE': 4000})
    assert settings.TARGET_PRICE == 4000


@pytest.mark.parametrize('extra_text', [
    "_e = eval\n_e('1 + 1')\n",
    "import builtins as b\nb.eval('1 + 1')\n",
    "from builtins import eval as e\ne('1 + 1')\n",
    "__builtins__['eval']('1 + 1')\n",
    "__builtins__.eval('1 + 1')\n",
    "import builtins\ngetattr(builtins, 'eval')('1 + 1')\n",
])
def test_opaque_callable_alias_forms_opaque_load_and_convert(tmp_path, extra_text):
    # E：不透明 callable 的別名／builtins 別名／__builtins__／
    # getattr 取用形式皆按不透明呼叫處理（load raise 含不透明、
    # convert 拒絕不寫檔）
    _assert_4b_opaque(tmp_path, 'TARGET_PRICE = 4000\n' + extra_text)


def test_opaque_alias_rebound_to_len_allowed(tmp_path):
    # E 正向控制：別名重綁至純讀取 len 後 untrack，傳入已知欄位
    # 放行（自訂 .eval 方法放行已由既有 obj.eval 案例涵蓋）
    settings = _assert_4b_allowed(
        tmp_path,
        "RESOURCE_TYPES = ['EzTravel', 'Ct']\n"
        '_e = len\n_n = _e(RESOURCE_TYPES)\n',
        {'RESOURCE_TYPES': ['EzTravel', 'Ct']})
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


# ---------- Phase 4b 複審修復：條件式重綁／類別快照／參數重綁／
# 非指派綁定 untrack／getattr dict／Tuple 解包／walrus 同表達式 ----------

_RT_LITERAL = "RESOURCE_TYPES = ['EzTravel', 'Ct']\n"
_RT_DEFAULT = ('Ct', 'EzTravel')
_RT_PAYLOAD = {'RESOURCE_TYPES': ['EzTravel', 'Ct']}


@pytest.mark.parametrize('extra_text', [
    # if False 分支重綁不得 untrack 既有欄位別名
    "_r = RESOURCE_TYPES\nif False:\n    _r = ['X']\n_r.append('Y')\n",
    # else 分支重綁同樣僅 may-add
    "_r = RESOURCE_TYPES\nif True:\n    pass\nelse:\n"
    "    _r = ['X']\n_r.append('Y')\n",
    # 條件式 AnnAssign 重綁不得 untrack
    "_r = RESOURCE_TYPES\nif False:\n    _r: list = ['X']\n_r.append('Y')\n",
    # 條件式 walrus 重綁不得 untrack
    "_r = RESOURCE_TYPES\nif False:\n    _x = (_r := ['X'])\n_r.append('Y')\n",
])
def test_conditional_field_rebind_never_untracks_blocked(tmp_path, extra_text):
    # 條件式重綁 MAY-ADD ONLY：分支未執行時別名仍指向欄位清單，
    # 後續 append 就地改寫欄位，load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_conditional_dict_rebind_never_untracks_blocked(tmp_path):
    settings = _assert_4b_blocked(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        '_d = __dict__\nif False:\n    _d = {}\n'
        "_d['TARGET_PRICE'] = 9\n",
        'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


@pytest.mark.parametrize('extra_text', [
    "_e = eval\nif False:\n    _e = len\n_e('1 + 1')\n",
    "_e = eval\nif False:\n    _e: object = len\n_e('1 + 1')\n",
])
def test_conditional_opaque_rebind_never_untracks_opaque(tmp_path, extra_text):
    # 條件式重綁不得 untrack 不透明別名：後續呼叫仍按不透明處理
    # （中性參數指不出欄位，load 以不透明訊息 raise）
    _assert_4b_opaque(tmp_path, 'TARGET_PRICE = 4000\n' + extra_text)


@pytest.mark.parametrize('setup_text', [
    # _m=_m 別名自我指派建立 func 別名後，條件式 _m=len 不得影子化
    "_m = _m\nif False:\n    _m = len\n",
    # 無自我指派時條件式影子化同樣不得成立
    "if False:\n    _m = len\n",
])
def test_conditional_func_shadow_never_untracks_blocked(tmp_path, setup_text):
    # mutating helper 的條件式重綁不得解除本地函式判定
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + "def _m(x):\n    x.append('X')\n"
        + setup_text
        + '_m(RESOURCE_TYPES)\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # 類別本體重綁不得 untrack 模組層別名（快照還原）
    "_r = RESOURCE_TYPES\nclass _C:\n    _r = ['X']\n_r.append('Y')\n",
    # 巢狀類別本體重綁同樣不得污染模組狀態（遞迴快照）
    "_r = RESOURCE_TYPES\nclass _Outer:\n    class _Inner:\n"
    "        _r = ['X']\n_r.append('Y')\n",
])
def test_class_body_rebind_does_not_untrack_module_alias_blocked(
        tmp_path, extra_text):
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_class_body_intra_alias_mutation_blocked(tmp_path):
    # 快照窗口內循序成立：同類別本體 _r 別名後 append 照常阻擋
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + 'class _C:\n    _r = RESOURCE_TYPES\n    _r.append(\'X\')\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_class_only_alias_does_not_leak_to_module_allowed(tmp_path):
    # 僅類別本體建立的別名不得外洩：類別後模組層 _r.append 放行
    settings = _assert_4b_allowed(
        tmp_path,
        _RT_LITERAL
        + 'class _C:\n    _r = RESOURCE_TYPES\n_r.append(\'Y\')\n',
        _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


def test_class_builtins_import_does_not_leak_to_module_allowed(tmp_path):
    # 類別本體 import builtins as _b 不得使模組層 _b 成為 builtins
    # 別名：其後 _b.eval 不按不透明處理
    settings = _assert_4b_allowed(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'class _C:\n    import builtins as _b\n'
        "_b.eval('1 + 1')\n",
        {'TARGET_PRICE': 4000})
    assert settings.TARGET_PRICE == 4000


def test_class_body_builtins_alias_intra_opaque(tmp_path):
    # 快照窗口內 import 別名成立：同類別本體 _b.eval 按不透明處理
    _assert_4b_opaque(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'class _C:\n    import builtins as _b\n    _b.eval(\'1 + 1\')\n')


@pytest.mark.parametrize('extra_text', [
    # 正規化器：參數重綁為新清單後不再是呼叫端物件
    'def _m(x):\n    x = [s.strip() for s in x]\n    return x\n'
    '_m(RESOURCE_TYPES)\n',
    # list(x) 複本：重綁後 append 只改本機複本
    "def _m(x):\n    x = list(x)\n    x.append('Y')\n    return x\n"
    '_m(RESOURCE_TYPES)\n',
    # 僅標註參數、純讀取回傳
    'def _m(x: list):\n    return x\n_m(RESOURCE_TYPES)\n',
    # 帶值 AnnAssign 重綁後 append 只改本機新清單
    "def _m(x):\n    x: list = []\n    x.append('Y')\n_m(RESOURCE_TYPES)\n",
    # 重綁後 AugAssign 只改本機複本（非 caller 物件 __iadd__）
    "def _m(x):\n    x = list(x)\n    x += ['Y']\n_m(RESOURCE_TYPES)\n",
    # 兩分支皆重綁：聯集合併後參數不在 may-alias 集合，append 放行
    "def _m(x, c):\n    if c:\n        x = []\n    else:\n        x = list(x)\n    x.append('Y')\n_m(RESOURCE_TYPES, True)\n",
    # try/finally 的 finally 恆執行重綁：其後 append 只改本機新清單
    "def _m(x):\n    try:\n        pass\n    finally:\n        x = []\n    x.append('Y')\n_m(RESOURCE_TYPES)\n",
])
def test_param_rebind_is_not_mutation_allowed(tmp_path, extra_text):
    settings = _assert_4b_allowed(tmp_path, _RT_LITERAL + extra_text,
                                  _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    # 重綁前已就地改寫呼叫端清單：循序分析照常阻擋
    "def _m(x):\n    x.append('X')\n    x = []\n_m(RESOURCE_TYPES)\n",
    # caller-bound 參數的 AugAssign（list __iadd__）就地改寫
    "def _m(x):\n    x += ['Y']\n_m(RESOURCE_TYPES)\n",
])
def test_param_mutation_before_rebind_blocked(tmp_path, extra_text):
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_global_readonly_helper_allowed(tmp_path):
    # global 宣告但本體不寫入該欄位：不污點化（OPTIONAL 正向控制）
    settings = _assert_4b_allowed(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'def _m():\n    global TARGET_PRICE\n'
        '    return TARGET_PRICE\n_m()\n',
        {'TARGET_PRICE': 4000})
    assert settings.TARGET_PRICE == 4000


def test_helper_direct_mutation_without_global_decl_blocked(tmp_path):
    # 本體直接就地改寫已知欄位不論 global 宣告照常阻擋
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + "def _m():\n    RESOURCE_TYPES.append('X')\n_m()\n",
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('text,payload', [
    # 無條件 def 重綁 untrack 不透明別名：其後呼叫為新本地函式
    (
        'TARGET_PRICE = 4000\n_e = eval\ndef _e():\n    pass\n'
        "_e('1 + 1')\n",
        {'TARGET_PRICE': 4000},
    ),
    # 無條件 class 重綁 untrack 不透明別名
    (
        'TARGET_PRICE = 4000\n_e = eval\nclass _e:\n    pass\n'
        "_e('1 + 1')\n",
        {'TARGET_PRICE': 4000},
    ),
])
def test_nonassign_unconditional_bind_untracks_allowed(tmp_path, text, payload):
    _assert_4b_allowed(tmp_path, text, payload)


@pytest.mark.parametrize('extra_text', [
    # 條件式 def 綁定 may-only：不 untrack，既有不透明別名保留
    "_e = eval\nif False:\n    def _e():\n        pass\n_e('1 + 1')\n",
    # 條件式 for 綁定 may-only：不 untrack，既有不透明別名保留
    "_e = eval\nif False:\n    for _e in [len]:\n        pass\n_e('1 + 1')\n",
])
def test_nonassign_conditional_bind_never_untracks_opaque(tmp_path, extra_text):
    _assert_4b_opaque(tmp_path, 'TARGET_PRICE = 4000\n' + extra_text)


@pytest.mark.parametrize('text', [
    # getattr dict subscript 形：常數已知鍵命中（Assign）
    "import sys\nTARGET_PRICE = 4000\n"
    "getattr(sys, '__dict__')['TARGET_PRICE'] = 9\n",
    # AugAssign 形同樣命中
    "import sys\nTARGET_PRICE = 4000\n"
    "getattr(sys, '__dict__')['TARGET_PRICE'] += 1\n",
    # Delete 目標形同樣命中
    "import sys\nTARGET_PRICE = 4000\n"
    "del getattr(sys, '__dict__')['TARGET_PRICE']\n",
    # builtins.getattr 屬性形同樣命中
    "import builtins\nTARGET_PRICE = 4000\n"
    "builtins.getattr(builtins, '__dict__')['TARGET_PRICE'] = 9\n",
])
def test_getattr_dict_subscript_blocked(tmp_path, text):
    settings = _assert_4b_blocked(tmp_path, text, 'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


def test_getattr_dict_nonconstant_key_opaque(tmp_path):
    # getattr dict 的非 Const 鍵指派指不出欄位，按不透明 fail-closed
    _assert_4b_opaque(
        tmp_path,
        'import sys\nTARGET_PRICE = 4000\n'
        "_k = 'TARGET_PRICE'\n"
        "getattr(sys, '__dict__')[_k] = 9\n")


@pytest.mark.parametrize('extra_text', [
    # 別名右值為 Attribute 形的模組 dict 提供者，後續 subscript 改寫
    "import sys\n_d = sys.__dict__\n_d['TARGET_PRICE'] = 9\n",
    # 同上經 update 方法改寫已知鍵
    "import sys\n_d = sys.__dict__\n_d.update({'TARGET_PRICE': 9})\n",
    # 別名右值為 getattr 取用形，後續 subscript 改寫
    "import sys\n_d = getattr(sys, '__dict__')\n_d['TARGET_PRICE'] = 9\n",
    # 條件式建立別名（may-add）：後續改寫仍命中
    "import sys\nif False:\n    _d = sys.__dict__\n_d['TARGET_PRICE'] = 9\n",
])
def test_alias_rhs_dict_provider_mutation_blocked(tmp_path, extra_text):
    # B1：_d = sys.__dict__／getattr(sys, '__dict__') 右值形態的 dict
    # 別名追蹤（條件式建立亦 may-add），load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, 'TARGET_PRICE = 4000\n' + extra_text, 'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


@pytest.mark.parametrize('extra_text', [
    # 別名右值為 builtins 屬性形的不透明 callable
    "import builtins\n_e = builtins.eval\n_e('1+1')\n",
    # 別名右值為 builtins.__dict__ subscript 取用形
    "import builtins\n_e = builtins.__dict__['eval']\n_e('1+1')\n",
    # 別名右值為 getattr 取用形
    "import builtins\n_e = getattr(builtins, 'eval')\n_e('1+1')\n",
    # 條件式建立不透明別名（may-add）：後續呼叫仍按不透明處理
    "import builtins\nif False:\n    _e = builtins.eval\n_e('1+1')\n",
])
def test_alias_rhs_opaque_callable_forms_opaque(tmp_path, extra_text):
    # B1：不透明別名右值形態（Attribute／Subscript／getattr，含條件式
    # 建立）後續呼叫皆按不透明呼叫處理（load raise、convert 拒絕）
    _assert_4b_opaque(tmp_path, 'TARGET_PRICE = 4000\n' + extra_text)


@pytest.mark.parametrize('extra_text', [
    # dict 提供者屬性 receiver 直接 update 已知鍵
    "import sys\nsys.__dict__.update({'TARGET_PRICE': 9})\n",
    # 任意物件 __dict__ 屬性 receiver 的 subscript 已知鍵改寫
    "_holder.__dict__['TARGET_PRICE'] = 9\n",
])
def test_dict_attribute_receiver_mutation_blocked(tmp_path, extra_text):
    # B2：receiver 為 __dict__ 屬性鏈的 dict 提供者改寫（方法／下標）
    # 命中已知欄位，load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, 'TARGET_PRICE = 4000\n' + extra_text, 'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


@pytest.mark.parametrize('text,field_name', [
    # 等長 Tuple 解包逐對追蹤：欄位別名元素命中
    (
        _RT_LITERAL + "_r, _x = RESOURCE_TYPES, 1\n_r.append('X')\n",
        'RESOURCE_TYPES',
    ),
    # dict 提供者解包元素命中
    (
        'TARGET_PRICE = 4000\n_d, _x = __dict__, 1\n'
        "_d['TARGET_PRICE'] = 9\n",
        'TARGET_PRICE',
    ),
    # 巢狀 Tuple 解包遞迴逐對追蹤
    (
        _RT_LITERAL + '(_r, _x), _y = (RESOURCE_TYPES, 1), 2\n'
        "_r.append('X')\n",
        'RESOURCE_TYPES',
    ),
    # 條件式解包不得 untrack 既有欄位別名（may-add only）
    (
        _RT_LITERAL
        + "_r = RESOURCE_TYPES\nif False:\n    _r, _x = ['X'], 1\n"
        + "_r.append('Y')\n",
        'RESOURCE_TYPES',
    ),
])
def test_tuple_unpack_alias_creation_blocked(tmp_path, text, field_name):
    settings = _assert_4b_blocked(tmp_path, text, field_name)
    if field_name == 'RESOURCE_TYPES':
        assert settings.RESOURCE_TYPES == _RT_DEFAULT
    else:
        assert settings.TARGET_PRICE is None


@pytest.mark.parametrize('extra_text', [
    "_e, _x = eval, 1\n_e('1 + 1')\n",
    "_b, _x = builtins, 1\n_b.eval('1 + 1')\n",
])
def test_tuple_unpack_opaque_creation_opaque(tmp_path, extra_text):
    _assert_4b_opaque(tmp_path, 'TARGET_PRICE = 4000\n' + extra_text)


def test_tuple_unpack_starred_fallback_untracks_allowed(tmp_path):
    # Starred 解包逐對追蹤：prefix _r='X' 自字面量元素 untrack、
    # Starred 目標無條件 untrack，其後 append 只在新清單上放行
    settings = _assert_4b_allowed(
        tmp_path,
        _RT_LITERAL
        + "_r = RESOURCE_TYPES\n_r, *_x = ['X']\n_r.append('Y')\n",
        _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    # walrus receiver 值層為已知欄位：同表達式 append 命中
    "(_r := RESOURCE_TYPES).append('X')\n",
    # walrus receiver 後的 subscript 指派命中
    "(_r := RESOURCE_TYPES)[0] = 'X'\n",
    # 未綁定形式首參為 walrus 值層欄位命中
    "list.append((_r := RESOURCE_TYPES), 'X')\n",
])
def test_walrus_same_expression_field_blocked(tmp_path, extra_text):
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_walrus_same_expression_local_func_blocked(tmp_path):
    # walrus 函式位置值層為 mutating 本地函式：呼叫污點命中
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + "def _m(x):\n    x.append('X')\n(_h := _m)(RESOURCE_TYPES)\n",
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # walrus 函式位置值層為裸 eval：中性參數按不透明未解析 raise
    "(_e := eval)('1 + 1')\n",
    # walrus receiver 值層為 builtins：屬性不透明呼叫命中
    "(_b := builtins).eval('1 + 1')\n",
])
def test_walrus_same_expression_opaque(tmp_path, extra_text):
    _assert_4b_opaque(tmp_path, 'TARGET_PRICE = 4000\n' + extra_text)


def test_walrus_opaque_field_string_implicated_blocked(tmp_path):
    # 參數常數字串指出已知欄位時走 implicated 阻擋（與裸名
    # eval('TARGET_PRICE=9') 既有語意一致）：該欄位跳過並拒絕遷移
    settings = _assert_4b_blocked(
        tmp_path,
        "TARGET_PRICE = 4000\n(_e := eval)('TARGET_PRICE=9')\n",
        'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


# ---------- Phase 4b 二輪複審修復：helper 路徑合併／模組 for／with
# may-bind／def 標頭求值順序／條件式 shadow／Tuple Starred 對齊／
# helper global 捕獲綁定 ----------

@pytest.mark.parametrize('extra_text', [
    # if False 重綁不發生：caller_bound 經聯集合併保留
    "def _m(x):\n    if False:\n        x = list(x)\n    x.append('X')\n"
    '_m(RESOURCE_TYPES)\n',
    # else 分支 append：c=False 的執行期路徑改寫呼叫端清單
    # （阻擋為語法判定，不論實際分支）
    "def _m(x, c):\n    if c:\n        x = []\n    else:\n"
    "        x.append('X')\n_m(RESOURCE_TYPES, False)\n",
    # for 空迭代本體重綁不發生（零次迭代路徑）
    "def _m(x):\n    for _i in []:\n        x = []\n    x.append('X')\n"
    '_m(RESOURCE_TYPES)\n',
    # while False 本體重綁不發生
    "def _m(x):\n    while False:\n        x = []\n    x.append('X')\n"
    '_m(RESOURCE_TYPES)\n',
    # try 右值求值 raise：重綁未完成，x 仍為呼叫端物件
    "def _m(x):\n    try:\n        x = [1][5]\n    except Exception:\n"
    "        pass\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # walrus 於空 comprehension 迭代中未執行（執行期驗證 x 不變）
    "def _m(x):\n    _y = [(x := []) for _i in []]\n    x.append('X')\n"
    '_m(RESOURCE_TYPES)\n',
    # match 無案例命中時重綁未發生
    "def _m(x):\n    match 1:\n        case 2:\n            x = []\n"
    "    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # identity 重綁 x = x 不離開 caller_bound
    "def _m(x):\n    x = x\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
])
def test_helper_conditional_rebind_path_merge_blocked(tmp_path, extra_text):
    # 路徑敏感 may-alias：條件重綁僅於該路徑離開集合，合併聯集
    # 保留，後續 append 以 may-alias 參數計入改寫
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # 既有允許案例翻轉：for 為 may-bind，_e 保留 eval 不透明別名
    # （[len] 亦然：迭代元素不保證綁定發生），後續呼叫按不透明
    "_e = eval\nfor _e in [len]:\n    pass\n_e('1 + 1')\n",
    "_e = eval\nfor _e in []:\n    pass\n_e('1 + 1')\n",
])
def test_for_target_never_untracks_opaque_alias_opaque(tmp_path, extra_text):
    _assert_4b_opaque(tmp_path, 'TARGET_PRICE = 4000\n' + extra_text)


@pytest.mark.parametrize('extra_text', [
    # 零次迭代不綁：既有欄位別名保留，其後 append 改寫欄位清單
    "_r = RESOURCE_TYPES\nfor _r in []:\n    pass\n_r.append('X')\n",
    # 字面量 iter 元素為欄位本身：目標別名 may-add 欄位
    "for _r in [RESOURCE_TYPES]:\n    _r.append('X')\n",
    # 迴圈後目標保留末元素別名，同樣命中
    "for _r in [RESOURCE_TYPES]:\n    pass\n_r.append('X')\n",
])
def test_for_target_field_alias_blocked(tmp_path, extra_text):
    # for 目標絕不 untrack；字面量元素含已知／別名名時 may-add
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # 既有允許案例翻轉：with 為 may-bind，不得影子化 mutator 名，
    # 其後呼叫仍視為原輔助函式（open 僅語法層，不執行原檔）
    "def _m(x):\n    x.append('X')\n"
    "with open('irrelevant') as _m:\n    pass\n_m(RESOURCE_TYPES)\n",
    # context 子樹含欄位名：optional_var may-add 欄位別名
    # （nullcontext 未匯入、僅語法層，本載入器不執行原檔）
    "with nullcontext(RESOURCE_TYPES) as _r:\n    _r.append('X')\n",
    # with 結束後名稱仍綁定 context 值，別名保留命中
    "with nullcontext(RESOURCE_TYPES) as _r:\n    pass\n_r.append('X')\n",
])
def test_with_target_never_untracks_blocked(tmp_path, extra_text):
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_def_default_evaluated_before_name_rebind_opaque(tmp_path):
    # defaults 於名稱綁定前求值：_e 仍為 eval 別名，按不透明處理
    _assert_4b_opaque(
        tmp_path,
        "TARGET_PRICE = 4000\n_e = eval\n"
        "def _e(x=_e('1 + 1')):\n    pass\n")


def test_def_default_alias_call_before_name_rebind_blocked(tmp_path):
    # _h 為 mutator 別名，def 標頭 default 呼叫以綁定前別名判定
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + "def _m(x):\n    x.append('X')\n_h = _m\n"
        + 'def _h(y=_h(RESOURCE_TYPES)):\n    pass\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_class_base_evaluated_before_name_rebind_opaque(tmp_path):
    # class bases 於名稱綁定前求值：_e 仍為 eval 別名，按不透明
    _assert_4b_opaque(
        tmp_path,
        "TARGET_PRICE = 4000\n_e = eval\nclass _e(_e('1 + 1')):\n    pass\n")


def test_class_base_alias_call_before_name_rebind_blocked(tmp_path):
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + "def _m(x):\n    x.append('X')\n_h = _m\n"
        + 'class _h(_h(RESOURCE_TYPES)):\n    pass\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_conditional_class_never_shadows_local_func_blocked(tmp_path):
    # 條件式 class may-only：未執行時 _m 仍為 mutator 本地函式
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + "def _m(x):\n    x.append('X')\n"
        + 'if False:\n    class _m:\n        pass\n'
        + '_m(RESOURCE_TYPES)\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.skipif(
    sys.version_info < (3, 12), reason='type statement requires Python 3.12+')
def test_conditional_typealias_never_shadows_local_func_blocked(tmp_path):
    # 條件式 type may-only：未執行時 _m 仍為 mutator 本地函式
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + "def _m(x):\n    x.append('X')\n"
        + 'if False:\n    type _m = int\n'
        + '_m(RESOURCE_TYPES)\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_conditional_def_never_unshadows_allowed(tmp_path):
    # _m(len) 已影子化：條件式 def 未執行不得解除影子，後續呼叫
    # 為 len 純讀取放行（def 影子解除同屬 may-only）
    _assert_4b_allowed(
        tmp_path,
        _RT_LITERAL
        + "def _m(x):\n    x.append('X')\n_m = len\n"
        + 'if False:\n    def _m(x):\n        return len(x)\n'
        + '_n = _m(RESOURCE_TYPES)\n',
        _RT_PAYLOAD)


@pytest.mark.parametrize('extra_text', [
    # Starred 解包 prefix 逐對追蹤：_r 取得欄位元素
    "_r, *_x = RESOURCE_TYPES, 1\n_r.append('X')\n",
    # suffix 自右對齊逐對追蹤：_r 取得欄位元素
    "_a, *_b, _r = 1, 2, RESOURCE_TYPES\n_r.append('X')\n",
    # arity 不符絕不 untrack：執行期 TypeError 無法 unpack int，
    # _r 保留既有欄位別名（執行期驗證）
    "_r = RESOURCE_TYPES\n_r, _x = 1\n_r.append('X')\n",
    # 右值過短絕不 untrack：執行期 ValueError，_r 保留別名
    "_r = RESOURCE_TYPES\n_r, *_x = []\n_r.append('X')\n",
    # 非字面量右值長度未知：絕不 untrack，保留既有別名
    "_r = RESOURCE_TYPES\n_r, _x = _t\n_r.append('X')\n",
])
def test_tuple_starred_pairwise_and_mismatch_retain_blocked(
        tmp_path, extra_text):
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # for 目標為 global 已知欄位：may-write 污點化
    "def _m():\n    global TARGET_PRICE\n"
    '    for TARGET_PRICE in [9]:\n        pass\n_m()\n',
    # with optional_var 為 global 已知欄位（nullcontext 僅語法層）
    "def _m():\n    global TARGET_PRICE\n"
    '    with nullcontext(9) as TARGET_PRICE:\n        pass\n_m()\n',
    # except 綁定名為 global 已知欄位
    "def _m():\n    global TARGET_PRICE\n    try:\n        pass\n"
    '    except Exception as TARGET_PRICE:\n        pass\n_m()\n',
    # match 捕獲名為 global 已知欄位
    "def _m():\n    global TARGET_PRICE\n    match 9:\n"
    '        case TARGET_PRICE:\n            pass\n_m()\n',
])
def test_helper_global_capture_bind_blocked(tmp_path, extra_text):
    settings = _assert_4b_blocked(
        tmp_path, 'TARGET_PRICE = 4000\n' + extra_text, 'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


# ---------- Phase 4b 三輪複審修復：identity 表達式保留 caller_bound／
# 右值 Starred 字面量展開解包／helper global def・import 綁定 ----------

@pytest.mark.parametrize('extra_text', [
    # BoolOp 左運算元為參數本身：非空清單 truthy 時結果即呼叫端物件
    "def _m(x):\n    x = x or []\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # BoolOp 右運算元為參數本身：[] falsy 時結果即呼叫端物件
    "def _m(x):\n    x = [] or x\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # IfExp body 分支為參數本身
    "def _m(x, c):\n    x = x if c else []\n    x.append('X')\n"
    '_m(RESOURCE_TYPES, True)\n',
    # IfExp orelse 分支為參數本身
    "def _m(x, c):\n    x = [] if c else x\n    x.append('X')\n"
    '_m(RESOURCE_TYPES, False)\n',
    # Subscript 常數索引取字面量容器內的參數元素
    "def _m(x):\n    x = [x][0]\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # Subscript 負 const 索引同上
    "def _m(x):\n    x = [x][-1]\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # Subscript 常數鍵取 dict 字面量中參數值本身
    "def _m(x):\n    x = {'a': x}['a']\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # **inner dict 展開後 const 鍵相符：索引選中 inner 中參數值本身
    "def _m(x):\n    x = {**{'a': x}}['a']\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # Subscript 非 const 索引可能選中參數元素（執行期 i=0）
    "def _m(x, i):\n    x = [x][i]\n    x.append('X')\n_m(RESOURCE_TYPES, 0)\n",
    # Subscript 非 const 鍵可能命中參數值（執行期 k='a'）
    "def _m(x, k):\n    x = {'a': x}[k]\n    x.append('X')\n_m(RESOURCE_TYPES, 'a')\n",
])
def test_helper_identity_expression_retains_caller_bound_blocked(
        tmp_path, extra_text):
    # 右值可能求值為參數物件本身時保留 caller_bound：其後 append
    # 就地改寫呼叫端清單，load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # [*x] 為新清單（元素複製），非參數物件本身
    "def _m(x):\n    x = [*x]\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
    # x[0] 為參數的元素而非參數物件本身（value 非字面量容器）
    "def _m(x):\n    x = x[0]\n    x.append('Y')\n_m(RESOURCE_TYPES)\n",
    # dict const 鍵不相符：執行期 KeyError 先於 append、呼叫端
    # 未被改寫（已運行驗證），掃描層亦非 identity 重綁，放行
    "def _m(x):\n    x = {'a': x}['b']\n    x.append('X')\n_m(RESOURCE_TYPES)\n",
])
def test_helper_nonidentity_rebind_allowed(tmp_path, extra_text):
    settings = _assert_4b_allowed(
        tmp_path, _RT_LITERAL + extra_text, _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    # 右值 Starred 字面量前綴展開：_r 取得欄位元素本身
    "_r, _x = (*[RESOURCE_TYPES], 1)\n_r.append('X')\n",
    # 右值 Starred 字面量後綴展開：_x 取得欄位元素本身
    "_r, _x = (1, *[RESOURCE_TYPES])\n_x.append('X')\n",
    # 多個 Starred 字面量 operand 同時展開
    "_r, _x, _y = (*[RESOURCE_TYPES], *[1], 2)\n_r.append('X')\n",
    # 巢狀目標遞迴展開
    "(_r, _x), _y = (*[RESOURCE_TYPES], 1), 2\n_r.append('X')\n",
    # 展開後合成 Tuple 供左值 Starred 對齊邏輯：prefix _r 取得欄位
    "_r, *_x = (*[RESOURCE_TYPES], 1, 2)\n_r.append('X')\n",
    # 深度 2 Starred 字面量 operand 巢狀展開：_r 取得欄位本身
    "_r, _x = (*[*[RESOURCE_TYPES]], 1)\n_r.append('X')\n",
])
def test_rhs_starred_literal_unpack_blocked(tmp_path, extra_text):
    # Starred operand 為 Tuple/List 字面量時展開逐對追蹤：欄位元素
    # 成為目標別名，其後 append 就地改寫欄位清單
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # Starred operand 為裸名（非字面量）：retain-only 回退，_r 綁
    # 欄位首元素字串，目標先前未追蹤、不建立別名，放行
    "_r, _x = [*RESOURCE_TYPES]\n",
    # 同上且其後 append：_r 未追蹤為別名，語法層放行
    "_r, _x = [*RESOURCE_TYPES]\n_r.append('X')\n",
])
def test_rhs_starred_bare_name_unpack_allowed(tmp_path, extra_text):
    settings = _assert_4b_allowed(
        tmp_path, _RT_LITERAL + extra_text, _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    # 字面量與裸名 Starred 混合 prefix：_r 取得欄位元素本身
    "bare = ['z']\n_r, _x, _y = (*[RESOURCE_TYPES], *bare, 1)\n"
    "_r.append('X')\n",
    # 字面量與裸名 Starred 混合 suffix：_x 取得欄位元素本身
    "bare = ['z']\n_r, _x = (*bare, *[RESOURCE_TYPES])\n"
    "_x.append('X')\n",
    # 左值 Starred 混合：prefix _r 取得欄位元素本身
    "bare = ['z']\n_r, *_rest = (*[RESOURCE_TYPES], *bare, 1)\n"
    "_r.append('X')\n",
])
def test_rhs_starred_mixed_literal_bare_unpack_blocked(
        tmp_path, extra_text):
    # 非字面量 Starred operand 保留為標記、字面量照常展開，標記
    # 外 definite prefix/suffix 靜態確定的綁定仍建立欄位別名
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # global 已知欄位被 def 名稱重綁
    "def _m():\n    global TARGET_PRICE\n"
    '    def TARGET_PRICE():\n        pass\n_m()\n',
    # global 已知欄位被 async def 名稱重綁
    "def _m():\n    global TARGET_PRICE\n"
    '    async def TARGET_PRICE():\n        pass\n_m()\n',
    # global 已知欄位被 class 名稱重綁
    "def _m():\n    global TARGET_PRICE\n"
    '    class TARGET_PRICE:\n        pass\n_m()\n',
    # global 已知欄位被 import asname 重綁
    "def _m():\n    global TARGET_PRICE\n"
    '    import os as TARGET_PRICE\n_m()\n',
    # global 已知欄位被 ImportFrom asname 重綁
    "def _m():\n    global TARGET_PRICE\n"
    '    from os import path as TARGET_PRICE\n_m()\n',
])
def test_helper_global_def_import_bind_blocked(tmp_path, extra_text):
    # global 宣告已知欄位經 def／class／import 名稱綁定即屬寫入，
    # helper 被呼叫時污點化：load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, 'TARGET_PRICE = 4000\n' + extra_text, 'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


def test_helper_local_def_without_global_allowed(tmp_path):
    # 無 global 宣告的同名 def 僅屬區域命名空間，不污點化欄位
    settings = _assert_4b_allowed(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'def _m():\n'
        '    def TARGET_PRICE():\n'
        '        pass\n_m()\n',
        {'TARGET_PRICE': 4000})
    assert settings.TARGET_PRICE == 4000


# ---------- Phase 5: FS／convert 邊界與暫存清理釘選 ----------

def test_config_py_directory_rejected(tmp_path):
    (tmp_path / 'config.py').mkdir()
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 無法讀取'


@pytest.mark.parametrize('name,kind', [
    ('config.json', 'config.json'),
    ('config.py', 'config.py'),
])
def test_non_utf8_config_bytes_rejected(tmp_path, name, kind):
    (tmp_path / name).write_bytes(b'\xff\xfe{}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == f'{kind} 無法讀取'


def test_config_json_symlink_loop_rejected(tmp_path):
    link = tmp_path / 'config.json'
    os.symlink(link, link)
    assert link.is_symlink()
    assert not link.exists()
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 無法讀取'


def test_empty_config_json_parse_position(tmp_path):
    _write(tmp_path, 'config.json', '')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 解析失敗（行 1、欄 1）'


def test_empty_config_py_loads_all_defaults(tmp_path):
    _write(tmp_path, 'config.py', '')
    settings = load_settings(tmp_path)
    assert settings.source == 'py'
    assert settings.skipped_fields == ()
    assert settings.TARGET_PRICE is None
    assert settings.START_DATE is None
    assert settings.END_DATE is None
    assert settings.FROM_CITY == 'SPK'
    assert settings.TO_CITY == 'TPE'
    assert settings.SCHEDULE_INTERVAL_MINUTES == 60
    assert settings.RESOURCE_TYPES == ('Ct', 'EzTravel')
    assert settings.REQUEST_DELAY_SECONDS == 0.7


@pytest.mark.skipif(
    sys.platform == 'win32'
    or (hasattr(os, 'geteuid') and os.geteuid() == 0),
    reason='non-root POSIX only (root/win32 can still read mode 000)')
def test_permission_000_config_json_unreadable(tmp_path):
    path = _write_json(tmp_path, {'TARGET_PRICE': 4000})
    os.chmod(path, 0o000)
    try:
        with pytest.raises(SettingsError) as excinfo:
            load_settings(tmp_path)
    finally:
        os.chmod(path, 0o600)
    assert str(excinfo.value) == 'config.json 無法讀取'


def _tmp_leftovers(directory):
    return [p.name for p in directory.iterdir() if p.name.endswith('.tmp')]


def test_convert_dst_is_directory_force_fails_without_temp(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'
    dst.mkdir()
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst, force=True)
    assert str(excinfo.value) == '寫入目標 JSON 失敗'
    assert dst.is_dir()
    assert _tmp_leftovers(tmp_path) == []


def test_convert_dst_broken_symlink_without_force_refused(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'
    os.symlink(tmp_path / 'missing-target.json', dst)
    assert dst.is_symlink() and not dst.exists()
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert str(excinfo.value).startswith('目標檔案已存在')
    # 斷鏈 symlink 本身不被改動、不留暫存檔
    assert dst.is_symlink() and not dst.exists()
    assert _tmp_leftovers(tmp_path) == []


def test_convert_dst_symlink_to_file_force_replaces_link_itself(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    real = _write(tmp_path, 'real-config.json', 'REAL-BYTES')
    dst = tmp_path / 'config.json'
    os.symlink(real, dst)
    convert_config_py_to_json(src, dst, force=True)
    # os.replace 換名替換 symlink 本人，而非跟隨寫入其目標
    assert not dst.is_symlink()
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}
    assert real.read_text(encoding='utf-8') == 'REAL-BYTES'


def test_convert_src_is_directory_refused(tmp_path):
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(tmp_path, tmp_path / 'config.json')
    assert str(excinfo.value) == '來源 config.py 不存在或不是檔案'


def test_convert_dst_parent_is_regular_file_refused(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    parent_file = _write(tmp_path, 'a-regular-file', 'x')
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, parent_file / 'config.json')
    assert str(excinfo.value) == '目標目錄不存在'


def test_convert_same_file_via_symlink_alias_and_dotdot_refused(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    alias = tmp_path / 'alias.py'
    os.symlink(src, alias)
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, alias, force=True)
    assert str(excinfo.value) == '來源與目標為同一檔案，拒絕遷移'
    subdir = tmp_path / 'sub'
    subdir.mkdir()
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, subdir / '..' / 'config.py', force=True)
    assert str(excinfo.value) == '來源與目標為同一檔案，拒絕遷移'
    assert src.read_text(encoding='utf-8') == 'TARGET_PRICE = 4000\n'


def test_convert_src_symlink_to_file_converts(tmp_path):
    real = _write(tmp_path, 'real-config.py', 'TARGET_PRICE = 4000\n')
    alias = tmp_path / 'config.py'
    os.symlink(real, alias)
    dst = tmp_path / 'config.json'
    result = convert_config_py_to_json(alias, dst)
    assert result == dst
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}
    assert real.read_text(encoding='utf-8') == 'TARGET_PRICE = 4000\n'


def test_convert_force_creates_no_backup_file(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = _write(tmp_path, 'config.json', '{"TARGET_PRICE": 9999}\n')
    before = {p.name for p in tmp_path.iterdir()}
    convert_config_py_to_json(src, dst, force=True)
    after = {p.name for p in tmp_path.iterdir()}
    # force 僅就地換名：不多出備份檔（含 .tmp／.bak 等暫存與備份名）
    assert after == before
    assert json.loads(dst.read_text(encoding='utf-8')) == {'TARGET_PRICE': 4000}


@pytest.mark.skipif(
    sys.platform == 'win32' or not hasattr(os, 'fchmod'),
    reason='POSIX with os.fchmod only')
def test_convert_fchmod_failure_cleans_temp_and_writes_nothing(
        tmp_path, monkeypatch):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'

    def _boom_fchmod(fd, mode):
        raise OSError('simulated fchmod failure')

    monkeypatch.setattr(os, 'fchmod', _boom_fchmod)
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert str(excinfo.value) == '寫入目標 JSON 失敗'
    assert not dst.exists()
    assert _tmp_leftovers(tmp_path) == []


def test_convert_replace_failure_force_cleans_temp_and_preserves_dst(
        tmp_path, monkeypatch):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = _write(tmp_path, 'config.json', '{"TARGET_PRICE": 9999}\n')

    def _boom_replace(source, target):
        raise OSError('simulated replace failure')

    monkeypatch.setattr(os, 'replace', _boom_replace)
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst, force=True)
    assert str(excinfo.value) == '寫入目標 JSON 失敗'
    assert dst.read_text(encoding='utf-8') == '{"TARGET_PRICE": 9999}\n'
    assert _tmp_leftovers(tmp_path) == []


def test_convert_link_file_exists_cleans_temp(tmp_path, monkeypatch):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    dst = tmp_path / 'config.json'

    def _boom_link(source, target):
        raise FileExistsError('simulated link race')

    monkeypatch.setattr(os, 'link', _boom_link)
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert str(excinfo.value) == (
        '目標檔案已存在，拒絕覆寫（需要覆寫請傳 force=True）')
    assert not dst.exists()
    assert _tmp_leftovers(tmp_path) == []


# ---------- Phase 5: Settings 數值／字串分支釘選 ----------

def test_schedule_negative_floats_fail_at_distinct_checks():
    # -1.0 為整數值、卡在 >= 1 下界；-0.5 非整數值、卡在 int 型別檢查
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', SCHEDULE_INTERVAL_MINUTES=-1.0)
    assert str(excinfo.value) == (
        'SCHEDULE_INTERVAL_MINUTES 型別錯誤：期望 >= 1 的 int')
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', SCHEDULE_INTERVAL_MINUTES=-0.5)
    assert str(excinfo.value) == (
        'SCHEDULE_INTERVAL_MINUTES 型別錯誤：期望 int')


def test_request_delay_negative_zero_accepted_sign_preserved():
    # 釘選現況：-0.0 < 0 為 False 故接受，且 float() 保留負號
    settings = Settings(source='json', REQUEST_DELAY_SECONDS=-0.0)
    assert settings.REQUEST_DELAY_SECONDS == 0.0
    assert isinstance(settings.REQUEST_DELAY_SECONDS, float)
    assert math.copysign(1.0, settings.REQUEST_DELAY_SECONDS) == -1.0


_STRING_FIELDS_11 = (
    'LINE_CHANNEL_ACCESS_TOKEN', 'LINE_USER_ID', 'GMAIL_USER',
    'GMAIL_PASSWORD', 'TO_EMAIL', 'START_DATE', 'END_DATE',
    'FROM_CITY', 'TO_CITY', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
)


@pytest.mark.parametrize('field_name', _STRING_FIELDS_11)
def test_all_string_fields_reject_non_str(tmp_path, field_name):
    assert len(_STRING_FIELDS_11) == 11
    _write_json(tmp_path, {field_name: 12345})
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert field_name in str(excinfo.value)
    assert 'str' in str(excinfo.value)


def test_secret_string_field_rejects_lone_surrogate(tmp_path):
    _write(tmp_path, 'config.json',
           '{"LINE_CHANNEL_ACCESS_TOKEN": "x\\ud800"}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert 'LINE_CHANNEL_ACCESS_TOKEN' in str(excinfo.value)
    assert '\ud800' not in str(excinfo.value)


def test_resource_types_empty_list_loads_as_empty_tuple(tmp_path):
    # 釘選與舊版寬鬆語意的分歧：載入器接受 [] 並正規化為 ()，不退回預設；
    # W8 接線的橋接層必須把 () 視為未設定而套用預設（記錄分歧，非背書）
    _write_json(tmp_path, {'RESOURCE_TYPES': []})
    settings = load_settings(tmp_path)
    assert settings.RESOURCE_TYPES == ()
    assert isinstance(settings.RESOURCE_TYPES, tuple)


# ---------- Phase 5: Settings 物件相等／雜湊／預設釘選 ----------

def test_settings_hash_equality_and_source_difference():
    json_a = Settings(source='json', TARGET_PRICE=4000)
    json_b = Settings(source='json', TARGET_PRICE=4000)
    py_same = Settings(source='py', TARGET_PRICE=4000)
    assert json_a == json_b
    assert hash(json_a) == hash(json_b)
    assert len({json_a, json_b}) == 1
    # source 參與相等／雜湊：值全同但來源不同仍不相等
    assert json_a != py_same
    assert len({json_a, json_b, py_same}) == 2


def test_settings_skipped_fields_list_input_coerced_and_deduped():
    settings = Settings(
        source='py',
        skipped_fields=['TARGET_PRICE', 'TARGET_PRICE', 'FROM_CITY'])
    assert settings.skipped_fields == ('TARGET_PRICE', 'FROM_CITY')
    assert isinstance(settings.skipped_fields, tuple)


@pytest.mark.parametrize('bad_skipped', ['TARGET_PRICE', None])
def test_settings_skipped_fields_str_and_none_rejected(bad_skipped):
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='py', skipped_fields=bad_skipped)
    assert str(excinfo.value) == 'skipped_fields 必須為已知欄位名 tuple'


def test_settings_defaults_match_documented_values():
    # 漂移守衛：與 Settings docstring 記載的逐欄位預設對照，新增欄位或
    # 改預設時本測試會先紅（須同步更新記載與本表）
    expected = {
        'LINE_CHANNEL_ACCESS_TOKEN': '',
        'LINE_USER_ID': '',
        'GMAIL_USER': '',
        'GMAIL_PASSWORD': '',
        'TO_EMAIL': '',
        'TARGET_PRICE': None,
        'START_DATE': None,
        'END_DATE': None,
        'FROM_CITY': 'SPK',
        'TO_CITY': 'TPE',
        'SCHEDULE_INTERVAL_MINUTES': 60,
        'SCHEDULE_JITTER_ENABLED': False,
        'SCHEDULE_JITTER_RATIO': 0.025,
        'SCHEDULE_JITTER_MAX_SECONDS': 120,
        'RESOURCE_TYPES': ('Ct', 'EzTravel'),
        'REQUEST_DELAY_SECONDS': 0.7,
        'REQUEST_JITTER_ENABLED': False,
        'REQUEST_DELAY_MIN_SECONDS': 0.7,
        'REQUEST_DELAY_MAX_SECONDS': 1.2,
        'TELEGRAM_BOT_TOKEN': '',
        'TELEGRAM_CHAT_ID': '',
    }
    assert set(expected) == set(SETTINGS_FIELDS)
    assert settings_loader._DEFAULTS == expected
    settings = Settings(source='json')
    for field_name in SETTINGS_FIELDS:
        assert getattr(settings, field_name) == expected[field_name]


# ---------- Phase 5: JSON 邊界與 directory=None ----------

def test_json_nested_duplicate_key_rejected(tmp_path):
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": {"a": 1, "a": 2}}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 含重複鍵'


def test_json_valid_surrogate_pair_emoji_loads(tmp_path):
    # 合法 surrogate pair 解碼為單一 emoji 碼點，非 lone surrogate，須接受
    _write(tmp_path, 'config.json', '{"FROM_CITY": "\\ud83d\\ude00"}')
    settings = load_settings(tmp_path)
    assert settings.FROM_CITY == '\U0001F600'


def test_load_settings_none_directory_uses_module_file_dir(
        tmp_path, monkeypatch):
    # directory=None 以本模組 __file__ 所在目錄為設定目錄；以 monkeypatch
    # 將 __file__ 指向 tmp_path 內的假模組路徑，驗證 Path(__file__)
    # .resolve().parent 語意（假模組檔須存在，使 resolve 結果確定）
    _write_json(tmp_path, {'TARGET_PRICE': 4242})
    fake_module = tmp_path / 'settings_loader.py'
    fake_module.write_text('# fake module path\n', encoding='utf-8')
    monkeypatch.setattr(settings_loader, '__file__', str(fake_module))
    assert load_settings(None).TARGET_PRICE == 4242
    assert load_settings().TARGET_PRICE == 4242


# ---------- Phase 5: AST 釘選（AugAssign／TryStar／match 類別捕獲等） ----------

def test_plain_name_augassign_load_skipped_and_convert_rejected(tmp_path):
    # 純 Name 目標的 AugAssign（非 Subscript／Attribute 形）：萃取記跳過、
    # load 退回預設並回報、convert 拒絕不寫檔
    settings = _assert_4b_blocked(
        tmp_path, 'TARGET_PRICE = 4000\nTARGET_PRICE += 1\n', 'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


@pytest.mark.skipif(sys.version_info < (3, 11), reason='except* requires 3.11+')
def test_trystar_body_assignment_blocked(tmp_path):
    settings = _assert_4b_blocked(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'try:\n'
        '    pass\n'
        'except* ValueError:\n'
        '    TARGET_PRICE = 9\n',
        'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


def test_match_class_pattern_capture_blocked(tmp_path):
    # class pattern 的鍵值捕獲（case C(x=FIELD)）綁定模組層已知欄位：
    # 語法上合法的 match，掃描層以 MatchAs 捕獲名阻擋
    settings = _assert_4b_blocked(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'class C:\n'
        '    def __init__(self, x):\n'
        '        self.x = x\n'
        '_obj = C(1)\n'
        'match _obj:\n'
        '    case C(x=TARGET_PRICE):\n'
        '        pass\n',
        'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


def test_chained_assignment_extracts_known_field(tmp_path):
    # 多目標鏈式指派中已知欄位目標照常萃取（未知目標 _x 不收錄）
    settings = _assert_4b_allowed(
        tmp_path, "_x = FROM_CITY = 'TYO'\n", {'FROM_CITY': 'TYO'})
    assert settings.FROM_CITY == 'TYO'


def test_tuple_literal_resource_types_loads(tmp_path):
    settings = _assert_4b_allowed(
        tmp_path,
        "RESOURCE_TYPES = ('Ct',)\n",
        {'RESOURCE_TYPES': ['Ct']})
    assert settings.RESOURCE_TYPES == ('Ct',)


def test_name_reference_value_load_skipped_and_convert_rejected(tmp_path):
    settings = _assert_4b_blocked(
        tmp_path, "OTHER = 'TYO'\nFROM_CITY = OTHER\n", 'FROM_CITY')
    assert settings.FROM_CITY == 'SPK'


# ---------- Phase 6a: vararg／**kwargs 污點對映、聚合效能與 E1--E5 擴充 ----------

@pytest.mark.parametrize('extra_text', [
    # *args 參數就地改寫：全部位置論證落入 vararg 鬆散阻擋
    "def _m(*a):\n    a[0].append('X')\n_m(RESOURCE_TYPES)\n",
    # 混合位置：欄位為第二位置論證，位於首參之後的 vararg 區
    "def _m(x, *a):\n    a[0].append('X')\n_m(1, RESOURCE_TYPES)\n",
    # vararg 區的 Starred 呼叫端論證同樣鬆散阻擋
    "def _m(*a):\n    a[0].append('X')\n_m(*[RESOURCE_TYPES])\n",
    # **kwargs 參數就地改寫：具名關鍵字值鬆散阻擋
    "def _m(**k):\n    k['x'].append('X')\n_m(x=RESOURCE_TYPES)\n",
    # **kwargs 以 dict splat 傳入時字典值鬆散阻擋
    "def _m(**k):\n    k['x'].append('X')\n_m(**{'x': RESOURCE_TYPES})\n",
])
def test_vararg_kwargs_local_helper_mutation_blocked(tmp_path, extra_text):
    # A：vararg／kwarg 名稱改寫的本地輔助呼叫傳入已知欄位：load 退回
    # 預設並列入 skipped、convert 拒絕不寫檔
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # vararg 純讀取輔助傳入已知欄位放行
    "def _m(*a):\n    return len(a)\n_n = _m(RESOURCE_TYPES)\n",
    # **kwargs 純讀取輔助傳入已知欄位放行
    "def _m(**k):\n    return len(k)\n_n = _m(x=RESOURCE_TYPES)\n",
    # 欄位落入未被改寫的首參位置（vararg 改寫不及其上），放行
    "def _m(x, *a):\n    a[0].append('X')\n_m(RESOURCE_TYPES, 1)\n",
])
def test_vararg_kwargs_pure_and_early_position_controls_allowed(
        tmp_path, extra_text):
    settings = _assert_4b_allowed(
        tmp_path, _RT_LITERAL + extra_text, _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


def test_same_name_def_aggregation_union_blocked(tmp_path):
    # B 語意保存：同名多定義聚合後，任一定義改寫的參數名（此處第二
    # 定義的 y）以關鍵字傳入欄位仍阻擋（逐定義聯集語意）
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + 'def _m(x):\n    pass\n'
        + "def _m(y):\n    y.append('X')\n"
        + '_m(y=RESOURCE_TYPES)\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_repeated_same_name_def_calls_terminate_quickly(tmp_path):
    # B 效能迴歸：4000 組同名定義＋呼叫交錯（約 176KB，仍在 1MiB
    # 上限內）不得二次方耗時；子行程 + timeout 迴歸（DoS）時讓測試
    # 失敗而不掛住整個 suite，預期快速阻擋（子行程測得約 0.4 秒）
    text = _RT_LITERAL + ''.join(
        "def f(x):\n    x.append(1)\nf(RESOURCE_TYPES)\n"
        for _index in range(4000))
    assert len(text.encode('utf-8')) < CONFIG_MAX_BYTES
    _write(tmp_path, 'config.py', text)
    code = (
        'import sys\n'
        f'sys.path.insert(0, {ROOT!r})\n'
        'from settings_loader import SettingsError, load_settings\n'
        'try:\n'
        f'    _settings = load_settings({str(tmp_path)!r})\n'
        "    print('Blocked:' + ','.join(_settings.skipped_fields))\n"
        '    if "RESOURCE_TYPES" not in _settings.skipped_fields:\n'
        '        raise SystemExit(3)\n'
        'except SettingsError as exc:\n'
        "    print('SettingsError:' + str(exc))\n"
    )
    result = subprocess.run(
        [sys.executable, '-c', code],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    assert ('Blocked:RESOURCE_TYPES' in result.stdout
            or 'SettingsError' in result.stdout)


@pytest.mark.parametrize('extra_text', [
    # IfExp 任一分支為欄位物件本身：may-alias 別名追蹤
    "_c = True\n_r = RESOURCE_TYPES if _c else []\n_r.append('X')\n",
    # BoolOp 任一運算元為欄位物件本身：may-alias 別名追蹤
    "_r = RESOURCE_TYPES or []\n_r.append('X')\n",
])
def test_ifexp_boolop_alias_mutation_blocked(tmp_path, extra_text):
    # E1：條件表達式右值可能求值為欄位清單本身，其後 append 就地
    # 改寫欄位：load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    "[RESOURCE_TYPES][0].append('X')\n",
    "{'k': RESOURCE_TYPES}['k'].append('X')\n",
])
def test_subscript_extract_receiver_mutation_blocked(tmp_path, extra_text):
    # E2：索引字面量容器提取欄位本身作 receiver，append 就地改寫
    # 欄位清單：load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_copy_call_receiver_allowed(tmp_path):
    # E2 正向控制：copy() 回傳新清單，其上 append 不改寫欄位
    settings = _assert_4b_allowed(
        tmp_path,
        _RT_LITERAL + "RESOURCE_TYPES.copy().append('X')\n",
        _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    "_o.x = RESOURCE_TYPES\n_o.x.append('X')\n",
    # 條件式屬性重綁僅 may-add：未執行時舊儲存仍為欄位，續阻擋
    "_o.x = RESOURCE_TYPES\nif False:\n    _o.x = []\n_o.x.append('X')\n",
])
def test_attr_store_receiver_mutation_blocked(tmp_path, extra_text):
    # E3：屬性儲存欄位別名後以該屬性為 receiver 改寫：load 退回
    # 預設、convert 拒絕（_o 未定義僅語法層，本載入器不執行原檔）
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_attr_store_unconditional_rebind_allowed(tmp_path):
    # E3 正向控制：屬性無條件重綁至新清單後 untrack，其上 append
    # 只改新清單：load 保留字面量、convert 成功
    settings = _assert_4b_allowed(
        tmp_path,
        _RT_LITERAL
        + "_o.x = RESOURCE_TYPES\n_o.x = []\n_o.x.append('X')\n",
        _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    "_r = _id(RESOURCE_TYPES)\n_r.append('X')\n",
    "_r = _id(x=RESOURCE_TYPES)\n_r.append('X')\n",
])
def test_unknown_call_return_alias_mutation_blocked(tmp_path, extra_text):
    # E4：未知函式回傳可能為傳入欄位物件本身（may-alias return），
    # 目標別名其後 append 就地改寫欄位：load 退回預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_sorted_return_allowlist_allowed(tmp_path):
    # E4 正向控制：sorted 在純讀取 allowlist 內，回傳新清單不追蹤
    # 為欄位別名：load 保留字面量、convert 成功
    settings = _assert_4b_allowed(
        tmp_path, _RT_LITERAL + "_s = sorted(RESOURCE_TYPES)\n",
        _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    # lambda 參數改寫者以名稱呼叫
    "_m = lambda v: v.append('X')\n_m(RESOURCE_TYPES)\n",
    # 立即呼叫的 lambda 參數改寫者
    "(lambda v: v.append('X'))(RESOURCE_TYPES)\n",
    # lambda 本體直接改寫已知欄位並被無參呼叫
    "_f = lambda: RESOURCE_TYPES.append('X')\n_f()\n",
    # lambda 別名經名稱複製後呼叫
    "_f = lambda v: v.append('X')\n_g = _f\n_g(RESOURCE_TYPES)\n",
    # 本地類別實例方法改寫參數，經實例呼叫（首參 self 不耗位置）
    'class C:\n'
    "    def m(self, x):\n        x.append('X')\n"
    '_c = C()\n_c.m(RESOURCE_TYPES)\n',
])
def test_lambda_and_method_mutation_blocked(tmp_path, extra_text):
    # E5：lambda 與本地類別方法呼叫依參數對映傳播污點：load 退回
    # 預設、convert 拒絕
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_method_global_write_via_instance_blocked(tmp_path):
    # E5：實例方法以 global 改寫已知欄位並經實例呼叫時污點化
    settings = _assert_4b_blocked(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'class C:\n'
        '    def m(self):\n'
        '        global TARGET_PRICE\n'
        '        TARGET_PRICE = 9\n'
        '_c = C()\n_c.m()\n',
        'TARGET_PRICE')
    assert settings.TARGET_PRICE is None


@pytest.mark.parametrize('extra_text', [
    "_m = lambda v: len(v)\n_n = _m(RESOURCE_TYPES)\n",
    'class C:\n'
    '    def m(self, x):\n        return len(x)\n'
    '_c = C()\n_n = _c.m(RESOURCE_TYPES)\n',
])
def test_lambda_and_method_pure_reader_controls_allowed(tmp_path, extra_text):
    # E5 正向控制：純讀取 lambda／實例方法傳入已知欄位放行
    settings = _assert_4b_allowed(
        tmp_path, _RT_LITERAL + extra_text, _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    # 類別本體快照窗口內：屬性儲存成立，其後同類別內 append 阻擋
    'class C:\n'
    '    _o.x = RESOURCE_TYPES\n'
    "    _o.x.append('X')\n",
    # 類別本體快照窗口內：lambda 別名成立並在同類別內呼叫阻擋
    'class C:\n'
    "    _f = lambda v: v.append('X')\n"
    '    _f(RESOURCE_TYPES)\n',
    # 類別本體快照窗口內：實例別名成立並在同類別內呼叫阻擋
    'class C:\n'
    "    def m(self, x):\n        x.append('X')\n"
    '    _c = C()\n'
    '    _c.m(RESOURCE_TYPES)\n',
])
def test_class_body_new_alias_intra_mutation_blocked(tmp_path, extra_text):
    # E3／E5 快照窗口：新追蹤狀態在同類別本體內循序成立照常阻擋
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # 類別本體內的 lambda 別名不得外洩：類別後同名呼叫放行
    'class C:\n'
    "    _f = lambda v: v.append('X')\n"
    '_f(RESOURCE_TYPES)\n',
    # 類別本體內的實例別名不得外洩：類別後同名方法呼叫放行
    'class C:\n'
    "    def m(self, x):\n        x.append('X')\n"
    '    _c = C()\n'
    '_c.m(RESOURCE_TYPES)\n',
])
def test_class_body_new_alias_no_leak_allowed(tmp_path, extra_text):
    # E3／E5 快照還原（undo log）：類別結束後名稱綁定類狀態全部
    # 還原，模組層同形存取不阻擋。屬性儲存例外：屬持續副作用不
    # 入 undo log，類別後模組層續阻擋（見下方 R3 測試）。
    settings = _assert_4b_allowed(
        tmp_path, _RT_LITERAL + extra_text, _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


# ---------- Round 3 R3-1: 類別 global 別名保全／類別局部影子抑制 ----------

def test_r3_class_global_alias_to_field_blocked_load_and_convert(tmp_path):
    # A 精確重現：class body 以 global 建立非欄位名的欄位別名為真實
    # 模組綁定，類別後模組層 append 改寫同一清單，load 退回預設、
    # convert 拒絕（探針：執行期模組值為 ['Ct', 'EzTravel']）
    settings = _assert_4b_blocked(
        tmp_path,
        "RESOURCE_TYPES = ['Ct']\n"
        'class _C:\n'
        '    global _chosen\n'
        '    _chosen = RESOURCE_TYPES\n'
        "_chosen.append('EzTravel')\n",
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('text, field_name', [
    # dict 提供者別名：global _d = __dict__ 後模組層常數鍵寫入阻擋
    (
        'TARGET_PRICE = 4000\n'
        'class _C:\n'
        '    global _d\n'
        '    _d = __dict__\n'
        "_d['TARGET_PRICE'] = 9999\n",
        'TARGET_PRICE',
    ),
    # lambda 別名：global 建立的 mutating lambda 呼叫續阻擋
    (
        _RT_LITERAL
        + 'class _C:\n'
        '    global _f\n'
        "    _f = lambda v: v.append('X')\n"
        '_f(RESOURCE_TYPES)\n',
        'RESOURCE_TYPES',
    ),
    # func 別名：global _f = 本地 mutating 函式後呼叫續阻擋
    (
        _RT_LITERAL
        + "def _m(x):\n    x.append('X')\n"
        'class _C:\n'
        '    global _f\n'
        '    _f = _m\n'
        '_f(RESOURCE_TYPES)\n',
        'RESOURCE_TYPES',
    ),
    # root_rep 複製：global _r = _o 後經 _r.x 讀取屬性儲存續阻擋
    (
        _RT_LITERAL
        + '_o.x = RESOURCE_TYPES\n'
        'class _C:\n'
        '    global _r\n'
        '    _r = _o\n'
        "_r.x.append('X')\n",
        'RESOURCE_TYPES',
    ),
    # 條件式 global 別名：may-add 狀態同樣保全至類別後
    (
        _RT_LITERAL
        + 'class _C:\n'
        '    global _chosen\n'
        '    if True:\n'
        '        _chosen = RESOURCE_TYPES\n'
        "_chosen.append('X')\n",
        'RESOURCE_TYPES',
    ),
    # 巢狀類別內層 global：保全效果傳遞外層快照還原後仍存
    (
        _RT_LITERAL
        + 'class _Outer:\n'
        '    class _Inner:\n'
        '        global _chosen\n'
        '        _chosen = RESOURCE_TYPES\n'
        "_chosen.append('X')\n",
        'RESOURCE_TYPES',
    ),
])
def test_r3_class_global_alias_kinds_blocked_load_and_convert(
        tmp_path, text, field_name):
    _assert_4b_blocked(tmp_path, text, field_name)


def test_r3_class_global_opaque_alias_blocked_load_and_convert(tmp_path):
    # A：global 不透明別名保全：類別後 _e(...) 按不透明呼叫拒絕
    _assert_4b_opaque(
        tmp_path,
        'TARGET_PRICE = 4000\n'
        'class _C:\n'
        '    global _e\n'
        '    _e = eval\n'
        "_e('1 + 1')\n")


@pytest.mark.parametrize('extra_text', [
    # 無 global 宣告的純類別局部別名仍隨快照還原丟棄（正向控制）
    'class _C:\n'
    '    _chosen = RESOURCE_TYPES\n'
    "_chosen.append('X')\n",
    # global 重綁至字面量：無條目狀態清除還原後過期別名，不復活
    '_chosen = RESOURCE_TYPES\n'
    'class _C:\n'
    '    global _chosen\n'
    '    _chosen = []\n'
    "_chosen.append('X')\n",
])
def test_r3_class_global_absent_entry_clears_stale_alias_allowed(
        tmp_path, extra_text):
    settings = _assert_4b_allowed(
        tmp_path, _RT_LITERAL + extra_text, _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


def test_r3_class_local_shadow_append_preserves_module_literal_exact_json(
        tmp_path):
    # B 精確重現：類別局部同名清單的 append 只改類別命名空間，
    # 模組字面量原樣保留（load 值與 convert 寫出 JSON 逐字對照）
    text = (
        "RESOURCE_TYPES = ['Ct']\n"
        'class _C:\n'
        "    RESOURCE_TYPES = ['X']\n"
        "    RESOURCE_TYPES.append('Y')\n")
    src = _write(tmp_path, 'config.py', text)
    settings = load_settings(tmp_path)
    assert settings.RESOURCE_TYPES == ('Ct',)
    assert settings.skipped_fields == ()
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    assert dst.read_text(encoding='utf-8') == (
        json.dumps(
            {'RESOURCE_TYPES': ['Ct']}, ensure_ascii=False,
            sort_keys=True, indent=2)
        + '\n')


@pytest.mark.parametrize('extra_text', [
    # mutating receiver：局部清單 append
    "class _C:\n    RESOURCE_TYPES = ['X']\n    RESOURCE_TYPES.append('Y')\n",
    # subscript 儲存：根名為影子名
    "class _C:\n    RESOURCE_TYPES = ['X']\n    RESOURCE_TYPES[0] = 'Y'\n",
    # attribute 儲存：根名為影子名
    'class _C:\n    RESOURCE_TYPES = [\'X\']\n    RESOURCE_TYPES.x = 1\n',
    # AugAssign（Name）：局部綁定後的增廣
    "class _C:\n    RESOURCE_TYPES = ['X']\n    RESOURCE_TYPES += ['Y']\n",
    # AugAssign（Subscript）：局部綁定後的元素增廣
    "class _C:\n    RESOURCE_TYPES = ['X']\n    RESOURCE_TYPES[0] += 'Y'\n",
    # AnnAssign 綁定
    "class _C:\n    RESOURCE_TYPES: list = ['X']\n    RESOURCE_TYPES.append('Y')\n",
    # walrus 綁定
    "class _C:\n    _y = (RESOURCE_TYPES := ['X'])\n    RESOURCE_TYPES.append('Y')\n",
    # Tuple 解包綁定
    "class _C:\n    RESOURCE_TYPES, _y = ['X'], 1\n    RESOURCE_TYPES.append('Y')\n",
    # For 目標綁定（迴圈後類別局部名保留末元素）
    'class _C:\n'
    "    for RESOURCE_TYPES in [['X']]:\n        pass\n"
    "    RESOURCE_TYPES.append('Y')\n",
    # With 目標綁定
    'class _C:\n'
    "    with nullcontext(['X']) as RESOURCE_TYPES:\n        pass\n"
    "    RESOURCE_TYPES.append('Y')\n",
    # 方法標頭 defaults 於綁定後求值：影子於標頭仍生效
    'class _C:\n'
    "    RESOURCE_TYPES = ['X']\n"
    '    def _m(self, _v=RESOURCE_TYPES.pop()):\n'
    '        pass\n',
])
def test_r3_class_local_shadow_suppression_allowed_load_and_convert(
        tmp_path, extra_text):
    settings = _assert_4b_allowed(
        tmp_path, _RT_LITERAL + extra_text, _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    # 綁定前改寫仍讀模組欄位：循序影子僅於綁定後生效
    "class _C:\n    RESOURCE_TYPES.append('Y')\n    RESOURCE_TYPES = ['X']\n",
    # 條件式綁定不形成影子：if 後 append 仍讀模組欄位
    'class _C:\n'
    '    if True:\n'
    "        RESOURCE_TYPES = ['X']\n"
    "    RESOURCE_TYPES.append('Y')\n",
    # global 宣告名永不影子化：宣告後綁定與 append 皆改綁模組層
    'class _C:\n'
    '    global RESOURCE_TYPES\n'
    "    RESOURCE_TYPES = ['X']\n"
    "    RESOURCE_TYPES.append('Y')\n",
    # 別名名不抑制：_r 局部綁定至欄位物件後 append 續阻擋
    "class _C:\n    _r = RESOURCE_TYPES\n    _r.append('Y')\n",
    # 巢狀類別不見外層影子：內層未綁定前 append 讀模組欄位
    'class _Outer:\n'
    "    RESOURCE_TYPES = ['X']\n"
    '    class _Inner:\n'
    "        RESOURCE_TYPES.append('Y')\n",
    # comprehension 元素作用域看不到類別命名空間：append 讀模組欄位
    'class _C:\n'
    "    RESOURCE_TYPES = ['X']\n"
    "    _y = [RESOURCE_TYPES.append('Y') for _i in range(1)]\n",
    # del 刪除局部綁定後影子消失：其後 append 回讀模組欄位
    'class _C:\n'
    "    RESOURCE_TYPES = ['X']\n"
    '    del RESOURCE_TYPES\n'
    "    RESOURCE_TYPES.append('Y')\n",
])
def test_r3_class_local_shadow_not_yet_or_not_applicable_blocked(
        tmp_path, extra_text):
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


# ---------- Phase 6a round 2: 條件式別名集合／staticmethod／
# 屬性持續儲存／AugAssign／Starred 回傳論證／未綁定呼叫／
# 同名類別多版本／undo log 與增量聚合效能 ----------

_C_MUTATING = (
    'class _Cmut:\n'
    "    def m(self, x):\n"
    "        x.append('X')\n"
)
_C_PURE = (
    'class _Dpure:\n'
    '    def m(self, x):\n'
    '        return len(x)\n'
)


def test_conditional_instance_rebind_blocked(tmp_path):
    # R1：條件式實例重綁僅 may-add 類別集合，舊 mutating 類別仍在
    # 候選集，經實例呼叫傳入欄位續阻擋
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL + _C_MUTATING + _C_PURE
        + '_o = _Cmut()\n'
        + 'if False:\n'
        + '    _o = _Dpure()\n'
        + '_o.m(RESOURCE_TYPES)\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_unconditional_instance_rebind_allowed(tmp_path):
    # R1 正向：無條件重綁至純讀取類別以最新綁定取代候選集，其上
    # 方法呼叫傳入欄位放行（runtime 最新綁定即純讀取物件）
    settings = _assert_4b_allowed(
        tmp_path,
        _RT_LITERAL + _C_MUTATING + _C_PURE
        + '_o = _Cmut()\n'
        + '_o = _Dpure()\n'
        + '_o.m(RESOURCE_TYPES)\n',
        _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


def test_conditional_func_alias_rebind_blocked(tmp_path):
    # R1（func_alias 同處理）：條件式函式別名重綁僅 may-add 定義
    # 名集合，舊 mutating 定義仍被呼叫點聯集解析而阻擋
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + "def _orig(x):\n    x.append('X')\n"
        + 'def _pure(x):\n    return len(x)\n'
        + '_f = _orig\n'
        + 'if False:\n'
        + '    _f = _pure\n'
        + '_f(RESOURCE_TYPES)\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_unconditional_func_alias_rebind_allowed(tmp_path):
    # R1 正向（func_alias）：無條件重綁至純讀取函式後呼叫放行
    settings = _assert_4b_allowed(
        tmp_path,
        _RT_LITERAL
        + "def _orig(x):\n    x.append('X')\n"
        + 'def _pure(x):\n    return len(x)\n'
        + '_f = _orig\n'
        + '_f = _pure\n'
        + '_f(RESOURCE_TYPES)\n',
        _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.parametrize('extra_text', [
    # staticmethod 經實例呼叫：無 receiver 綁定，首參即呼叫端 arg0
    'class _C:\n'
    '    @staticmethod\n'
    "    def m(x):\n"
    "        x.append('X')\n"
    '_o = _C()\n'
    '_o.m(RESOURCE_TYPES)\n',
    # staticmethod 經類別名（未綁定）呼叫：同樣不排除首參
    'class _C:\n'
    '    @staticmethod\n'
    "    def m(x):\n"
    "        x.append('X')\n"
    '_C.m(RESOURCE_TYPES)\n',
    # 屬性形式 decorator（attr 為 staticmethod）亦記錄旗標
    'class _C:\n'
    '    @_b.staticmethod\n'
    "    def m(x):\n"
    "        x.append('X')\n"
    '_o = _C()\n'
    '_o.m(RESOURCE_TYPES)\n',
])
def test_staticmethod_mutator_blocked(tmp_path, extra_text):
    # R2：staticmethod 不排除首參，改寫參數的呼叫傳入欄位阻擋
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('call_text', [
    '_o.m(RESOURCE_TYPES)\n',
    '_C.m(RESOURCE_TYPES)\n',
])
def test_classmethod_mutator_blocked(tmp_path, call_text):
    # R2 對照：classmethod 的 cls 由綁定耗用，首參排除規則維持
    # （經實例或類別名呼叫皆阻擋）
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + 'class _C:\n'
        + '    @classmethod\n'
        + '    def m(cls, x):\n'
        + "        x.append('X')\n"
        + '_o = _C()\n'
        + call_text,
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_class_body_attr_store_persists_to_module_blocked(tmp_path):
    # R3：模組可見根的屬性儲存為持續副作用，類別本體內寫入不被
    # 快照還原抹除：類別後模組層以該屬性為 receiver 改寫續阻擋
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + '_o = object()\n'
        + 'class _D:\n'
        + '    _o.x = RESOURCE_TYPES\n'
        + "_o.x.append('X')\n",
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    "_o.x = RESOURCE_TYPES\n_o.x += ['X']\n",
])
def test_attr_augassign_blocked(tmp_path, extra_text):
    # Adj1：屬性 AugAssign 就地改寫已儲存欄位物件，receiver
    # 欄位聯集（attr_alias）命中阻擋
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # Adj2：Starred 包裝字面量容器論證經 receiver 欄位聯集命中
    "_r = _id(*[RESOURCE_TYPES])\n_r.append('X')\n",
    # Adj2（屬性儲存形回傳別名掃描）：同形論證寫入屬性後改寫
    "_o.y = _id(*[RESOURCE_TYPES])\n_o.y.append('X')\n",
])
def test_starred_wrapped_return_alias_blocked(tmp_path, extra_text):
    # Adj2：未知呼叫回傳別名追蹤的論證欄位含 _receiver_fields
    # 聯集，Starred／List 包裝不再漏欄位（_id 未定義僅語法層）
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_unbound_class_method_call_blocked(tmp_path):
    # Adj3：未綁定形式 C.m(self, FIELD) 的顯式 self 耗用 arg0，
    # 不排除首參，改寫參數對映至第二位置論證而阻擋
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + 'class _C:\n'
        + '    def m(self, x):\n'
        + "        x.append('X')\n"
        + '_C.m(object(), RESOURCE_TYPES)\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_same_name_class_redefinition_blocked(tmp_path):
    # 同名類別重定義：多版本並存聯集解析，v1 實例的方法改寫在
    # v2 純讀取重定義後經實例呼叫仍阻擋
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + 'class _C:\n'
        + '    def m(self, x):\n'
        + "        x.append('X')\n"
        + '_inst = _C()\n'
        + 'class _C:\n'
        + '    def m(self, x):\n'
        + '        return len(x)\n'
        + '_inst.m(RESOURCE_TYPES)\n',
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # root_rep 直接複製：_r=_o 後經 _r 讀取正規根屬性條目
    "_o.x = RESOURCE_TYPES\n_r = _o\n_r.x.append('X')\n",
    # root_rep 鏈式複製：_a=_o; _b=_a 解析至同一正規根
    "_o.x = RESOURCE_TYPES\n_a = _o\n_b = _a\n_b.x.append('X')\n",
    # 經別名寫入、經正規根讀取（同一物件屬性）
    "_a = _o\n_a.x = RESOURCE_TYPES\n_o.x.append('X')\n",
    # 條件式複製備援：目標先為無屬性條目別名，條件複製後讀取聯集
    "_r = _p\n_o.x = RESOURCE_TYPES\nif False:\n    _r = _o\n_r.x.append('X')\n",
])
def test_attr_root_rep_alias_forms_blocked(tmp_path, extra_text):
    # P2：屬性條目以正規根鍵儲存，名稱複製僅轉指 root_rep，
    # 直接／鏈式／反向寫入與條件式備援複製皆一致命中
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # C1：經備援名儲存（_g 條件複製 _o 後 _g.x = FIELD）寫入
    # 主 token ∪ 備援 tokens，備援物件本名讀取命中
    "_g = _p\n_o.x = [0]\nif False:\n    _g = _o\n"
    "_g.x = RESOURCE_TYPES\n_o.x.append('X')\n",
    # C1 別名形：經 _r=_o 轉指備援 token 讀取同一儲存命中
    "_g = _p\n_o.x = [0]\nif False:\n    _g = _o\n"
    "_g.x = RESOURCE_TYPES\n_r = _o\n_r.x.append('X')\n",
    # C1 條件式儲存形：條件式經備援名儲存仍寫入備援 token 條目
    "_g = _p\n_o.x = [0]\nif False:\n    _g = _o\n"
    "if False:\n    _g.x = RESOURCE_TYPES\n_o.x.append('X')\n",
])
def test_attr_store_through_fallback_name_blocked(tmp_path, extra_text):
    # C1：備援名可能仍指備援物件，經其屬性儲存須對備援物件
    # 他名讀取可見（may-write 聯集），非僅寫主 token
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('extra_text', [
    # C2 條件→無條件：_g 條件複製 _o（備援在 _g），_h=_g 無
    # 條件複製須繼承來源備援集，_h.x 查閱聯集命中
    "_o.x = RESOURCE_TYPES\n_g = _p\nif False:\n    _g = _o\n"
    "_h = _g\n_h.x.append('X')\n",
    # C2 條件→無條件→無條件：備援集經兩段無條件複製遞移繼承
    "_o.x = RESOURCE_TYPES\n_g = _p\nif False:\n    _g = _o\n"
    "_h = _g\n_i = _h\n_i.x.append('X')\n",
    # C2 條件→條件（目標已追蹤）：備援集聯集來源主 token 與
    # 來源備援集，_h.x 查閱命中經 _o 儲存的條目
    "_o.x = RESOURCE_TYPES\n_g = _p\nif False:\n    _g = _o\n"
    "_h = _q\nif False:\n    _h = _g\n_h.x.append('X')\n",
    # C2 條件→條件（目標未追蹤，load＋convert 形）：目標主
    # token 轉指來源主 token 並繼承來源備援集
    "_o.x = RESOURCE_TYPES\n_g = _p\nif False:\n    _g = _o\n"
    "if False:\n    _h = _g\n_h.x.append('X')\n",
])
def test_attr_copy_inherits_fallback_roots_blocked(tmp_path, extra_text):
    # C2：來源名可能仍指其備援物件，名稱複製（條件／無條件）
    # 須傳遞備援集，否則複製後經備援 token 的儲存漏視
    settings = _assert_4b_blocked(
        tmp_path, _RT_LITERAL + extra_text, 'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def test_class_window_fallback_cache_not_leaked_to_module(tmp_path):
    # 快照版本安全：類別窗口內 _g 重綁並條件複製 _o3，其間
    # _receiver_fields(_g.x) 計算窗口聯集（主 _o2 ∪ 備援 _o3，
    # 無欄位，經 _holder.z 儲存讀取建立快取參與者）；窗口還
    # 原後 _g 備援集回復 {_o}，_g.x.append 須以還原後狀態重
    # 算命中 _o.x 儲存，不得命中窗口快取條目而漏視
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + '_o.x = RESOURCE_TYPES\n'
        + '_g = _p\n'
        + 'if False:\n    _g = _o\n'
        + 'class _D:\n'
        + '    _g = _o2\n'
        + '    if False:\n        _g = _o3\n'
        + '    _holder.z = _g.x\n'
        + "_g.x.append('X')\n",
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


def _run_load_subprocess(tmp_path, text, filename='config.py'):
    assert len(text.encode('utf-8')) < CONFIG_MAX_BYTES
    _write(tmp_path, filename, text)
    code = (
        'import sys\n'
        f'sys.path.insert(0, {ROOT!r})\n'
        'from settings_loader import SettingsError, load_settings\n'
        'try:\n'
        f'    _settings = load_settings({str(tmp_path)!r})\n'
        "    print('Loaded:' + ','.join(_settings.skipped_fields))\n"
        'except SettingsError as exc:\n'
        "    print('SettingsError:' + str(exc))\n"
    )
    return subprocess.run(
        [sys.executable, '-c', code],
        capture_output=True, text=True, timeout=20)


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_interleaved_conditional_lambdas_terminate_quickly(tmp_path):
    # P1：條件式 lambda may-add 與呼叫交錯 n=4000（增量聚合維護，
    # 呼叫端 O(1) 讀取）；子行程 timeout=20 迴歸即失敗，預期快速
    # 載入並阻擋欄位
    text = _RT_LITERAL + ''.join(
        "if True:\n    _f = lambda v: v.append('X')\n_f(RESOURCE_TYPES)\n"
        for _index in range(4000))
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:RESOURCE_TYPES' in result.stdout


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_many_attr_stores_then_name_copies_terminate_quickly(tmp_path):
    # P2：屬性儲存 n=4000 後名稱複製 n=4000（root_rep O(1) 轉指，
    # 不複製條目）；子行程 timeout=20 迴歸即失敗，預期快速載入
    text = (
        _RT_LITERAL
        + ''.join(
            f'_o.x{_index} = RESOURCE_TYPES\n' for _index in range(4000))
        + ''.join(f'_r{_index} = _o\n' for _index in range(4000)))
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:' in result.stdout


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_many_attr_stores_interleaved_with_classes_terminate_quickly(tmp_path):
    # P3：屬性儲存與類別定義交錯 n=4000（undo log 取代逐類別全
    # 狀態 deepcopy）；子行程 timeout=20 迴歸即失敗，預期快速載入
    text = _RT_LITERAL + ''.join(
        f'_o.x{_index} = RESOURCE_TYPES\nclass _C{_index}:\n    pass\n'
        for _index in range(4000))
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:' in result.stdout


# ---------- Phase 6a round 3: 類別窗口屬性清除還原／增量 func 與
# 組合方法聚合／rep 路徑壓縮／條件式備援複製 changelog 去重 ----------
# （round 4 改 token 模型與 instance_agg 增量聚合，見下方各註解）

@pytest.mark.parametrize('class_body_text', [
    # 直接重綁：類別命名空間綁定不影響模組層根物件
    '    _o = []\n',
    # Tuple 解包重綁（經 _track_target 逐對追蹤後 untrack 根）
    '    _o, _y = [], 1\n',
    # AnnAssign 重綁
    '    _o: object = []\n',
    # 巢狀類別本體重綁（內層快照窗口清除，外層還原回復）
    '    class _E:\n        _o = []\n',
])
def test_class_body_root_rebind_does_not_purge_module_attr_blocked(
        tmp_path, class_body_text):
    # R3/round3：類別窗口內根名重綁僅換窗口內 token（快照還原
    # 回復模組 token，條目全程未清除）：類別後模組層以該屬性為
    # receiver 改寫續阻擋（load 退回預設、convert 拒絕）
    settings = _assert_4b_blocked(
        tmp_path,
        _RT_LITERAL
        + '_o.x = RESOURCE_TYPES\n'
        + 'class _D:\n'
        + class_body_text
        + "_o.x.append('X')\n",
        'RESOURCE_TYPES')
    assert settings.RESOURCE_TYPES == _RT_DEFAULT


@pytest.mark.parametrize('class_body_text', [
    # del 直接刪除模組根屬性（持續副作用）：其後屬性存取於執行期
    # 為 AttributeError，不改寫欄位物件，放行（runtime 對照）
    '    del _o.x\n',
    # 重綁後再 del：刪除持續，不因快照還原復活已刪條目
    '    _o = []\n    del _o.x\n',
])
def test_class_body_attr_delete_persists_allowed(tmp_path, class_body_text):
    # round3 正向：窗口內 del _o.x 為持續刪除，直接刪除條目
    # 不因快照還原復活，類別後模組層 append 放行
    settings = _assert_4b_allowed(
        tmp_path,
        _RT_LITERAL
        + '_o.x = RESOURCE_TYPES\n'
        + 'class _D:\n'
        + class_body_text
        + "_o.x.append('X')\n",
        _RT_PAYLOAD)
    assert settings.RESOURCE_TYPES == ('EzTravel', 'Ct')


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_many_conditional_func_alias_defs_and_calls_terminate_quickly(tmp_path):
    # B：條件式函式別名累積 n=8000 定義並與呼叫交錯（func_agg
    # 增量維護＋_t_union 增量登錄，註冊與呼叫皆攤銷 O(1)）；子
    # 行程 timeout=20 迴歸即失敗，預期快速載入並阻擋欄位
    text = (
        _RT_LITERAL
        + ''.join(
            f"def _f{_index}(x):\n    x.append('X')\n"
            for _index in range(8000))
        + ''.join(
            f"if True:\n    _g = _f{_index}\n_g(RESOURCE_TYPES)\n"
            for _index in range(8000)))
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:RESOURCE_TYPES' in result.stdout


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_many_same_name_class_versions_and_calls_terminate_quickly(tmp_path):
    # C：同名類別版本 n=8000 與實例方法呼叫 n=8000（組合方法
    # 聚合以候選集合快取，跨版本聯集只算一次）；子行程
    # timeout=20 迴歸即失敗，預期快速載入並阻擋欄位
    text = (
        _RT_LITERAL
        + "class _C:\n    def m(self, x):\n        x.append('X')\n" * 8000
        + '_o = _C()\n'
        + '_o.m(RESOURCE_TYPES)\n' * 8000)
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:RESOURCE_TYPES' in result.stdout


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_long_root_rep_chain_lookups_terminate_quickly(tmp_path):
    # D：根複製鏈 n=4000（終端根先儲存，別名逆序複製至 _r0 與
    # _a，token 於複製時解析）後查閱與複製交錯 n=4000（_rep_of
    # 簡單字典讀取 O(1)）；子
    # 行程 timeout=20 迴歸即失敗，預期快速載入並阻擋欄位
    text = (
        _RT_LITERAL
        + '_r4000.x = RESOURCE_TYPES\n'
        + ''.join(f'_r{_index} = _r{_index + 1}\n'
                  for _index in reversed(range(4000)))
        + '_a = _r0\n'
        + '_b = _a\n_a.x.append(\'X\')\n' * 4000)
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:RESOURCE_TYPES' in result.stdout


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_repeated_conditional_fallback_copies_terminate_quickly(tmp_path):
    # F：正規屬性儲存 n=8000 後同對條件式備援複製 n=8000
    # （fallback_roots 僅加 token、不複製條目）；子行程
    # timeout=20 迴歸即失敗，預期快速載入並阻擋欄位
    text = (
        _RT_LITERAL
        + ''.join(
            f'_o.x{_index} = RESOURCE_TYPES\n' for _index in range(8000))
        + '_r = _p\n'
        + 'if True:\n    _r = _o\n' * 8000
        + "_r.x0.append('X')\n")
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:RESOURCE_TYPES' in result.stdout


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_many_distinct_conditional_fallback_copies_terminate_quickly(tmp_path):
    # A：屬性根儲存 n=4000 後，已追蹤的不同目標各條件複製根
    # n=4000（fallback_roots 僅加來源 token、不複製條目，每次
    # O(1)；舊急切複製對每目標全量抄條目為二次耗時）；子行程
    # timeout=20 迴歸即失敗，預期快速載入且無欄位阻擋（無查閱）
    text = (
        _RT_LITERAL
        + ''.join(
            f'_o.x{_index} = RESOURCE_TYPES\n' for _index in range(4000))
        + ''.join(f'_t{_index} = []\n' for _index in range(4000))
        + ''.join(
            f'if True:\n    _t{_index} = _o\n' for _index in range(4000)))
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert result.stdout == 'Loaded:\n'


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_many_conditional_instance_candidates_and_calls_terminate_quickly(tmp_path):
    # B：不同類別逐一條件併入實例候選集並與方法呼叫交錯 n=6000
    # （instance_agg 僅併入新增類別方法，呼叫端 O(1) 讀取；舊
    # frozenset 組合鍵逐呼叫點重併候選聯集為二次耗時）；子行程
    # timeout=20 迴歸即失敗，預期快速載入並阻擋欄位
    text = _RT_LITERAL + ''.join(
        f'class _C{_index}:\n'
        f'    def m(self, x):\n'
        f"        x.append('X')\n"
        f'if True:\n    _x = _C{_index}()\n'
        '_x.m(RESOURCE_TYPES)\n'
        for _index in range(6000))
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:RESOURCE_TYPES' in result.stdout


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_many_fallback_roots_and_lookups_terminate_quickly(tmp_path):
    # 效能 1：n 個備援根（各儲存 _o{i}.x）條件複製至 _g 後
    # m 次 _g.x 查閱（n=m=12000）：備援聯集經版本化快取，首查
    # 計算一次、後續 O(1) 命中（快取鍵含備援集與屬性版本；
    # 無快取時逐查閱 O(n) 聯集為 n·m 二次耗時）；子行程
    # timeout=20 迴歸即失敗，預期快速載入並阻擋欄位
    text = (
        _RT_LITERAL
        + ''.join(
            f'_o{_index}.x = RESOURCE_TYPES\n' for _index in range(12000))
        + '_g = _p\n'
        + ''.join(
            f'if True:\n    _g = _o{_index}\n' for _index in range(12000))
        + "_g.x.append('X')\n" * 12000)
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:RESOURCE_TYPES' in result.stdout


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_instance_readd_cycles_terminate_quickly(tmp_path):
    # 效能 2：含 3000 方法的類別經 reset（_x=1 刪 instance_agg）
    # ＋條件再加（_x=C()）循環 3000 次並呼叫 _x.m：單一候選內
    # 層 dict 為 per-class 共享快取，再加 O(1) 命中，不逐循環
    # 重併全部方法（舊增量維護逐循環重併 K 方法為二次耗時）；
    # 子行程 timeout=20 迴歸即失敗，預期快速載入並阻擋欄位
    text = (
        _RT_LITERAL
        + 'class _C:\n'
        + "    def m(self, x):\n        x.append('X')\n"
        + ''.join(
            f'    def p{_index}(self, x):\n        return len(x)\n'
            for _index in range(2999))
        + "_x = 1\nif True:\n    _x = _C()\n_x.m(RESOURCE_TYPES)\n" * 3000)
    result = _run_load_subprocess(tmp_path, text)
    assert result.returncode == 0, result.stderr
    assert 'Loaded:RESOURCE_TYPES' in result.stdout


# ---------- Round-2 R2: JSON 數字精確性 + host int 位數獨立性 ----------

@pytest.mark.parametrize('text,expected', [
    ('{"SCHEDULE_INTERVAL_MINUTES": 1.00000000000000001}',
     'SCHEDULE_INTERVAL_MINUTES 型別錯誤：期望 int'),
    ('{"SCHEDULE_INTERVAL_MINUTES": 1e-400}',
     'SCHEDULE_INTERVAL_MINUTES 型別錯誤：期望 int'),
    ('{"TARGET_PRICE": -1e-400}',
     'TARGET_PRICE 型別錯誤：期望 >= 0 的 int/float'),
    ('{"REQUEST_DELAY_SECONDS": -1e-400}',
     'REQUEST_DELAY_SECONDS 型別錯誤：期望 >= 0 的 int/float'),
    ('{"TARGET_PRICE": 1e400}',
     'TARGET_PRICE 型別錯誤：期望 有限的 int/float'),
    ('{"REQUEST_DELAY_SECONDS": 1e400}',
     'REQUEST_DELAY_SECONDS 型別錯誤：期望 有限的 int/float'),
    # 指數位數估計逾封頂：欄位層拒絕（不建構巨整數），訊息為期望 int
    ('{"SCHEDULE_INTERVAL_MINUTES": 1e1000000}',
     'SCHEDULE_INTERVAL_MINUTES 型別錯誤：期望 int'),
])
def test_r2_json_raw_exact_field_rejections(tmp_path, text, expected):
    # 原始文字寫入（不經 json.dumps）：float token 經 Decimal 精確判定，
    # 1.00000000000000001 不再被 binary float 捨入為 1.0 而誤收，
    # -1e-400 不再下溢為 -0.0 而繞過下界
    _write(tmp_path, 'config.json', text)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == expected


@pytest.mark.skipif(not hasattr(subprocess, 'run'), reason='platform without subprocess.run')
def test_r2_json_giant_exponent_schedule_rejected_in_subprocess(tmp_path):
    # 判別性案例：18 位指數通過 parse 層指數上限，位數估計封頂須在
    # 建構巨整數之前拒絕（欄位層訊息）；in-process 的 1e1000000 案例
    # 即使移除估計仍可快速經 bits 閘拒絕、不具判別力，本案例移除
    # 估計將嘗試建構 10**999... 位整數，子行程 timeout=20 內無法
    # 完成而失敗（helper 內建 timeout=20）
    result = _run_load_subprocess(
        tmp_path,
        '{"SCHEDULE_INTERVAL_MINUTES": 1e999999999999999999}',
        filename='config.json')
    assert result.returncode == 0, result.stderr
    assert ('SettingsError:SCHEDULE_INTERVAL_MINUTES '
            '型別錯誤：期望 int') in result.stdout


def test_r2_json_float_mantissa_over_4300_generic_parse_fail(tmp_path):
    # 有效位數逾 4300 為 parse 層失敗（泛化訊息），非欄位層訊息
    _write(tmp_path, 'config.json',
           '{"TARGET_PRICE": 0.' + '0' * 5000 + '1}')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.json 解析失敗'


def test_r2_json_target_negative_zero_decimal_stored_int_zero(tmp_path):
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": -0.0}')
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 0
    assert type(settings.TARGET_PRICE) is int


def test_r2_json_request_negative_zero_sign_preserved(tmp_path):
    _write(tmp_path, 'config.json', '{"REQUEST_DELAY_SECONDS": -0.0}')
    settings = load_settings(tmp_path)
    assert settings.REQUEST_DELAY_SECONDS == 0.0
    assert type(settings.REQUEST_DELAY_SECONDS) is float
    assert math.copysign(1.0, settings.REQUEST_DELAY_SECONDS) == -1.0


def test_r2_json_schedule_1e400_accepted_as_int(tmp_path):
    # Decimal 路徑與 float 1e308 既有接受語意一致：整數值建構為 int，
    # 不經 float 溢位閘（與 TARGET 1e400 有限拒絕的非對稱刻意保留）
    _write(tmp_path, 'config.json', '{"SCHEDULE_INTERVAL_MINUTES": 1e400}')
    settings = load_settings(tmp_path)
    assert settings.SCHEDULE_INTERVAL_MINUTES == 10**400
    assert type(settings.SCHEDULE_INTERVAL_MINUTES) is int


@pytest.mark.parametrize('text,expected', [
    ('{"TARGET_PRICE": 4000.0}', 4000),
    ('{"TARGET_PRICE": 1e30}', 10**30),
])
def test_r2_json_target_integral_decimal_tokens_stored_int(
        tmp_path, text, expected):
    _write(tmp_path, 'config.json', text)
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == expected
    assert type(settings.TARGET_PRICE) is int


def test_r2_json_target_tiny_positive_underflow_accepted_pin(tmp_path):
    # 刻意釘選：正的 1e-400 非整數路徑存 float(Decimal) 下溢為 0.0，
    # 接受（負的同值則於精確負號判定拒絕，見上方參數案例）
    _write(tmp_path, 'config.json', '{"TARGET_PRICE": 1e-400}')
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 0.0
    assert type(settings.TARGET_PRICE) is float


def test_r2_json_request_integral_decimal_token_stored_float(tmp_path):
    _write(tmp_path, 'config.json', '{"REQUEST_DELAY_SECONDS": 4000.0}')
    settings = load_settings(tmp_path)
    assert settings.REQUEST_DELAY_SECONDS == 4000.0
    assert type(settings.REQUEST_DELAY_SECONDS) is float


def test_r2_direct_decimal_target_tiny_negative_rejected_exact():
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', TARGET_PRICE=Decimal('-1e-400'))
    assert str(excinfo.value) == (
        'TARGET_PRICE 型別錯誤：期望 >= 0 的 int/float')
    assert excinfo.value.__context__ is None


def test_r2_direct_decimal_schedule_integral_accepted():
    settings = Settings(
        source='json', SCHEDULE_INTERVAL_MINUTES=Decimal('45.0'))
    assert settings.SCHEDULE_INTERVAL_MINUTES == 45
    assert type(settings.SCHEDULE_INTERVAL_MINUTES) is int


@pytest.mark.parametrize('field_name,value,expected', [
    ('TARGET_PRICE', Decimal('Infinity'),
     'TARGET_PRICE 型別錯誤：期望 有限的 int/float'),
    ('REQUEST_DELAY_SECONDS', Decimal('Infinity'),
     'REQUEST_DELAY_SECONDS 型別錯誤：期望 有限的 int/float'),
    ('SCHEDULE_INTERVAL_MINUTES', Decimal('Infinity'),
     'SCHEDULE_INTERVAL_MINUTES 型別錯誤：期望 int'),
])
def test_r2_direct_decimal_nonfinite_rejected_exact(
        field_name, value, expected):
    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', **{field_name: value})
    assert str(excinfo.value) == expected


def test_r2_evil_decimal_subclass_canonicalized_from_plain_tuple():
    # 探針釘選：unbound Decimal.as_tuple 繞過子類別覆寫，說謊的
    # as_tuple／is_signed 與拋錯的 __float__ 皆不被採用，結果為
    # 原生型別的正規化值（或依真實值以欄位訊息拒絕）
    class EvilDecimal(Decimal):
        def as_tuple(self):
            return (0, (0,), 0)

        def is_signed(self):
            return False

        def __float__(self):
            raise RuntimeError('evil-decimal-float')

    with pytest.raises(SettingsError) as excinfo:
        Settings(source='json', TARGET_PRICE=EvilDecimal('-5'))
    assert str(excinfo.value) == (
        'TARGET_PRICE 型別錯誤：期望 >= 0 的 int/float')
    assert 'evil-decimal-float' not in str(excinfo.value)
    assert excinfo.value.__context__ is None
    target = Settings(source='json', TARGET_PRICE=EvilDecimal('4000.0'))
    assert target.TARGET_PRICE == 4000
    assert type(target.TARGET_PRICE) is int
    schedule = Settings(
        source='json', SCHEDULE_INTERVAL_MINUTES=EvilDecimal('45.0'))
    assert schedule.SCHEDULE_INTERVAL_MINUTES == 45
    assert type(schedule.SCHEDULE_INTERVAL_MINUTES) is int
    delay = Settings(
        source='json', REQUEST_DELAY_SECONDS=EvilDecimal('0.5'))
    assert delay.REQUEST_DELAY_SECONDS == 0.5
    assert type(delay.REQUEST_DELAY_SECONDS) is float


@pytest.mark.skipif(sys.version_info < (3, 11), reason='set_int_max_str_digits requires Python 3.11+')
def test_r2_low_host_json_int_tokens_load_and_field_cap(tmp_path):
    # host 降至 640：1001 位整數 token 以分段轉換載入（不依賴 host）；
    # 2000 位整數可解析但 bits 逾上限，欄位層以有限訊息拒絕（非泛化）
    _write(tmp_path, 'config.json',
           '{"TARGET_PRICE": 1' + '0' * 1000 + '}')
    original_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    try:
        settings = load_settings(tmp_path)
    finally:
        sys.set_int_max_str_digits(original_limit)
    assert settings.TARGET_PRICE == 10**1000
    assert type(settings.TARGET_PRICE) is int
    _write(tmp_path, 'config.json',
           '{"TARGET_PRICE": ' + '2' * 2000 + '}')
    sys.set_int_max_str_digits(640)
    try:
        with pytest.raises(SettingsError) as excinfo:
            load_settings(tmp_path)
    finally:
        sys.set_int_max_str_digits(original_limit)
    assert str(excinfo.value) == (
        'TARGET_PRICE 型別錯誤：期望 有限的 int/float')


@pytest.mark.skipif(sys.version_info < (3, 11), reason='set_int_max_str_digits requires Python 3.11+')
def test_r2_low_host_serialize_payload_byte_exact_and_int_text():
    payloads = [
        {},
        {'FROM_CITY': 'TPé', 'EMPTY_LIST': []},
        {'CONTROL': 'a\nb\x01"\\', 'UNSORTED_Z': 1, 'A_FIRST': 'é'},
        {'F01': 0.1, 'F02': -0.0, 'F03': 1e16},
        {'RESOURCE_TYPES': ['Ct', 'EzTravel']},
        {'TARGET_PRICE': 10**400},
        {'NEGATIVE': -(10**30)},
    ]
    original_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    try:
        for payload in payloads:
            assert settings_loader._serialize_payload(payload) == json.dumps(
                payload, ensure_ascii=False, sort_keys=True, indent=2)
        int_text = settings_loader._int_to_decimal_text
        assert int_text(0) == '0'
        assert int_text(1) == '1'
        assert int_text(-1) == '-1'
        assert int_text(999999999) == '999999999'
        assert int_text(1000000000) == '1000000000'
        assert int_text(-1000000000) == '-1000000000'
        assert int_text(10**400) == '1' + '0' * 400
        assert int_text(-(10**400)) == '-1' + '0' * 400
        assert int_text(10**1000) == '1' + '0' * 1000
    finally:
        sys.set_int_max_str_digits(original_limit)


@pytest.mark.skipif(sys.version_info < (3, 11), reason='set_int_max_str_digits requires Python 3.11+')
def test_r2_low_host_convert_hex_int_via_serializer_fallback(tmp_path):
    # hex 字面量不經十進位轉換，host 640 下仍可解析（value 1<<3320）；
    # convert 的 json.dumps 會因 1000 位整數拋 ValueError，備援
    # _serialize_payload 使遷移成功並維持 0600
    src = _write(tmp_path, 'config.py',
                 'TARGET_PRICE = 0x1' + '0' * 830 + '\n')
    dst = tmp_path / 'config.json'
    original_limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(640)
    try:
        convert_config_py_to_json(src, dst)
        assert dst.exists()
        if sys.platform != 'win32':
            assert stat.S_IMODE(os.stat(dst).st_mode) == 0o600
    finally:
        sys.set_int_max_str_digits(original_limit)
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 1 << 3320
    assert type(settings.TARGET_PRICE) is int


def test_r2_parse_config_py_value_error_becomes_generic_without_secret(
        tmp_path, monkeypatch):
    secret = 'VALUE_ERROR_SECRET_SENTINEL'
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')

    def _raise_value_error(*args, **kwargs):
        raise ValueError(secret)

    monkeypatch.setattr(ast, 'parse', _raise_value_error)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 解析失敗'
    assert secret not in str(excinfo.value)
    assert excinfo.value.__cause__ is None


def test_r2_parse_config_py_null_byte_generic_message(tmp_path):
    # 本 Python 上 NUL 位元組經 ast.parse 為 lineno None 的 SyntaxError
    # （或舊版 ValueError），兩路徑皆須泛化、不得出現 '（行 None）'
    (tmp_path / 'config.py').write_bytes(b'TARGET_PRICE = 4000\x00\n')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 解析失敗'
    assert '行 None' not in str(excinfo.value)


def test_r2_parse_config_py_syntax_error_still_reports_line(tmp_path):
    _write(tmp_path, 'config.py', 'TARGET_PRICE = =\n')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 解析失敗（行 1）'


# ---------- R3: compile() 有效性檢查 ----------

_R3_SECRET = 'R3_INVALID_SECRET_SENTINEL'

_R3_INVALID_CASES = [
    pytest.param(f'return 1  # {_R3_SECRET}\n', 1, id='module-return'),
    pytest.param(
        f'class C:\n    return 1  # {_R3_SECRET}\n', 2, id='class-return'),
    pytest.param(f'break  # {_R3_SECRET}\n', 1, id='break-outside-loop'),
    pytest.param(
        f'def f():\n    continue  # {_R3_SECRET}\n', 2, id='continue-in-def'),
    pytest.param(f'yield 1  # {_R3_SECRET}\n', 1, id='module-yield'),
    pytest.param(f'await foo()  # {_R3_SECRET}\n', 1, id='module-await'),
    pytest.param(
        f'[x async for x in y]  # {_R3_SECRET}\n', 1, id='module-async-comp'),
    pytest.param(f'nonlocal x  # {_R3_SECRET}\n', 1, id='module-nonlocal'),
    pytest.param(
        f'def f():\n    from m import *  # {_R3_SECRET}\n', 2,
        id='import-star-in-def'),
    pytest.param(
        f'def f(a, a): pass  # {_R3_SECRET}\n', 1, id='duplicate-arg'),
]


@pytest.mark.parametrize('text,lineno', _R3_INVALID_CASES)
def test_r3_compile_invalid_forms_rejected_via_load(tmp_path, text, lineno):
    # ast.parse 接受但原生 import（compile）拒絕的形式：compile 有效性
    # 檢查須以相同行號拒絕，訊息 exact、cause None、哨兵不回顯
    _write(tmp_path, 'config.py', text)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == f'config.py 解析失敗（行 {lineno}）'
    assert excinfo.value.__cause__ is None
    assert _R3_SECRET not in str(excinfo.value)


def test_r3_compile_invalid_form_rejected_via_convert_without_dst(tmp_path):
    src = _write(tmp_path, 'config.py', f'return 1  # {_R3_SECRET}\n')
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert str(excinfo.value) == 'config.py 解析失敗（行 1）'
    assert excinfo.value.__cause__ is None
    assert _R3_SECRET not in str(excinfo.value)
    assert not dst.exists()


def test_r3_class_body_global_annassign_compile_rejected(tmp_path):
    # R1 時此形式（類別本體 global + 帶值 AnnAssign）以 AST 掃描
    # blocked 處理；CPython compile 期即 SyntaxError（annotated
    # name can't be global），R3 有效性檢查後改於解析階段拒絕，
    # load 與 convert 皆然（convert 不產生目標檔）
    src = _write(
        tmp_path, 'config.py',
        'TARGET_PRICE = 4000\n'
        'class _C:\n'
        '    global TARGET_PRICE\n'
        '    TARGET_PRICE: int = 4200\n')
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 解析失敗（行 4）'
    assert excinfo.value.__cause__ is None
    dst = tmp_path / 'config.json'
    with pytest.raises(SettingsError) as excinfo:
        convert_config_py_to_json(src, dst)
    assert str(excinfo.value) == 'config.py 解析失敗（行 4）'
    assert not dst.exists()


@pytest.mark.parametrize('text', [
    # walrus（模組層裸 walrus、未知目標名不阻擋）
    'TARGET_PRICE = 4000\n(_x := 1)\n',
    # match + walrus subject
    'TARGET_PRICE = 4000\n_w = 1\nmatch (_v := _w):\n'
    '    case 1:\n        pass\n    case _:\n        pass\n',
    # match + walrus case guard
    'TARGET_PRICE = 4000\n_w = 1\nmatch _w:\n'
    '    case _v if (_v := _w):\n        pass\n    case _:\n        pass\n',
    # async def 內 yield + await
    'TARGET_PRICE = 4000\nasync def f():\n    await g()\n    yield 1\n',
    # 迴圈內 break／continue
    'TARGET_PRICE = 4000\nfor _i in []:\n    break\nwhile False:\n'
    '    continue\n',
])
def test_r3_compile_valid_forms_load(tmp_path, text):
    _write(tmp_path, 'config.py', text)
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert settings.source == 'py'


def test_r3_compile_does_not_execute_module_level_div_zero(tmp_path):
    # compile 僅檢查、不執行：模組層 1/0 運算式不得引發 ZeroDivisionError
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n1/0\n')
    assert load_settings(tmp_path).TARGET_PRICE == 4000


@pytest.mark.parametrize('exc_type', [RecursionError, MemoryError, ValueError])
def test_r3_compile_stage_recursion_memory_value_becomes_generic(
        tmp_path, monkeypatch, exc_type):
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')

    def _raise_compile(*args, **kwargs):
        raise exc_type(_R3_SECRET)

    monkeypatch.setattr(
        settings_loader, 'compile', _raise_compile, raising=False)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 解析失敗'
    assert excinfo.value.__cause__ is None
    assert _R3_SECRET not in str(excinfo.value)


def test_r3_x_is_1_loads_without_syntax_warning(tmp_path):
    # compile 的 SyntaxWarning（``x is 1``）須在載入器內抑制，不外洩
    _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\nx is 1\n')
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter('always')
        settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert not any(
        issubclass(item.category, SyntaxWarning) for item in recorded)


def test_r3_invalid_escape_loads_without_warnings(tmp_path):
    # parse 階段無效逸出警告（``\d``，Python <3.12 為
    # DeprecationWarning、3.12+ 為 SyntaxWarning）同須在載入器內
    # 抑制：該警告會顯示原始碼行（echo 側信道），載入器須完全靜默。
    # 原始位元組寫入，確保原始碼含字面 backslash-d
    (tmp_path / 'config.py').write_bytes(
        b"FROM_CITY = '\\d'\nTARGET_PRICE = 4000\n")
    with warnings.catch_warnings(record=True) as recorded:
        warnings.simplefilter('always')
        settings = load_settings(tmp_path)
    assert settings.FROM_CITY == '\\d'
    assert settings.TARGET_PRICE == 4000
    assert not recorded


# ---------- R3: PEP 263 編碼宣告閘 ----------

_R3_COOKIE_SECRET = 'R3_COOKIE_SECRET_SENTINEL'
_R3_COOKIE_MSG = 'config.py 含非 UTF-8 編碼宣告，拒絕載入'

_R3_COOKIE_REJECT_CASES = [
    pytest.param(
        ("# -*- coding: latin-1 -*-\nTARGET_PRICE = 4000\n"
         f"FROM_CITY = '{_R3_COOKIE_SECRET}'\n").encode('utf-8'),
        'latin-1', id='latin1-emacs-form'),
    pytest.param(
        ("# coding: latin-1\nTARGET_PRICE = 4000\n"
         f"FROM_CITY = '{_R3_COOKIE_SECRET}'\n").encode('utf-8'),
        'latin-1', id='latin1-plain'),
    # 分歧案例：實體為 UTF-8 位元組但宣告 latin-1（原生 import 會以
    # latin-1 解出亂碼字串），拒絕載避免讀到與宣告解碼不同的值
    pytest.param(
        ("# coding: latin-1\nFROM_CITY = '台北'\n"
         'TARGET_PRICE = 4000\n').encode('utf-8'),
        'latin-1', id='latin1-cookie-utf8-bytes'),
    pytest.param(
        ("#!/usr/bin/env python\n# coding: latin-1\n"
         'TARGET_PRICE = 4000\n').encode('utf-8'),
        'latin-1', id='shebang-plus-latin1-line2'),
    pytest.param(
        ("\n# coding: latin-1\nTARGET_PRICE = 4000\n").encode('utf-8'),
        'latin-1', id='blank-plus-latin1-line2'),
    pytest.param(
        b'\xef\xbb\xbf# coding: latin-1\nTARGET_PRICE = 4000\n',
        'latin-1', id='bom-plus-latin1'),
    # BOM + utf-8 家族非 utf-8-sig 正規化拼寫：tokenize._get_normal_name
    # 僅把 utf-8／utf-8-* 拼寫正規化為 'utf-8'，BOM 分支要求恰為此值，
    # 故 cp65001／UTF8／utf8 於原始位元組上令 detect_encoding 抛
    # SyntaxError（原生 compile(bytes) 同樣以 encoding problem 拒絕；
    # 本機實測與 py3.12 審查結論一致），閘門須以宣告訊息拒絕、不得因
    # utf8 家族而接受（無 BOM 時三者 canonical 為 utf-8 照常接受，
    # 見下方接受案例）
    pytest.param(
        b'\xef\xbb\xbf# coding: cp65001\nTARGET_PRICE = 4000\n'
        + f"FROM_CITY = '{_R3_COOKIE_SECRET}'\n".encode('utf-8'),
        'cp65001', id='bom-plus-cp65001'),
    pytest.param(
        b'\xef\xbb\xbf# coding: UTF8\nTARGET_PRICE = 4000\n'
        + f"FROM_CITY = '{_R3_COOKIE_SECRET}'\n".encode('utf-8'),
        'UTF8', id='bom-plus-UTF8'),
    pytest.param(
        b'\xef\xbb\xbf# coding: utf8\nTARGET_PRICE = 4000\n'
        + f"FROM_CITY = '{_R3_COOKIE_SECRET}'\n".encode('utf-8'),
        'utf8', id='bom-plus-utf8'),
    pytest.param(
        ("# coding: bogus-xyz\nTARGET_PRICE = 4000\n").encode('utf-8'),
        'bogus-xyz', id='bogus-encoding'),
    pytest.param(
        ("# coding: utf8sig\nTARGET_PRICE = 4000\n").encode('utf-8'),
        'utf8sig', id='utf8sig-unknown-encoding'),
    # ascii 宣告刻意 fail-closed 拒絕（canonical ascii 不在接受集）
    pytest.param(
        ("# coding: ascii\nTARGET_PRICE = 4000\n").encode('utf-8'),
        'ascii', id='ascii-cookie-fail-closed'),
]


@pytest.mark.parametrize('data,cookie_token', _R3_COOKIE_REJECT_CASES)
def test_r3_non_utf8_cookie_rejected(tmp_path, data, cookie_token):
    (tmp_path / 'config.py').write_bytes(data)
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == _R3_COOKIE_MSG
    assert excinfo.value.__cause__ is None
    # 編碼名與檔案內容哨兵皆不回顯（訊息 exact 即已保證編碼名不回顯，
    # 此處另顯式釘住 cookie 字面與 sentinel／非 ASCII 值）
    assert cookie_token not in str(excinfo.value)
    assert _R3_COOKIE_SECRET not in str(excinfo.value)
    assert '台北' not in str(excinfo.value)


_R3_COOKIE_ACCEPT_CASES = [
    pytest.param(b'# coding: utf-8\nTARGET_PRICE = 4000\n', id='utf-8'),
    pytest.param(b'# coding: utf8\nTARGET_PRICE = 4000\n', id='utf8'),
    pytest.param(b'# coding: UTF8\nTARGET_PRICE = 4000\n', id='UTF8'),
    pytest.param(b'# coding: utf-8-sig\nTARGET_PRICE = 4000\n', id='utf-8-sig'),
    pytest.param(b'# coding: cp65001\nTARGET_PRICE = 4000\n', id='cp65001'),
    pytest.param(b'TARGET_PRICE = 4000\n', id='no-cookie'),
    pytest.param(
        b'\xef\xbb\xbf# coding: utf-8\nTARGET_PRICE = 4000\n',
        id='bom-plus-utf8-cookie'),
    # BOM + utf-8-sig 宣告：detect_encoding 回傳 utf-8-sig（接受集內）
    pytest.param(
        b'\xef\xbb\xbf# coding: utf-8-sig\nTARGET_PRICE = 4000\n',
        id='bom-plus-utf-8-sig-cookie'),
    pytest.param(
        b'#!/usr/bin/env python\nTARGET_PRICE = 4000\n', id='shebang-only'),
    # 以下為區分案例：cookie 出現在前兩行之外、或只是字串內容時，
    # detect_encoding 與原生 import 同樣忽略，須接受（不得誤拒）
    pytest.param(
        b'TARGET_PRICE = 4000\n# coding: latin-1\n',
        id='code-line1-cookie-line2-ignored'),
    pytest.param(
        b'"""\n# coding: latin-1\n"""\nTARGET_PRICE = 4000\n',
        id='cookie-inside-docstring'),
    pytest.param(
        b'"# coding: latin-1"\nTARGET_PRICE = 4000\n',
        id='quoted-cookie-string'),
    pytest.param(
        b'\n\n# coding: latin-1\nTARGET_PRICE = 4000\n',
        id='blank-blank-cookie-line3'),
]


@pytest.mark.parametrize('data', _R3_COOKIE_ACCEPT_CASES)
def test_r3_utf8_family_and_ignored_cookies_accepted(tmp_path, data):
    (tmp_path / 'config.py').write_bytes(data)
    assert load_settings(tmp_path).TARGET_PRICE == 4000


def test_r3_latin1_cookie_with_real_latin1_bytes_rejected_at_cookie_gate(tmp_path):
    # 限制 pin 更新：宣告 latin-1 且字串含真 latin-1 位元組（0xE9）時，
    # cookie 閘改於原始位元組上先行判定（detect_encoding 回傳
    # iso-8859-1、canonical 不在接受集），改以宣告訊息拒絕，不再於
    # utf-8-sig 解碼階段以「無法讀取」失敗（閘門先於解碼的刻意變更；
    # 以宣告編碼解碼原文本體仍不在本閘範圍）
    (tmp_path / 'config.py').write_bytes(
        b"# coding: latin-1\nFROM_CITY = 'caf\xe9'\nTARGET_PRICE = 4000\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == _R3_COOKIE_MSG
    assert excinfo.value.__cause__ is None
    assert 'latin-1' not in str(excinfo.value)


def test_r3_latin1_bytes_without_cookie_fails_at_decode_stage(tmp_path):
    # 無宣告的真 latin-1 位元組（0xE9）：detect_encoding 對前兩行
    # 無法以預設 utf-8 解碼抛 invalid-or-missing，閘門延至 utf-8-sig
    # 解碼階段以「無法讀取」拒絕（保留讀取階段既有 pin，非宣告問題）
    (tmp_path / 'config.py').write_bytes(
        b"FROM_CITY = 'caf\xe9'\nTARGET_PRICE = 4000\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 無法讀取'
    assert excinfo.value.__cause__ is None


def test_r3_nul_with_latin1_cookie_skips_gate_to_generic_parse_failure(tmp_path):
    # 原始位元組含 NUL 時跳過 cookie 閘（保留 R2 pin）：latin-1 宣告
    # 不於此處以宣告訊息拒絕，解碼後由 parse 路徑泛化為通用解析失敗
    (tmp_path / 'config.py').write_bytes(
        b"# coding: latin-1\nTARGET_PRICE = 4000\n\x00\n")
    with pytest.raises(SettingsError) as excinfo:
        load_settings(tmp_path)
    assert str(excinfo.value) == 'config.py 解析失敗'
    assert excinfo.value.__cause__ is None


def test_r3_cookie_text_in_json_string_value_unaffected(tmp_path):
    # cookie 閘僅適用 config.py；JSON 字串值含 'coding: latin-1' 照常載入
    _write_json(tmp_path, {
        'TARGET_PRICE': 4000, 'FROM_CITY': 'coding: latin-1'})
    settings = load_settings(tmp_path)
    assert settings.source == 'json'
    assert settings.FROM_CITY == 'coding: latin-1'


# ---------- R3: Windows 契約（O_BINARY） ----------

def test_r3_read_flags_include_o_binary_via_injection(
        tmp_path, monkeypatch):
    # 行為注入：以 spare 高位元假旗標取代 os.O_BINARY（各平台皆可跑，
    # 無 skip），包裝 os.open 記錄旗標並剝除假位元後委派真實開啟；
    # py 與 json 兩路徑皆須帶 O_BINARY 與 O_RDONLY
    fake_binary = 1 << 30
    recorded = []
    real_open = os.open

    def _recording_open(path, flags, *args, **kwargs):
        recorded.append(flags)
        return real_open(path, flags & ~fake_binary, *args, **kwargs)

    monkeypatch.setattr(os, 'O_BINARY', fake_binary, raising=False)
    monkeypatch.setattr(os, 'open', _recording_open)

    _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000\n')
    assert load_settings(tmp_path).TARGET_PRICE == 4000
    assert recorded
    assert any(flags & fake_binary for flags in recorded)
    assert all(flags & os.O_RDONLY == os.O_RDONLY for flags in recorded)

    recorded.clear()
    _write_json(tmp_path, {'TARGET_PRICE': 2222})
    assert load_settings(tmp_path).TARGET_PRICE == 2222
    assert recorded
    assert any(flags & fake_binary for flags in recorded)
    assert all(flags & os.O_RDONLY == os.O_RDONLY for flags in recorded)


def test_r3_o_binary_source_pin_via_getattr():
    source_text = open(
        os.path.join(ROOT, 'settings_loader.py'), encoding='utf-8').read()
    assert "getattr(os, 'O_BINARY', 0)" in source_text


def test_r3_crlf_config_py_loads_identical_values(tmp_path):
    crlf = (tmp_path / 'crlf')
    crlf.mkdir()
    (crlf / 'config.py').write_bytes(
        b"TARGET_PRICE = 4000\r\nFROM_CITY = 'TPE'\r\n"
        b"RESOURCE_TYPES = ['Ct', 'EzTravel']\r\n")
    lf = (tmp_path / 'lf')
    lf.mkdir()
    (lf / 'config.py').write_bytes(
        b"TARGET_PRICE = 4000\nFROM_CITY = 'TPE'\n"
        b"RESOURCE_TYPES = ['Ct', 'EzTravel']\n")
    assert load_settings(crlf) == load_settings(lf)


# ---------- R3-2: TARGET_PRICE 整數值 float 遷移往返 ----------

def test_r3_2_convert_target_1e23_writes_exact_binary64_int(tmp_path):
    # 1e23 的 binary64 精確值非 10**23：convert 寫其精確整數，
    # 不寫 float repr 的近似十進位 token，reload 快照數值等值
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 1e23\n')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    text = dst.read_text(encoding='utf-8')
    assert '1e+23' not in text
    loaded = json.loads(text)['TARGET_PRICE']
    assert loaded == int(1e23)
    assert loaded == 99999999999999991611392
    assert type(loaded) is int
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == int(1e23)
    assert settings.TARGET_PRICE == 1e23
    assert type(settings.TARGET_PRICE) is int


def test_r3_2_convert_target_integral_float_writes_int_token(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000.0\n')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    text = dst.read_text(encoding='utf-8')
    assert '"TARGET_PRICE": 4000' in text
    assert '4000.0' not in text
    loaded = json.loads(text)['TARGET_PRICE']
    assert loaded == 4000
    assert type(loaded) is int
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000
    assert type(settings.TARGET_PRICE) is int


def test_r3_2_convert_target_nonintegral_float_unchanged(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 4000.5\n')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    text = dst.read_text(encoding='utf-8')
    assert '"TARGET_PRICE": 4000.5' in text
    loaded = json.loads(text)['TARGET_PRICE']
    assert loaded == 4000.5
    assert type(loaded) is float
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 4000.5
    assert type(settings.TARGET_PRICE) is float


def test_r3_2_convert_request_delay_integral_float_stays_float(tmp_path):
    # REQUEST_DELAY_SECONDS 不套用 TARGET_PRICE 的整數值正規化，
    # 恆以 float token 寫出、reload 亦為 float
    src = _write(
        tmp_path, 'config.py',
        'TARGET_PRICE = 4000\nREQUEST_DELAY_SECONDS = 2.0\n')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    text = dst.read_text(encoding='utf-8')
    assert '"REQUEST_DELAY_SECONDS": 2.0' in text
    loaded = json.loads(text)['REQUEST_DELAY_SECONDS']
    assert loaded == 2.0
    assert type(loaded) is float
    settings = load_settings(tmp_path)
    assert settings.REQUEST_DELAY_SECONDS == 2.0
    assert type(settings.REQUEST_DELAY_SECONDS) is float


def test_r3_2_convert_target_negative_zero_writes_int_zero(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = -0.0\n')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    text = dst.read_text(encoding='utf-8')
    assert '"TARGET_PRICE": 0' in text
    assert '-0.0' not in text
    loaded = json.loads(text)['TARGET_PRICE']
    assert loaded == 0
    assert type(loaded) is int
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == 0
    assert type(settings.TARGET_PRICE) is int


def test_r3_2_convert_target_huge_integral_float_writes_exact_int(tmp_path):
    src = _write(tmp_path, 'config.py', 'TARGET_PRICE = 1e308\n')
    dst = tmp_path / 'config.json'
    convert_config_py_to_json(src, dst)
    text = dst.read_text(encoding='utf-8')
    assert '1e+308' not in text
    loaded = json.loads(text)['TARGET_PRICE']
    assert loaded == int(1e308)
    assert len(str(loaded)) == 309
    assert type(loaded) is int
    assert loaded.bit_length() < 4096
    settings = load_settings(tmp_path)
    assert settings.TARGET_PRICE == int(1e308)
    assert type(settings.TARGET_PRICE) is int


@pytest.mark.parametrize("field,value", [
    ("SCHEDULE_JITTER_ENABLED", 1), ("REQUEST_JITTER_ENABLED", "true"),
    ("SCHEDULE_JITTER_RATIO", -0.01), ("SCHEDULE_JITTER_RATIO", 0.251),
    ("SCHEDULE_JITTER_MAX_SECONDS", 3601), ("REQUEST_DELAY_MIN_SECONDS", 0.29),
    ("REQUEST_DELAY_MAX_SECONDS", 61), ("REQUEST_DELAY_MAX_SECONDS", float("nan")),
])
def test_jitter_settings_reject_invalid_values(field, value):
    with pytest.raises(SettingsError):
        Settings(source="json", **{field: value})


def test_jitter_settings_reject_reversed_delay_range():
    with pytest.raises(SettingsError):
        Settings(source="json", REQUEST_DELAY_MIN_SECONDS=2, REQUEST_DELAY_MAX_SECONDS=1)
