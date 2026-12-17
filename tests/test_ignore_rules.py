# -*- coding: utf-8 -*-
"""`.gitignore` 規則的離線測試（以 `git check-ignore` 斷言憑證／備份／DB 樣本路徑）。

用法：
    python3 tests/test_ignore_rules.py     # 直接執行
另可用 pytest 執行（tests/conftest.py 在收集前安裝共用假 config，本檔不依賴它）。

只需 PATH 中有 git executable（不需 git checkout）；以 subprocess 呼叫
`git check-ignore`。測試在系統臨時目錄建立一次性 repo，僅複製來源
`.gitignore` 到該 repo，不讀來源 checkout 的任何 git 資料。加 `--no-index`
使判斷只看 ignore 規則本身、不受 index／追蹤狀態影響，因此即使日後誤刪
`!/config.py.template` 例外，範本檔的回歸也會被抓到（已追蹤檔案在不加此
旗標時不會被列出）。

已知刻意過寬清單：本檔部分 pattern 刻意寬鬆，可能誤擋同名合法 fixture，
包括 tokenizer.txt（命中 `*token*.txt`）、config_backup_example.py
（命中 `*config_backup*`）、fixtures/sample.db（命中 `*.db`）、
config.py.example（命中 `config.py.*`）、fixtures/server.key（命中 `*.key`）、
server.key.bak（命中 `*.key.*`）、cert.pem.bak（命中 `*.pem.*`）、
client.p12.bak（命中 `*.p12.*`）、sample.pem（命中 `*.pem`）、
client.p12／client.pfx／client.pkcs12、app.jks／app.keystore、
id_rsa.pub（命中 `id_rsa*`，連公開金鑰一併保守攔截）、client.ovpn、
client.ovpn.bak（命中 `*.ovpn.*`）、service-account.json、
service-account-key.json、prod-service-account.json、service_account.json、
serviceAccountKey.json（命中 `*serviceAccount*.json`）、firebase-adminsdk-abc123.json（命中 `firebase-adminsdk*.json`）
（命中 service-account/Firebase 通配規則）、service-account.json.bak
（命中 `*service-account*.json.*` 或 `*service_account*.json.*`）、private.ppk（命中 `*.ppk`）、
private.ppk.bak（命中 `*.ppk.*`）、AuthKey_TEST.p8（命中 `*.p8`）、
AuthKey_TEST.p8.bak（命中 `*.p8.*`）、.envrc.local、.envrc.production
（命中 `.envrc.*` 或既有 `*.local`）、app.log.1（命中 `*.log.*`）、
server.key~（命中 `*.key~`）、service-account.json~（命中 `*service-account*.json~`）、
.envrc~（命中 `.envrc~`）等。
合法 fixture 若被攔截，
逃生法為先用 `git check-ignore -v <path>` 查決定 pattern，再以
`git add -f <path>` 強制提交，或在 `.gitignore` 對應 pattern 行後加
例外規則（例如 `!<path>`）。已追蹤檔案不受 ignore 影響。

pattern 大小寫敏感（Linux/CI 語意，並以 `-c core.ignorecase=false` 釘死
大小寫敏感語意），檔名請用小寫；大寫變體不在本測試涵蓋範圍。

隔離機制：臨時 repo 以空 template 初始化，子程序環境剔除會指向外部 git
資料的 GIT_* 變數，並將全域／系統 config 指向空檔、HOME／XDG 指向臨時
目錄內的空目錄，另以 `-c core.excludesFile=<os.devnull>` 隔離全域排除檔。
因此 `.git/info/exclude`、template、全域 config 與巢狀 `.gitignore` 等
repo-local／外部排除來源都不會被讀到；殘餘來源只剩被複製的 `.gitignore`
本身。

`token.txt` 一行被 `*token*.txt` 涵蓋，屬刻意冗餘；本測試不宣稱逐行覆蓋
每一條 pattern／冗餘行。測試以 `-q` 只斷言樣本是否命中，deciding pattern
的身分由 mutant-unique 樣本間接釘住，未以 `-v` 直接斷言 deciding pattern 字串。
"""
import atexit
import os
import shutil
import subprocess
import sys
import tempfile

# Repository root（僅作版控根 .gitignore 的來源定位，不再作 cwd）
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# 臨時 repo 的 lazy singleton 快取：(base, repo, env)，建立成功才寫入
_TEMP_REPO = None


def _cleanup_temp_repo(base):
    if base:
        shutil.rmtree(base, ignore_errors=True)


def _isolated_env(base):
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
            'HOME': home,
            'XDG_CONFIG_HOME': os.path.join(base, 'xdg'),
        }
    )
    if sys.platform == 'win32':
        env['USERPROFILE'] = home
    return env


