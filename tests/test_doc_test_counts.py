# -*- coding: utf-8 -*-
"""文件測試數守門 meta-test（#11 test-infra）。

計數方式：在子行程以 ``python -m pytest --collect-only -q tests``
收集真實測試套件，解析 nodeid 行 ``tests/test_x.py::...`` 得到各檔
與總數。此法沿用 ``test_conftest_network_guard.py`` 的 inner-pytest
子行程模式，但不複製 conftest 到暫存目錄：本守門需要的是真實套件
的收集結果，直接在 repo 根目錄對 ``tests`` 收集即可；子行程收集
只 import、不執行測試，無遞迴執行本守門的問題，且結果與外層
pytest 收集器獨立、確定性。收集結果在行程內快取，三支測試共用
一次子行程收集。

README 含拆分後的 CLI 參考文件、開發指南及 CHANGELOG。
parser 只釘住「現行主張」句型（見 ``_extract_claims``）：README 的
測試段總數行、測試段單檔行、檔案結構樹行、changelog 的
``測試共``／V2.3 歷史 ``V2.3 時點共``，以及歷史註記內「已由現行 N 個取代」
的現行總數；SKILL 的測試段總數行、單檔行、changelog ``測試共`` 與
V2.3 歷史 ``V2.3 時點共 N 個測試``。V2.2／V2.1 時點數值（162／49 及其
各檔分解）不屬現行主張，parser 刻意不匹配其句型。

本檔僅供 pytest 執行（``__main__`` 轉交 ``pytest.main``，比照
``test_conftest_network_guard.py``）：
    python -m pytest tests/test_doc_test_counts.py -q
子行程收集不依賴外層 pytest 的 runner 狀態，獨立執行與完整套件
執行應得到相同收集結果。
"""
from collections import Counter
import os
from pathlib import Path
import re
import subprocess
import sys

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(_TESTS_DIR)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
if 'config' not in sys.modules:
    try:
        import conftest  # noqa: F401
    except Exception:
        pass

_COLLECTED_CACHE = None

_TOTAL_LIST_PATTERNS = {
    'README.md': (
        ('test-section-total', re.compile(r'組合執行全部測試，共 (\d+) 個（([^）]*)）')),
        ('v23-historical-total-list', re.compile(r'V2\.3 時點共 (\d+) 個（([^）]*)）')),
        ('legacy-current-total-list', re.compile(r'現行共 (\d+) 個（([^）]*)）')),
        ('changelog-unreleased-total', re.compile(r'測試共 (\d+) 個（([^）]*)）')),
    ),
    'SKILL.md': (
        ('test-section-total', re.compile(r'python -m pytest tests\s+# 共 (\d+) 個（([^）]*)）')),
        ('changelog-unreleased-total', re.compile(r'測試共 (\d+) 個（([^）]*)）')),
    ),
}
_TOTAL_ONLY_PATTERNS = {
    'README.md': (),
    'SKILL.md': (
        ('v23-historical-total', re.compile(r'V2\.3 時點共 (\d+) 個測試')),
        ('legacy-current-total', re.compile(r'測試 (\d+) 個。')),
    ),
}
_PARTIAL_LIST_POLICIES = {
    ('README.md', 'changelog-unreleased', 'changelog-unreleased-total'),
    ('SKILL.md', 'changelog-unreleased', 'changelog-unreleased-total'),
}
_EXPECTED_PARTIAL_TEST_FILES = frozenset({
    'test_scraper', 'test_request_ledger', 'test_run_schedule',
    'test_state_util', 'test_price_rules',
})
_EXPECTED_README_INDIVIDUAL_COMMANDS = frozenset({
    'test_request_ledger', 'test_budget_policy', 'test_state_util', 'test_ignore_rules',
    'test_telegram_flow', 'test_conftest_network_guard',
    'test_doc_test_counts', 'test_check_lock', 'test_ci_compileall',
    'test_domain_models', 'test_settings_loader', 'test_notification_util',
    'test_sanitize_util', 'test_price_rules', 'test_cli_settings', 'test_timing_policy',
    'test_jitter_integration',
})
_HISTORICAL_POLICIES = {
    ('README.md', 'changelog-v2.3', 'v23-historical-total-list'),
    ('SKILL.md', 'changelog-v2.3', 'v23-historical-total'),
}
_EXPECTED_CLAIM_OCCURRENCES = {
    ('README.md', 'test-section', 'test-section-total'): 1,
    ('README.md', 'test-section', 'individual-command'): 17,
    ('README.md', 'other', 'file-structure'): 19,
    ('README.md', 'changelog-unreleased', 'changelog-unreleased-total'): 1,
    ('README.md', 'changelog-v2.3', 'v23-historical-total-list'): 1,
    ('README.md', 'changelog-v2.2', 'replaced-by-current'): 1,
    ('README.md', 'changelog-v2.1', 'replaced-by-current'): 1,
    ('SKILL.md', 'test-section', 'test-section-total'): 1,
    ('SKILL.md', 'test-section', 'individual-command'): 19,
    ('SKILL.md', 'changelog-unreleased', 'changelog-unreleased-total'): 1,
    ('SKILL.md', 'changelog-v2.3', 'v23-historical-total'): 1,
    ('SKILL.md', 'changelog-v2.2', 'replaced-by-current'): 1,
    ('SKILL.md', 'changelog-v2.1', 'replaced-by-current'): 1,
}


def _claim_mode(doc_name, section, label):
    """依文件、章節及句型標籤決定完整或 partial policy。"""
    return 'partial' if (doc_name, section, label) in _PARTIAL_LIST_POLICIES else 'full'


def _is_historical_claim(doc_name, section, label):
    return (doc_name, section, label) in _HISTORICAL_POLICIES


