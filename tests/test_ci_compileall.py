# -*- coding: utf-8 -*-
"""`scripts/compile_all.sh` 的離線測試（CI compileall 步與本測試共用同一腳本）。

用法：
    python3 tests/test_ci_compileall.py     # 直接執行
另可用 pytest 執行（tests/conftest.py 在收集前安裝共用假 config，本檔不依賴它）。

以 subprocess 在系統臨時目錄建立的一次性 git repo 中執行 repo 的
`scripts/compile_all.sh`（絕對路徑、cwd 為該臨時 repo），不讀來源
checkout 的 git 資料、不需網路。環境隔離沿用 tests/test_ignore_rules.py
的 `_isolated_env` 慣例：剔除會指向外部 git 資料的 GIT_* 變數，
全域／系統 config 指向空檔、HOME／XDG 指向臨時目錄內的空目錄，
並以 GIT_CEILING_DIRECTORIES 釘住臨時 base，避免暫存目錄恰位於某個
repo 之內時向上誤判成 git 目錄；另傳 PYTHON=sys.executable 並剔除
PYTHONDONTWRITEBYTECODE，使 .pyc 斷言只取決於腳本本身。

涵蓋回歸（PR #15 R3 dot review P3-1）：舊 CI 寫法
`python -m compileall -q $(git ls-files '*.py')` 對含空白檔名會
word-split、compileall 對不存在路徑只印 "Can't list" 並回 0，
等於漏編卻全綠。腳本改以 `git ls-files -z` 落暫存檔 + 引號陣列
傳參，並對空清單 fail-closed。
"""
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile

# Repository root 與共用腳本（以絕對路徑執行，cwd 為臨時 repo）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, 'scripts', 'compile_all.sh')


def _cleanup(base):
    if base:
        shutil.rmtree(base, ignore_errors=True)


def _isolated_env(base):
    # 與 tests/test_ignore_rules.py 相同剔除清單：避免 GIT_DIR 等變數
    # 把 git 指向外層 repo／index（沿用該檔慣例）。
    stripped = {
        'GIT_DIR',
        'GIT_WORK_TREE',
        'GIT_INDEX_FILE',
        'GIT_COMMON_DIR',
        'GIT_OBJECT_DIRECTORY',
        'GIT_ALTERNATE_OBJECT_DIRECTORIES',
        'GIT_NAMESPACE',
        'GIT_CONFIG',
        'GIT_CONFIG_PARAMETERS',
        'GIT_CONFIG_COUNT',
        'GIT_TEMPLATE_DIR',
        'GIT_CEILING_DIRECTORIES',
        'GIT_DISCOVERY_ACROSS_FILESYSTEM',
        'GIT_LITERAL_PATHSPECS',
        'GIT_GLOB_PATHSPECS',
        'GIT_NOGLOB_PATHSPECS',
        'GIT_ICASE_PATHSPECS',
        # 剔除使 .pyc 是否產出只取決於腳本，而非外層環境的 bytecode 開關
        'PYTHONDONTWRITEBYTECODE',
    }
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in stripped
        and not k.startswith(('GIT_CONFIG_KEY_', 'GIT_CONFIG_VALUE_', 'GIT_TRACE'))
    }
    home = os.path.join(base, 'home')
    env.update(
        {
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_CONFIG_SYSTEM': os.devnull,
            # 只向上走到臨時 base 為止：非 git 目錄案例不得誤認外層 repo
            'GIT_CEILING_DIRECTORIES': base,
            'HOME': home,
            'XDG_CONFIG_HOME': os.path.join(base, 'xdg'),
            # 腳本以 ${PYTHON:-python} 選用解釋器；釘成目前測試解釋器
            'PYTHON': sys.executable,
        }
    )
    if sys.platform == 'win32':
        env['USERPROFILE'] = home
    return env


def _run(argv, cwd, env, label):
    try:
        return subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
            encoding='utf-8',
            errors='replace',
        )
    except subprocess.TimeoutExpired as e:
        raise AssertionError(f'{label} 逾時：{e}（git／bash 執行逾時）') from e
    except OSError as e:
        raise AssertionError(
            f'無法執行 {label}：{e}（只需 PATH 有 git 與 bash）'
        ) from e