def _create_temp_repo():
    base = None
    try:
        base = tempfile.mkdtemp(prefix='eztravel-ignore-rules-')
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
        atexit.register(_cleanup_temp_repo, base)
        try:
            init_result = subprocess.run(
                ['git', 'init', '-q', f'--template={template}', repo],
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
                encoding='utf-8',
                errors='replace',
            )
        except subprocess.TimeoutExpired as e:
            raise AssertionError(
                f'git init 建立臨時 repo 逾時：{e}（git 執行逾時）'
            ) from e
        except OSError as e:
            raise AssertionError(
                f'無法執行 git init 建立臨時 repo：{e}'
                '（只需 PATH 有 git executable，不需 git checkout）'
            ) from e
        if init_result.returncode != 0:
            raise AssertionError(
                f'git init 建立臨時 repo 失敗（rc={init_result.returncode}）：'
                f'{init_result.stderr.strip()}'
                '（只需 PATH 有 git executable，不需 git checkout）'
            )
        source = os.path.join(ROOT, '.gitignore')
        try:
            shutil.copyfile(source, os.path.join(repo, '.gitignore'))
        except OSError as e:
            raise AssertionError(
                f'無法複製來源 .gitignore：{source}：{e}'
            ) from e
        return base, repo, env
    except AssertionError:
        _cleanup_temp_repo(base)
        raise
    except OSError as e:
        _cleanup_temp_repo(base)
        raise AssertionError(
            f'無法建立臨時 repo 進行 .gitignore 驗證：{e}'
        ) from e
    except subprocess.TimeoutExpired as e:
        _cleanup_temp_repo(base)
        raise AssertionError(
            f'建立臨時 repo 逾時：{e}（git 執行逾時）'
        ) from e
    except BaseException:
        _cleanup_temp_repo(base)
        raise


def _get_temp_repo():
    global _TEMP_REPO
    if _TEMP_REPO is None:
        _TEMP_REPO = _create_temp_repo()
    return _TEMP_REPO


def _check_ignore(path):
    """以 `git check-ignore` 判斷 path 是否命中 ignore；回傳 True／False。

    git check-ignore：命中回傳 0，未命中回傳 1，其他回傳碼視為錯誤。
    """
    _, repo, env = _get_temp_repo()
    try:
        result = subprocess.run(
            [
                'git',
                '-c',
                f'core.excludesFile={os.devnull}',
                '-c',
                'core.ignorecase=false',
                'check-ignore',
                '--no-index',
                '-q',
                '--',
                path,
            ],
            cwd=repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            encoding='utf-8',
            errors='replace',
        )
    except subprocess.TimeoutExpired as e:
        raise AssertionError(
            f'無法執行 git check-ignore {path}：{e}（git 執行逾時）'
        ) from e
    except OSError as e:
        raise AssertionError(
            f'無法執行 git check-ignore {path}：{e}'
            '（只需 PATH 有 git executable，不需 git checkout）'
        ) from e
    assert result.returncode in (0, 1), (
        f'git check-ignore {path} 回傳異常碼 {result.returncode}: {result.stderr.strip()}'
        '（只需 PATH 有 git executable，不需 git checkout）'
    )
    return result.returncode == 0


def _assert_ignored(paths):
    missing = [path for path in paths if not _check_ignore(path)]
    assert not missing, f'以下路徑應命中 .gitignore 但未命中: {missing}'


def _assert_not_ignored(paths):
    unexpected = [path for path in paths if _check_ignore(path)]
    assert not unexpected, f'以下路徑不應命中 .gitignore 但命中: {unexpected}'


def test_config_py_backup_variants_ignored():
    _assert_ignored([
        'config.py',
        'config.py~',
        'subdir/config.py.old',
        'config.py.old',
        'config.py.copy',
        'config.py.backup',
        'config.py.backup.2026',
        'config.py.20260101',
        'config.py.2026-01-01',
    ])


def test_config_backup_secrets_and_token_ignored():
    _assert_ignored([
        'config_backup.py',
        'credentials.py',
        '.env',
        '.env.production',
        'secrets.json',
        'secrets.py',
        'token.txt',
        'mytoken.txt',
        'token_backup.txt',
        'token_backup.py',
        'x.token.bak',
        'token123.bak2026',
        'x.token.old',
        'x.token.old2026',
        'x.token.backup',
        'x.token.backup2026',
        'token.py',
        'my_token.json',
        'x.token.yaml',
        'x.token.yml',
        'secrets.yaml',
        'secrets.yml',
        'credentials.json',
        'credentials.yaml',
        'credentials.yml',
        'secrets.py.bak',
        'credentials.py.bak',
        'secrets.json.bak',
        'secrets.yaml.bak',
        'secrets.yml.bak',
        'credentials.json.bak',
        'credentials.yaml.bak',
        'credentials.yml.bak',
        'subdir/secrets.py',
    ])
    _assert_not_ignored([
        'tokenize.py',
        'docs/token-guide.md',
    ])


def test_db_files_ignored():
    _assert_ignored([
        'x.db',
        'x.sqlite',
        'x.sqlite3',
        'x.db-wal',
        'x.db-shm',
        'x.db-journal',
        'x.sqlite-wal',
        'x.sqlite-shm',
        'x.sqlite-journal',
        'x.sqlite3-wal',
        'x.sqlite3-shm',
        'x.sqlite3-journal',
        'subdir/x.db',
        'subdir/x.sqlite3',
    ])