def _section_contexts(doc_name, lines):
    """Yield each line's Markdown section, including changelog version entries."""
    headings = []
    changelog_entry = None
    fence = None
    current_section = 'other'
    for line in lines:
        if fence is not None:
            close_match = re.match(r'^ {0,3}(`{3,}|~{3,})[ \t]*$', line)
            if (close_match is not None
                    and close_match.group(1)[0] == fence[0]
                    and len(close_match.group(1)) >= fence[1]):
                fence = None
            yield current_section
            continue

        fence_match = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        if fence_match is not None:
            marker, info = fence_match.groups()
            if marker[0] != '`' or '`' not in info:
                fence = (marker[0], len(marker))
                yield current_section
                continue

        heading = re.match(r'^\s*(#{1,6})\s+(.+?)\s*#*\s*$', line)
        if heading is not None:
            level = len(heading.group(1))
            title = heading.group(2).strip()
            headings = [(depth, value) for depth, value in headings if depth < level]
            headings.append((level, title))
            changelog_entry = None

        is_changelog = any(
            re.search(r'changelog', value, re.IGNORECASE)
            for _, value in headings)
        if doc_name == 'SKILL.md' and is_changelog:
            entry = re.match(
                r'^\s*-\s+\*\*(Unreleased|V[0-9]+(?:\.[0-9]+)*)\b',
                line, re.IGNORECASE)
            if entry is not None:
                changelog_entry = entry.group(1).casefold()

        if is_changelog:
            titles = [value for _, value in headings]
            version = changelog_entry
            for title in reversed(titles):
                if re.search(r'\bUnreleased\b', title, re.IGNORECASE):
                    version = 'unreleased'
                    break
                version_match = re.search(
                    r'\bV([0-9]+(?:\.[0-9]+)*)\b', title, re.IGNORECASE)
                if version_match is not None:
                    version = f'v{version_match.group(1)}'
                    break
            if version is None:
                section = 'changelog'
            else:
                section = f'changelog-{version}'
        elif any(re.search(r'測試|test', value, re.IGNORECASE) for _, value in headings):
            section = 'test-section'
        else:
            section = 'other'
        current_section = section
        yield current_section


def _counts_from_nodeids(lines):
    """依完整相對路徑計數；不同路徑不可折疊成相同 basename。"""
    counts = {}
    paths_by_name = {}
    for raw_line in lines:
        line = raw_line.strip().replace('\\', '/')
        file_part, sep, _ = line.partition('::')
        if not sep or not file_part.endswith('.py'):
            continue
        relative_path = os.path.normpath(file_part).replace('\\', '/')
        name = os.path.splitext(os.path.basename(relative_path))[0]
        previous_path = paths_by_name.setdefault(name, relative_path)
        assert previous_path == relative_path, (
            f'不同測試檔路徑 basename 衝突：{name} ({previous_path!r}、'
            f'{relative_path!r})')
        counts[name] = counts.get(name, 0) + 1
    return counts


def _collected_counts():
    """以子行程 collect-only 收集真實套件，回傳 ``(總數, {檔名前綴: 數})``。"""
    global _COLLECTED_CACHE
    if _COLLECTED_CACHE is not None:
        return _COLLECTED_CACHE
    result = subprocess.run(
        [sys.executable, '-m', 'pytest', '--collect-only', '-q',
         '-p', 'no:cacheprovider', 'tests'],
        cwd=ROOT, capture_output=True, text=True, encoding='utf-8',
        errors='replace', timeout=180,
        env=_collection_environment())
    assert result.returncode == 0, (
        f'inner collect-only 失敗（rc={result.returncode}）\n{result.stdout}\n{result.stderr}')
    counts = _counts_from_nodeids(result.stdout.splitlines())
    total = sum(counts.values())
    assert total > 0, f'inner collect-only 未收集到任何測試\n{result.stdout}'
    summary = re.search(r'(\d+) tests collected', result.stdout)
    assert summary is not None, (
        f'collect-only 輸出缺少「N tests collected」總結行（無法交叉核對）\n{result.stdout}')
    assert int(summary.group(1)) == total, (
        f'collect-only 總結人數 {summary.group(1)} 與 nodeid 解析 {total} 不一致')
    _COLLECTED_CACHE = (total, counts)
    return _COLLECTED_CACHE