def _make_repo(base, files):
    """在 base 下建立一次性 repo，寫入 files 並全數 git add（已追蹤）。"""
    repo = os.path.join(base, 'repo')
    template = os.path.join(base, 'empty-template')
    for directory in (
        repo,
        os.path.join(base, 'home'),
        os.path.join(base, 'xdg'),
        template,
    ):
        os.makedirs(directory, exist_ok=True)
    env = _isolated_env(base)
    init = _run(
        ['git', 'init', '-q', f'--template={template}', repo],
        cwd=base,
        env=env,
        label='git init 建立臨時 repo',
    )
    assert init.returncode == 0, (
        f'git init 建立臨時 repo 失敗（rc={init.returncode}）：{init.stderr.strip()}'
    )
    for relpath, content in files.items():
        dest = os.path.join(repo, relpath)
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        with open(dest, 'w', encoding='utf-8') as f:
            f.write(content)
    if files:
        add = _run(
            ['git', 'add', '--', *files],
            cwd=repo,
            env=env,
            label='git add 追蹤臨時檔案',
        )
        assert add.returncode == 0, (
            f'git add 臨時檔案失敗（rc={add.returncode}）：{add.stderr.strip()}'
        )
    return repo, env


def _run_script(cwd, env):
    assert os.path.isfile(SCRIPT), f'缺少共用腳本：{SCRIPT}'
    return _run(['bash', SCRIPT], cwd=cwd, env=env, label='scripts/compile_all.sh')


def test_compileall_space_filename_compiles_and_writes_pyc():
    base = tempfile.mkdtemp(prefix='eztravel-compileall-')
    try:
        repo, env = _make_repo(base, {'with space.py': 'VALUE = 1\n'})
        result = _run_script(repo, env)
        assert result.returncode == 0, (
            f'含空白檔名的合法檔應編譯成功（rc={result.returncode}）：'
            f'{result.stdout}{result.stderr}'
        )
        # 舊寫法會在此碎成不存在的片段、compileall 回 0 卻漏編，
        # 故必須斷言 .pyc 確實產出（位置由 cache_from_source 決定）。
        pyc = importlib.util.cache_from_source(
            os.path.join(repo, 'with space.py')
        )
        assert os.path.isfile(pyc), f'含空白檔名未產出 .pyc：{pyc}'
    finally:
        _cleanup(base)


def test_compileall_space_path_syntax_error_fails():
    base = tempfile.mkdtemp(prefix='eztravel-compileall-')
    try:
        repo, env = _make_repo(
            base, {'sub dir/bad file.py': 'def broken(:\n'}
        )
        result = _run_script(repo, env)
        assert result.returncode != 0, (
            '空白路徑檔的語法錯誤應傳播為非零結束碼'
            f'（rc={result.returncode}）：{result.stdout}{result.stderr}'
        )
    finally:
        _cleanup(base)


def test_compileall_non_git_cwd_fails():
    base = tempfile.mkdtemp(prefix='eztravel-compileall-')
    try:
        plain = os.path.join(base, 'plain')
        os.makedirs(plain)
        with open(os.path.join(plain, 'a.py'), 'w', encoding='utf-8') as f:
            f.write('VALUE = 1\n')
        env = _isolated_env(base)
        result = _run_script(plain, env)
        assert result.returncode != 0, (
            'cwd 非 git 目錄時列檔失敗應傳播（rc='
            f'{result.returncode}）：{result.stdout}{result.stderr}'
        )
    finally:
        _cleanup(base)


def test_compileall_no_tracked_py_fails():
    base = tempfile.mkdtemp(prefix='eztravel-compileall-')
    try:
        repo, env = _make_repo(base, {'README.txt': 'hello\n'})
        result = _run_script(repo, env)
        assert result.returncode != 0, (
            '無已追蹤 .py 時空清單守衛應 fail-closed（rc='
            f'{result.returncode}）：{result.stdout}{result.stderr}'
        )
        assert 'no tracked .py files' in result.stderr, (
            f'空清單應印明確錯誤至 stderr，實際 stderr：{result.stderr!r}'
        )
    finally:
        _cleanup(base)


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