def test_config_template_not_ignored():
    assert not _check_ignore('config.py.template'), (
        'config.py.template 不應命中 .gitignore（範本需入庫）'
    )
    _assert_ignored([
        'subdir/config.py.template',
    ])


def test_config_json_ignored():
    _assert_ignored([
        'config.json',
        'subdir/config.json',
        'config.json.bak',
        'config.json.bak.2026',
        'config.json.20260101',
        '.cfg-XXXX.tmp',
        'subdir/.cfg-XXXX.tmp',
        'subdir/config.json.template',
        'subdir/config.json.example',
        'subdir/config.json.bak',
        'config.json~',
        '#config.json#',
        '.#config.json',
    ])
    _assert_not_ignored([
        'config.json.template',
        'config.json.example',
    ])


def test_cert_and_key_material_ignored():
    _assert_ignored([
        'cert.pem',
        'chain.pem',
        'subdir/cert.pem',
        'server.key',
        'subdir/server.key',
        # backup/variant suffixes for extension patterns
        'server.key.bak',
        'server.key~',
        'cert.pem.bak',
        'cert.pem~',
        'client.p12~',
        'client.pfx~',
        'client.pkcs12~',
        'server.keystore~',
        'server.jks~',
        'subdir/server.key.old',
        'client.p12.bak',
        'client.pkcs12.bak',
        'subdir/client.pkcs12.old',
        'client.pfx.backup',
        'subdir/app.keystore.bak',
        'app.jks.old',
        'client.ovpn.bak',
        'client.ovpn~',
        'subdir/cert.pem.backup',
        'client.p12',
        'subdir/client.p12',
        'client.pfx',
        'subdir/client.pfx',
        'client.pkcs12',
        'subdir/client.pkcs12',
        'app.keystore',
        'debug.keystore',
        'subdir/app.keystore',
        'app.jks',
        'subdir/app.jks',
        # ppk/p8
        'private.ppk',
        'subdir/private.ppk',
        'private.ppk.bak',
        'subdir/private.ppk.old',
        'private.ppk~',
        'AuthKey_TEST.p8',
        'subdir/AuthKey_ABC123.p8',
        'AuthKey_TEST.p8.bak',
        'AuthKey_TEST.p8~',
        'secring.gpg',
        'secring.gpg.bak',
        'secring.gpg~',
        'id_rsa',
        'id_rsa.pub',
        'subdir/id_rsa',
        'id_rsa.bak',
        'id_ed25519',
        'id_ed25519.pub',
        'id_ed25519_sk',
        'id_ecdsa',
        'id_ecdsa.pub',
        'id_ecdsa_sk',
        'id_dsa',
        'id_dsa.pub',
        'client.ovpn',
        'subdir/client.ovpn',
        # service-account name variants + backups
        'service-account.json',
        'subdir/service-account.json',
        'service-account.json~',
        'MyServiceAccount.json~',
        'service-account-key.json',
        'prod-service-account.json',
        'subdir/gcp-service-account.json',
        'service_account.json',
        'subdir/my_service_account.json',
        'my_service_account.json~',
        'serviceAccountKey.json',
        'myServiceAccount.json',
        'subdir/firebase-adminsdk-abc123.json',
        'firebase-adminsdk-prod.json.bak',
        'serviceAccountKey.json.bak',
        'MyServiceAccount.json.bak',
        'serviceAccountKey.json~',
        'firebase-adminsdk-abc123.json~',
        'service-account.json.bak',
        'prod-service-account.json.bak',
        'service_account.json.bak',
        'subdir/my_service_account.json.bak',
        '.envrc',
        '.envrc~',
        'subdir/.envrc',
        # envrc variants
        '.envrc.local',
        'subdir/.envrc.local',
        '.envrc.production',
        'app.log.1',
        'app.log.2026-01-01',
        # extra *.log.* probe
        'debug.log.0',
        # schedule_log.log.1：既有 schedule_log.log* 的回歸守衛（非本次新增 *.log.* 的唯一探針）
        'schedule_log.log.1',
    ])


def test_public_cert_and_template_files_not_ignored():
    # *.crt/*.cer 依常用公開憑證副檔名放行（本規則僅比對路徑/檔名，不檢查內容，
    # 亦非安全保證）；私鑰通常在 *.pem/*.key/*.p12/*.pfx/*.pkcs12，已於上一函式涵蓋。
    # *.der 公開／私鑰皆可、屬模糊格式，與 *.crt/*.cer 同樣刻意不攔截；
    # 範本例外亦須放行。
    _assert_not_ignored([
        'config.py.template',
        'config.json.template',
        'config.json.example',
        'ca.crt',
        'server.crt',
        'subdir/ca.crt',
        'cert.cer',
        'cert.der',
        'docs/certificate.md',
    ])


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