def _collection_environment(parent_env=None):
    """Collect-only 子行程不繼承外部 pytest plugin／CLI 覆寫。"""
    env = dict(os.environ if parent_env is None else parent_env)
    env.pop('PYTEST_PLUGINS', None)
    env['PYTEST_ADDOPTS'] = ''
    env['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] = '1'
    return env


def _parse_per_file_list(content, *, allow_partial=False):
    """完整解析各檔 token，保留順序並拒絕重複或未消耗文字。"""
    text = content.strip()
    if allow_partial:
        suffix = re.search(r'(?:^|\s+)等$', text)
        if suffix is not None:
            text = text[:suffix.start()].rstrip()

    items = []
    seen = set()
    position = 0
    while position < len(text):
        while position < len(text) and text[position].isspace():
            position += 1
        match = re.match(
            r'(`(?P<quoted>test_\w+)`|(?P<plain>test_\w+))\s+([0-9]+)',
            text[position:])
        if match is None:
            fragment = text[position:position + 32]
            raise ValueError(f'無法解析清單 token：{fragment!r}')
        name = match.group('quoted') or match.group('plain')
        count = int(match.group(4))
        if name in seen:
            raise ValueError(f'清單 basename 重複：{name}')
        seen.add(name)
        items.append((name, count))
        position += match.end()

        while position < len(text) and text[position].isspace():
            position += 1
        if position == len(text):
            break
        if text[position] not in '+、':
            fragment = text[position:position + 32]
            raise ValueError(f'預期清單分隔符「+」或「、」，實際為：{fragment!r}')
        position += 1
        while position < len(text) and text[position].isspace():
            position += 1
        if position == len(text):
            raise ValueError('清單分隔符後缺少檔案項目')

    if not items:
        raise ValueError('清單至少需要一個合法檔案項目')
    return items


def _extract_claims_from_lines(doc_name, lines):
    """從文件行萃取主張，並按章節套用現行／歷史句型政策。"""
    claims = []
    sections = _section_contexts(doc_name, lines)
    for lineno, (line, section) in enumerate(zip(lines, sections), 1):
        list_matches = [
            (label, match)
            for label, pattern in _TOTAL_LIST_PATTERNS[doc_name]
            for match in pattern.finditer(line)
        ]
        total_only_matches = [
            (label, match)
            for label, pattern in _TOTAL_ONLY_PATTERNS[doc_name]
            for match in pattern.finditer(line)
        ]
        replacements = list(re.finditer(r'已由現行 (\d+) 個取代', line))
        multiple_total_matches = (
            len(list_matches) + len(total_only_matches) + len(replacements) > 1)
        for label, match in list_matches:
            content = match.group(2)
            mode = _claim_mode(doc_name, section, label)
            malformed = None
            try:
                per_file = _parse_per_file_list(
                    content, allow_partial=(mode == 'partial'))
            except ValueError as exc:
                per_file = []
                malformed = f'清單格式錯誤：{exc}'
            if re.fullmatch(r'\s*。?\s*', line[match.end():]) is None:
                malformed = (
                    '總數主張後有不允許的尾隨文字'
                    if malformed is None else
                    f'{malformed}；總數主張後有不允許的尾隨文字'
                )
            if multiple_total_matches:
                malformed = (
                    '同一行不可有多個總數主張'
                    if malformed is None else
                    f'{malformed}；同一行不可有多個總數主張'
                )
            claims.append({
                'kind': 'total-list',
                'label': label,
                'line': lineno,
                'section': section,
                'total': int(match.group(1)),
                'per_file': per_file,
                'partial': mode == 'partial',
                'partial_marker': (
                    mode == 'partial'
                    and re.search(r'(?:^|\s+)等$', content.strip()) is not None),
                'historical': _is_historical_claim(doc_name, section, label),
                'malformed': malformed,
            })
        for label, match in total_only_matches:
            claims.append({
                'kind': 'total-only',
                'label': label,
                'line': lineno,
                'section': section,
                'total': int(match.group(1)),
                'per_file': {},
                'partial': False,
                'historical': _is_historical_claim(doc_name, section, label),
                'malformed': (
                    '同一行不可有多個總數主張' if multiple_total_matches else None
                ),
            })
        for replaced in replacements:
            claims.append({
                'kind': 'total-only',
                'label': 'replaced-by-current',
                'line': lineno,
                'section': section,
                'total': int(replaced.group(1)),
                'per_file': {},
                'partial': False,
                'historical': False,
                'malformed': (
                    '同一行不可有多個總數主張'
                    if multiple_total_matches else None
                ),
            })
        individual = re.match(r'\s*python (?:-m pytest )?tests/(test_\w+)\.py\b', line)
        if individual is not None:
            claimed_values = re.findall(r'(\d+) 個', line)
            malformed = None
            per_file = {}
            if len(claimed_values) == 1:
                per_file = {individual.group(1): int(claimed_values[0])}
            else:
                malformed = (
                    f'單檔行應恰有 1 個「N 個」主張，實際找到 {claimed_values}')
            claims.append({
                'kind': 'individual',
                'label': 'individual-command',
                'line': lineno,
                'section': section,
                'total': None,
                'per_file': list(per_file.items()),
                'partial': False,
                'historical': False,
                'malformed': malformed,
            })
        if doc_name == 'README.md':
            tree = re.match(
                r'\s*[├└]── tests/(test_\w+)\.py # .*?(\d+) 個）\s*$', line)
            if tree is not None:
                claims.append({
                    'kind': 'tree',
                    'label': 'file-structure',
                    'line': lineno,
                    'section': section,
                    'total': None,
                    'per_file': [(tree.group(1), int(tree.group(2)))],
                    'partial': False,
                    'historical': False,
                    'malformed': None,
                })
    return claims


def _document_parts(doc_name):
    """保留 README 拆分前的檢查範圍，並讓每個檔案獨立解析 Markdown。"""
    paths = (
        'README.md', 'docs/cli-reference.md', 'docs/cli-notifications.md',
        'docs/development.md', 'docs/cli-maintenance.md', 'CHANGELOG.md',
    ) if doc_name == 'README.md' else (doc_name,)
    for path in paths:
        yield path, Path(ROOT, path).read_text(encoding='utf-8')


def _document_text(doc_name):
    return '\n'.join(text for _, text in _document_parts(doc_name))


def _extract_claims(doc_name):
    """萃取現行與釘住的歷史主張，保留實際來源檔、行號和句型標籤。"""
    claims = []
    for path, text in _document_parts(doc_name):
        for claim in _extract_claims_from_lines(doc_name, text.splitlines()):
            claims.append({**claim, 'path': path})
    return claims


def _check_claims(doc_name, claims, actual_total, actual_counts, complete_kinds=()):
    mismatches = []
    for claim in claims:
        prefix = f"{claim.get('path', doc_name)}:{claim['line']} [{claim['label']}]"
        if claim['malformed'] is not None:
            mismatches.append(f'{prefix} {claim["malformed"]}（claimed vs actual 無法比對）')
            continue
        historical = claim.get('historical', False)
        if (claim['total'] is not None and not historical
                and claim['total'] != actual_total):
            mismatches.append(
                f"{prefix} total claimed={claim['total']} actual={actual_total}")
        per_file = dict(claim['per_file'])
        if not historical:
            for name, claimed in claim['per_file']:
                actual = actual_counts.get(name)
                if actual is None:
                    mismatches.append(
                        f'{prefix} {name} claimed={claimed} actual=<無此測試檔>')
                elif claimed != actual:
                    mismatches.append(
                        f'{prefix} {name} claimed={claimed} actual={actual}')
        if claim['kind'] == 'total-list' and claim['partial'] and not per_file:
            mismatches.append(f'{prefix} partial 清單至少需要一個合法檔案項目')
        if claim['kind'] == 'total-list' and not claim['partial']:
            if not historical:
                missing = sorted(set(actual_counts) - set(per_file))
                extra = sorted(set(per_file) - set(actual_counts))
                for name in missing:
                    mismatches.append(
                        f'{prefix} {name} claimed=<缺漏> actual={actual_counts[name]}')
                for name in extra:
                    mismatches.append(
                        f'{prefix} {name} claimed={per_file[name]} actual=<無此測試檔>')
            listed_sum = sum(per_file.values())
            if listed_sum != claim['total']:
                mismatches.append(
                    f'{prefix} 全清單加總 claimed={listed_sum} '
                    f"total-claimed={claim['total']} actual_total={actual_total}")
    for kind in complete_kinds:
        claimed_per_file = {}
        for claim in claims:
            if claim['kind'] == kind:
                claimed_per_file.update(claim['per_file'])
        for name in sorted(set(actual_counts) - set(claimed_per_file)):
            mismatches.append(
                f'{doc_name} [{kind} completeness] {name} '
                f'claimed=<缺漏> actual={actual_counts[name]}')
        for name in sorted(set(claimed_per_file) - set(actual_counts)):
            mismatches.append(
                f'{doc_name} [{kind} completeness] {name} '
                f'claimed={claimed_per_file[name]} actual=<無此測試檔>')
    return mismatches


def _check_readme_individual_commands(claims):
    """README 的 14 條精選單檔指令須唯一且恰為預期子集。"""
    names = [
        name
        for claim in claims if claim['kind'] == 'individual'
        for name, _count in claim['per_file']
    ]
    mismatches = []
    duplicate_names = sorted(
        name for name, count in Counter(names).items() if count > 1)
    if duplicate_names:
        mismatches.append(f'README 單檔命令有重複檔案：{duplicate_names}')
    missing_names = sorted(_EXPECTED_README_INDIVIDUAL_COMMANDS - set(names))
    extra_names = sorted(set(names) - _EXPECTED_README_INDIVIDUAL_COMMANDS)
    for name in missing_names:
        mismatches.append(f'README 單檔命令缺漏：{name}')
    for name in extra_names:
        mismatches.append(f'README 有非預期單檔命令：{name}')
    return mismatches


def _assert_raises(error_type, callback, description):
    try:
        callback()
    except error_type:
        return
    raise AssertionError(f'{description} 未被拒絕')


def _assert_parser_contract():
    collection_env = _collection_environment({
        'PYTEST_PLUGINS': 'untrusted_plugin',
        'PYTEST_ADDOPTS': '--untrusted-option',
        'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '0',
        'PATH': 'preserved',
    })
    assert 'PYTEST_PLUGINS' not in collection_env
    assert collection_env['PYTEST_ADDOPTS'] == ''
    assert collection_env['PYTEST_DISABLE_PLUGIN_AUTOLOAD'] == '1'
    assert collection_env['PATH'] == 'preserved'

    # README 的命令清單故意不含大型 scraper／scheduler 檔案；不可只釘
    # 14 行數量，否則複製另一條正確命令即可取代遺失的命令。
    readme_lines = _document_text('README.md').splitlines()
    state_command = next(
        index for index, line in enumerate(readme_lines)
        if 'python tests/test_state_util.py' in line)
    ignore_command_line = next(
        line for line in readme_lines
        if 'python tests/test_ignore_rules.py' in line)
    duplicated_commands = list(readme_lines)
    duplicated_commands[state_command] = ignore_command_line
    duplicated_claims = _extract_claims_from_lines(
        'README.md', duplicated_commands)
    _assert_claim_occurrences(
        'README.md', duplicated_claims, _EXPECTED_CLAIM_OCCURRENCES)
    duplicated_mismatches = _check_readme_individual_commands(duplicated_claims)
    assert duplicated_mismatches, (
        'README 有效單檔命令被另一條有效命令取代仍通過守門')

    omitted_commands = list(readme_lines)
    omitted_commands.pop(state_command)
    omitted_claims = _extract_claims_from_lines('README.md', omitted_commands)
    omitted_mismatches = _check_readme_individual_commands(omitted_claims)
    assert omitted_mismatches, 'README 遺失預期單檔命令仍通過守門'

    assert _parse_per_file_list(
        ' `test_alpha` 2 + test_beta 3、`test_gamma` 4 ') == [
            ('test_alpha', 2), ('test_beta', 3), ('test_gamma', 4)]

    for duplicate in (
        'test_alpha 2 + `test_alpha` 2',
        'test_alpha 2 + `test_alpha` 3',
    ):
        _assert_raises(
            ValueError, lambda value=duplicate: _parse_per_file_list(value),
            f'重複 basename 清單 {duplicate!r}')

    for malformed in (
        'test_alpha 2 + malformed + test_beta 3',
        'test_alpha 2 +',
        'test_alpha 2 trailing',
        'test_alpha 2 等',
        'test_alpha 2 ++ test_beta 3',
    ):
        _assert_raises(
            ValueError, lambda value=malformed: _parse_per_file_list(value),
            f'完整清單格式 {malformed!r}')
    _assert_raises(
        ValueError,
        lambda: _parse_per_file_list(
            'test_alpha 2 等 extra', allow_partial=True),
        'partial 清單尾綴後的多餘文字')

    trailing_claim = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [Unreleased] - 2026-12-16',
        '- 測試共 9 個（test_alpha 9） arbitrary suffix',
    ))
    assert len(trailing_claim) == 1
    assert trailing_claim[0]['malformed'] is not None

    fenced_document_claims = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [V2.2] - 2026-12-15',
        '````markdown',
        '```',
        '### [V2.3] - 2026-12-16',
        '- V2.3 時點共 2051 個（test_alpha 2051）。',
        '````',
        '- 測試共 9 個（test_alpha 9）。',
    ))
    assert len(fenced_document_claims) == 2
    assert all(claim['section'] == 'changelog-v2.2'
               for claim in fenced_document_claims)
    assert all(not claim['historical'] for claim in fenced_document_claims)

    assert _parse_per_file_list(
        ' `test_alpha` 2 + test_beta 3 等', allow_partial=True) == [
            ('test_alpha', 2), ('test_beta', 3)]
    for empty_partial in ('', '   ', '等'):
        _assert_raises(
            ValueError,
            lambda value=empty_partial: _parse_per_file_list(
                value, allow_partial=True),
            f'空 partial 清單 {empty_partial!r}')

    assert _claim_mode(
        'README.md', 'changelog-unreleased', 'changelog-unreleased-total') == 'partial'
    assert _claim_mode(
        'SKILL.md', 'changelog-unreleased', 'changelog-unreleased-total') == 'partial'
    assert _claim_mode(
        'README.md', 'changelog-v2.2', 'changelog-unreleased-total') == 'full'
    assert _claim_mode(
        'README.md', 'changelog-v2.3', 'v23-historical-total-list') == 'full'
    assert _claim_mode('README.md', 'test-section', 'test-section-total') == 'full'

    missing_partial_marker = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [Unreleased] - 2026-12-16',
        '- 測試共 2075 個（test_scraper 394 + test_request_ledger 111 + '
        'test_run_schedule 228 + test_state_util 46 + test_price_rules 203）。',
    ))
    _assert_raises(
        AssertionError,
        lambda: _assert_partial_changelog_contract(
            'README.md', missing_partial_marker),
        '五檔 partial 摘要缺少「等」標記')

    # Partial 與歷史語意取決於文件章節，不應只依文件和句型標籤決定。
    in_unreleased = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [Unreleased] - 2026-12-16',
        '- 測試共 9 個（test_alpha 4 等）。',
    ))
    assert len(in_unreleased) == 1
    assert in_unreleased[0]['section'] == 'changelog-unreleased'
    assert in_unreleased[0]['partial']
    assert in_unreleased[0]['malformed'] is None

    outside_unreleased = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [V2.2] - 2026-12-15',
        '- 測試共 9 個（test_alpha 4 等）。',
    ))
    assert len(outside_unreleased) == 1
    assert outside_unreleased[0]['section'] == 'changelog-v2.2'
    assert not outside_unreleased[0]['partial']
    assert outside_unreleased[0]['malformed'] is not None

    outside_v23 = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [V2.2] - 2026-12-15',
        '- 測試共 9 個（test_alpha 9）。',
        '- 現行共 8 個（test_alpha 8）。',
    ))
    current_historical_wording = outside_v23[1]
    assert current_historical_wording['section'] == 'changelog-v2.2'
    assert not current_historical_wording['historical']
    current_mismatches = _check_claims(
        'README.md', [current_historical_wording], 9, {'test_alpha': 9})
    assert any('total claimed=8 actual=9' in item for item in current_mismatches)
    assert any('test_alpha claimed=8 actual=9' in item for item in current_mismatches)
    _assert_raises(
        AssertionError,
        lambda: _assert_historical_contract('README.md', outside_v23),
        '移出 V2.3 的 README 歷史清單應缺少歷史快照')

    moved_readme_history = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [V2.2] - 2026-12-15',
        '- V2.3 時點共 8 個（test_alpha 8）。',
    ))
    assert not moved_readme_history[0]['historical']
    moved_readme_mismatches = _check_claims(
        'README.md', moved_readme_history, 9, {'test_alpha': 9})
    assert any('total claimed=8 actual=9' in item for item in moved_readme_mismatches)
    _assert_raises(
        AssertionError,
        lambda: _assert_historical_contract('README.md', moved_readme_history),
        '移出 V2.3 的新格式 README 歷史清單應缺少歷史快照')

    skill_outside_v23 = _extract_claims_from_lines('SKILL.md', (
        '## Changelog',
        '- **V2.2 (2026-12-15)**: 測試 8 個。',
    ))
    assert len(skill_outside_v23) == 1
    assert skill_outside_v23[0]['section'] == 'changelog-v2.2'
    assert not skill_outside_v23[0]['historical']
    skill_current_mismatches = _check_claims(
        'SKILL.md', skill_outside_v23, 9, {'test_alpha': 9})
    assert any('total claimed=8 actual=9' in item for item in skill_current_mismatches)
    _assert_raises(
        AssertionError,
        lambda: _assert_historical_contract('SKILL.md', skill_outside_v23),
        '移出 V2.3 的 SKILL 歷史總數應缺少歷史快照')

    moved_skill_history = _extract_claims_from_lines('SKILL.md', (
        '## Changelog',
        '- **V2.2 (2026-12-15)**: V2.3 時點共 8 個測試。',
    ))
    assert not moved_skill_history[0]['historical']
    moved_skill_mismatches = _check_claims(
        'SKILL.md', moved_skill_history, 9, {'test_alpha': 9})
    assert any('total claimed=8 actual=9' in item for item in moved_skill_mismatches)
    _assert_raises(
        AssertionError,
        lambda: _assert_historical_contract('SKILL.md', moved_skill_history),
        '移出 V2.3 的新格式 SKILL 歷史總數應缺少歷史快照')

    historical_list_text = ' + '.join(
        f'{name} {count}' for name, count in _V23_README_TEST_COUNTS)
    in_v23 = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [V2.3] - 2026-12-16',
        f'- V2.3 時點共 2051 個（{historical_list_text}）。',
    ))
    assert len(in_v23) == 1 and in_v23[0]['historical']
    _assert_historical_contract('README.md', in_v23)
    mutated_snapshot = dict(in_v23[0])
    mutated_counts = list(mutated_snapshot['per_file'])
    mutated_counts[0] = (mutated_counts[0][0], mutated_counts[0][1] + 1)
    mutated_counts[1] = (mutated_counts[1][0], mutated_counts[1][1] - 1)
    mutated_snapshot['per_file'] = mutated_counts
    _assert_raises(
        AssertionError,
        lambda: _assert_historical_contract('README.md', [mutated_snapshot]),
        '總和不變但檔案分布改變的 README V2.3 快照')

    skill_v23 = _extract_claims_from_lines('SKILL.md', (
        '## Changelog',
        '- **V2.3 (2026-12-16)**: V2.3 時點共 2051 個測試。',
    ))
    assert len(skill_v23) == 1 and skill_v23[0]['historical']
    _assert_historical_contract('SKILL.md', skill_v23)

    duplicate_line = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [Unreleased] - 2026-12-16',
        '- 測試共 9 個（test_alpha 9）；測試共 9 個（test_alpha 9）。',
    ))
    assert len(duplicate_line) == 2
    assert all(claim['malformed'] is not None for claim in duplicate_line)
    duplicate_mismatches = _check_claims(
        'README.md', duplicate_line, 9, {'test_alpha': 9})
    assert len(duplicate_mismatches) == 2

    mixed_claim_line = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [V2.2] - 2026-12-15',
        '- 測試共 9 個（test_alpha 9）；已由現行 9 個取代。',
    ))
    assert len(mixed_claim_line) == 2
    assert all(claim['malformed'] is not None for claim in mixed_claim_line)

    repeated_replacements = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [V2.2] - 2026-12-15',
        '- 已由現行 9 個取代；已由現行 9 個取代。',
    ))
    assert len(repeated_replacements) == 2
    assert all(claim['malformed'] is not None for claim in repeated_replacements)

    repeated_current_claims = _extract_claims_from_lines('README.md', (
        '## 📝 Changelog',
        '### [Unreleased] - 2026-12-16',
        '- 測試共 9 個（test_alpha 9）。',
        '- 測試共 9 個（test_alpha 9）。',
    ))
    _assert_raises(
        AssertionError,
        lambda: _assert_claim_occurrences(
            'README.md', repeated_current_claims,
            {('README.md', 'changelog-unreleased',
              'changelog-unreleased-total'): 1}),
        '不同列重複的 README 現行總數主張')

    partial_claim = {
        'kind': 'total-list', 'label': 'changelog-unreleased-total',
        'line': 1, 'total': 9, 'per_file': [('test_alpha', 4)],
        'partial': True, 'historical': False, 'malformed': None,
    }
    assert not _check_claims(
        'README.md', [partial_claim], 9,
        {'test_alpha': 4, 'test_beta': 5})

    full_claim = {
        **partial_claim, 'label': 'test-section-total', 'partial': False,
    }
    full_mismatches = _check_claims(
        'README.md', [full_claim], 9,
        {'test_alpha': 4, 'test_beta': 5})
    assert any('test_beta claimed=<缺漏>' in item for item in full_mismatches)
    assert any('全清單加總 claimed=4' in item for item in full_mismatches)

    historical_claim = {
        **full_claim, 'label': 'v23-historical-total-list', 'total': 2057,
        'per_file': [('test_old', 2057)], 'historical': True,
    }
    assert not _check_claims(
        'README.md', [historical_claim], 9, {'test_alpha': 9})

    _assert_raises(
        AssertionError,
        lambda: _counts_from_nodeids((
            'tests/test_nested.py::test_a',
            'tests/nested/test_nested.py::test_b',
        )),
        '不同相對路徑的巢狀同 basename 測試檔')


_V23_README_TEST_COUNTS = (
    ('test_scraper', 381),
    ('test_request_ledger', 111),
    ('test_run_schedule', 222),
    ('test_state_util', 46),
    ('test_ignore_rules', 5),
    ('test_telegram_flow', 6),
    ('test_conftest_network_guard', 18),
    ('test_check_lock', 57),
    ('test_ci_compileall', 4),
    ('test_domain_models', 254),
    ('test_settings_loader', 646),
    ('test_notification_util', 90),
    ('test_sanitize_util', 8),
    ('test_price_rules', 203),
)


def _assert_historical_contract(doc_name, claims):
    historical = [claim for claim in claims if claim['historical']]
    if doc_name == 'README.md':
        actual = [
            (claim['label'], claim['total'], tuple(claim['per_file']))
            for claim in historical
        ]
        expected = [(
            'v23-historical-total-list', 2051, _V23_README_TEST_COUNTS)]
    else:
        actual = [(claim['label'], claim['total']) for claim in historical]
        expected = [('v23-historical-total', 2051)]
    assert actual == expected, (
        f'{doc_name} V2.3 歷史快照不符：expected={expected} actual={actual}')


def _assert_partial_changelog_contract(doc_name, claims):
    """Unreleased partial 摘要必須有「等」且只列固定五檔。"""
    partial_claims = [
        claim for claim in claims
        if claim['section'] == 'changelog-unreleased'
        and claim['label'] == 'changelog-unreleased-total'
    ]
    assert len(partial_claims) == 1, (
        f'{doc_name} 應恰有一筆 Unreleased 測試摘要：{partial_claims}')
    claim = partial_claims[0]
    assert claim['kind'] == 'total-list' and claim['partial'], (
        f'{doc_name} Unreleased 摘要須以「等」標示 partial：{claim}')
    assert claim['partial_marker'], (
        f'{doc_name} Unreleased 摘要必須明確以「等」結尾：{claim}')
    assert claim['malformed'] is None, (
        f'{doc_name} Unreleased 摘要格式錯誤：{claim["malformed"]}')
    actual_files = [name for name, _count in claim['per_file']]
    assert (len(actual_files) == len(_EXPECTED_PARTIAL_TEST_FILES)
            and set(actual_files) == _EXPECTED_PARTIAL_TEST_FILES), (
        f'{doc_name} Unreleased 摘要須只列固定五檔：'
        f'expected={sorted(_EXPECTED_PARTIAL_TEST_FILES)} actual={actual_files}')


def _assert_behavioral_documentation_contract(doc_name):
    content = '\n'.join(text for path, text in _document_parts(doc_name)
                        if path != 'CHANGELOG.md')

    contracts = {
        '嚴格城市碼驗證': (
            'FROM_CITY', 'TO_CITY', 'ASCII', '3–4 碼', '拒絕執行', '零查詢'),
        '詳細通知結果與送達不確定性': (
            'send_notification_text_detailed', 'delivery_unknown=True',
            'adapter_error_type', 'KeyboardInterrupt`／`GeneratorExit` 向上傳播'),
        '通知結果持久化邊界': (
            'provider_error_types', '原樣持久化或分享', '白名單',
            'status-only', 'wrapper 預設 `masked_body`', '精確等於 `status`',
            '排程器設定此變數', '直接 adapter 的通知 HTTP 錯誤預設 status-only'),
        'Email 快照與標頭控制字元防護': (
            'GMAIL_USER', 'TO_EMAIL', '快照', r'[\x00-\x1f\x7f-\x9f]',
            '不建立 SMTP', 'GMAIL_USER／TO_EMAIL 的原始與修剪後值',
            '主旨則檢查其單次物化值'),
        '排程器固定診斷事件': (
            '固定通用錯誤事件', 'message sink', 'allowlist'),
    }
    history = (Path(ROOT, 'CHANGELOG.md').read_text(encoding='utf-8')
               if doc_name == 'README.md' else content)
    assert all(term in history for term in ('通知結果詳細化與標頭加固', 'Email', 'FROM_CITY'))
    missing = {
        name: [term for term in terms if term not in content]
        for name, terms in contracts.items()
    }
    missing = {name: terms for name, terms in missing.items() if terms}
    assert not missing, f'{doc_name} 行為文件契約缺漏：{missing}'
    detailed_result_lines = [
        line for line in content.splitlines()
        if 'send_notification_text_detailed' in line
        and 'delivery_unknown=True' in line
    ]
    assert any(
        'KeyboardInterrupt`／`GeneratorExit` 向上傳播' in line
        for line in detailed_result_lines
    ), f'{doc_name} detailed wrapper 未說明中斷例外仍向上傳播'
    obsolete_claims = (
        '格式不像 3–4 碼大寫城市碼時只警告，仍照原值使用',
        '格式不像 3–4 碼大寫時僅警告、仍照原值使用',
        'Email 憑證不經此快照',
        '只記例外類別名',
        '僅手動 opt-in `masked_body`',
        '僅手動執行 opt-in `masked_body`',
        '手動執行 `scraper.py` 才以 `masked_body`',
    )
    contradictions = [claim for claim in obsolete_claims if claim in content]
    assert not contradictions, (
        f'{doc_name} 保留與現行行為相矛盾的說明：{contradictions}')


def _assert_rc7_documentation_contract(doc_name):
    """README／SKILL 的七個停止標記與排程器通知豁免須一致。"""
    lines = _document_text(doc_name).splitlines()

    if doc_name == 'README.md':
        summaries = [line for line in lines if line.startswith('| 7 |')]
        scheduler_lines = [
            line for line in lines
            if 'daily_budget_exhausted' in line
            or 'partial_failure_alert_delivered' in line
        ]
        expected_prefix_counts = {
            '| 7 |': 1,
            '排程器對 rc=2、rc=5': 1,
            '每日請求預算（#6／D3': 1,
            '- **每日滾動請求預算（#6／D3）**': 2,
            '| 排程器程序失敗通知': 1,
        }
    else:
        summaries = [
            line for line in lines
            if line.startswith('8. **每日請求預算')
            or line.startswith('- **Unreleased (2026-12-16)**: 每日滾動請求預算')
        ]
        scheduler_lines = [
            line for line in lines
            if 'daily_budget_exhausted' in line
            or 'partial_failure_alert_delivered' in line
        ]
        expected_prefix_counts = {
            '8. **每日請求預算': 1,
            '- **Unreleased (2026-12-16)**: 每日滾動請求預算': 1,
        }

    assert summaries, f'{doc_name} 缺少 RC7 契約摘要行'
    tokens = (
        'daily_budget_exhausted', 'ledger_read_failed',
        'ledger_record_failed', 'clock_rollback_unverifiable',
        'rate_limit_cooldown', 'rate_limited_stop',
        'partial_failure_alert_delivered',
    )
    for line in summaries:
        assert '輸出 7 種' in line, (
            f'{doc_name} RC7 摘要未聲明七種標記：{line[:180]}')
        missing_tokens = [token for token in tokens if token not in line]
        assert not missing_tokens, (
            f'{doc_name} RC7 摘要缺少 token：{missing_tokens}')

    assert scheduler_lines, f'{doc_name} 缺少排程器 RC7 通知契約行'
    for prefix, expected_count in expected_prefix_counts.items():
        actual_count = sum(line.startswith(prefix) for line in lines)
        assert actual_count == expected_count, (
            f'{doc_name} RC7 契約章節／引用次數不符：'
            f'{prefix!r} expected={expected_count} actual={actual_count}')
    if doc_name == 'README.md':
        expected_reference_count = 6
    else:
        exit_code_references = [
            line for line in scheduler_lines
            if 'Exit codes（`scraper.py` 與 `run_schedule.py`' in line
        ]
        assert len(exit_code_references) == 1, (
            f'{doc_name} Exit Codes RC7 契約應恰出現一次：{exit_code_references}')
        expected_reference_count = 3
    assert len(scheduler_lines) == expected_reference_count, (
        f'{doc_name} RC7 契約引用次數不符：'
        f'expected={expected_reference_count} actual={len(scheduler_lines)}')

    for line in scheduler_lines:
        if line.startswith('| 排程器程序失敗通知'):
            assert (
                'EZTRAVEL_STOP_REASON=daily_budget_exhausted' in line
                and 'EZTRAVEL_STOP_REASON=partial_failure_alert_delivered' in line
                and '除外' in line
            ), f'{doc_name} 排程器通知表缺少兩個 RC7 豁免：{line[:180]}'
            continue

        missing_exemptions = [
            token for token in ('daily_budget_exhausted',
                                'partial_failure_alert_delivered')
            if token not in line
        ]
        assert not missing_exemptions, (
            f'{doc_name} 排程器 RC7 通知豁免缺少 token：{missing_exemptions}')
        assert 'INFO' in line and '不消耗' in line, (
            f'{doc_name} 排程器 RC7 通知契約未說明 INFO／冷卻：{line[:180]}')
        assert any(phrase in line for phrase in (
            '不發失敗通知', '不再發送失敗通知',
            '不觸發 `notify_failure`',
        )), (
            f'{doc_name} 排程器 RC7 通知契約未排除重複通知：{line[:180]}')
        if '其餘 5 個' in line:
            remaining_tokens = (
                'ledger_read_failed', 'ledger_record_failed',
                'clock_rollback_unverifiable', 'rate_limit_cooldown',
                'rate_limited_stop',
            )
            assert all(token in line for token in remaining_tokens) and (
                any(phrase in line for phrase in (
                    '仍發失敗告警', '仍發失敗通知', '仍發一般失敗通知',
                    '仍觸發失敗通知', '仍觸發排程器失敗通知',
                ))), (
                    f'{doc_name} 排程器 RC7 通知契約未保留其餘五種失敗通知：'
                    f'{line[:180]}')
        else:
            assert '其餘非零結束碼' in line and (
                '才會觸發排程器失敗通知' in line), (
                    f'{doc_name} 排程器 RC7 通知契約未保留其餘失敗通知：'
                    f'{line[:180]}')


def _assert_claim_occurrences(doc_name, claims, expected):
    actual = Counter(
        (doc_name, claim['section'], claim['label']) for claim in claims)
    expected_for_doc = Counter({
        key: count for key, count in expected.items() if key[0] == doc_name
    })
    assert actual == expected_for_doc, (
        f'{doc_name} 文件主張章節／出現次數不符：'
        f'expected={dict(expected_for_doc)} actual={dict(actual)}')


def test_readme_documented_test_counts_match_collected():
    actual_total, actual_counts = _collected_counts()
    claims = _extract_claims('README.md')
    assert claims, 'README.md 未萃取到任何現行測試數主張（parser 句型失效？）'
    mismatches = _check_claims(
        'README.md', claims, actual_total, actual_counts, complete_kinds=('tree',))
    mismatches.extend(_check_readme_individual_commands(claims))
    assert not mismatches, (
        'README.md 文件測試數與實際收集不一致（claimed vs actual）：\n'
        + '\n'.join(mismatches))


def test_skill_documented_test_counts_match_collected():
    actual_total, actual_counts = _collected_counts()
    claims = _extract_claims('SKILL.md')
    assert claims, 'SKILL.md 未萃取到任何現行測試數主張（parser 句型失效？）'
    mismatches = _check_claims(
        'SKILL.md', claims, actual_total, actual_counts, complete_kinds=('individual',))
    assert not mismatches, (
        'SKILL.md 文件測試數與實際收集不一致（claimed vs actual）：\n'
        + '\n'.join(mismatches))


def test_doc_test_counts_and_behavioral_contracts_are_pinned():
    # parser 萃取到的 label 集合必須與現行主張句型「精確相等」：刪除
    # 任一獨有句型行（如 README 測試段總數行）即掉一個 label 而 fail。
    # V2.3 快照維持明確的歷史 label 並釘住 2051；V2.2／V2.1 時點總數
    # （162／49）不被萃取為現行主張，其他現行總數集合須恰為實際總數。
    actual_total, _ = _collected_counts()
    _assert_parser_contract()
    _assert_behavioral_documentation_contract('README.md')
    _assert_behavioral_documentation_contract('SKILL.md')
    _assert_rc7_documentation_contract('README.md')
    _assert_rc7_documentation_contract('SKILL.md')
    expected_historical = {
        ('README.md', 'v23-historical-total-list'): 2051,
        ('SKILL.md', 'v23-historical-total'): 2051,
    }
    for doc_name, expected_labels in (
        ('README.md', {
            'test-section-total', 'v23-historical-total-list',
            'changelog-unreleased-total', 'replaced-by-current',
            'individual-command', 'file-structure',
        }),
        ('SKILL.md', {
            'test-section-total', 'changelog-unreleased-total',
            'replaced-by-current', 'v23-historical-total', 'individual-command',
        }),
    ):
        claims = _extract_claims(doc_name)
        _assert_partial_changelog_contract(doc_name, claims)
        _assert_claim_occurrences(
            doc_name, claims, _EXPECTED_CLAIM_OCCURRENCES)
        labels = {claim['label'] for claim in claims}
        assert labels == expected_labels, (
            f'{doc_name} parser 萃取 label 集合與現行句型不一致：'
            f'expected labels={sorted(expected_labels)} actual={sorted(labels)}')
        historical_claims = [
            (doc_name, claim['label'], claim['total'])
            for claim in claims if claim['historical']
        ]
        expected_for_doc = {
            (name, label, total)
            for (name, label), total in expected_historical.items()
            if name == doc_name
        }
        assert set(historical_claims) == expected_for_doc and len(
            historical_claims) == len(expected_for_doc), (
            f'{doc_name} V2.3 歷史快照應固定為 2051：'
            f'expected={expected_for_doc} actual={historical_claims}')
        _assert_historical_contract(doc_name, claims)
        for claim in claims:
            if claim['historical'] and claim['kind'] == 'total-list':
                assert claim['malformed'] is None, (
                    f'{doc_name}:{claim["line"]} 歷史清單格式錯誤：{claim["malformed"]}')
                assert sum(value for _, value in claim['per_file']) == claim['total'], (
                    f'{doc_name}:{claim["line"]} 歷史清單加總與快照總數不符')
        claimed_totals = {
            claim['total'] for claim in claims
            if claim['total'] is not None and not claim['historical']
        }
        assert claimed_totals == {actual_total}, (
            f'{doc_name} 現行主張總數 claimed={sorted(claimed_totals)} '
            f'actual={actual_total}（162／49 歷史時點數值應被排除）')


if __name__ == '__main__':
    try:
        import pytest
    except ImportError:
        print('本 meta-test 需以 pytest 執行：python -m pytest tests/test_doc_test_counts.py -q')
        raise SystemExit(2)
    raise SystemExit(pytest.main([__file__, '-q']))
