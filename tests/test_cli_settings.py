"""Offline CLI integration checks for JSON selection and pinned snapshots."""
import json
import os
import subprocess
import sys

import pytest

from cli_fixture import copy_cli

SETTINGS = {
    'FROM_CITY': 'TPE', 'TO_CITY': 'KIX',
    'START_DATE': '2026-01-01', 'END_DATE': '2026-01-30',
    'TARGET_PRICE': 1234, 'SCHEDULE_INTERVAL_MINUTES': 17,
    'RESOURCE_TYPES': ['Ct'], 'REQUEST_DELAY_SECONDS': 0.7,
}


@pytest.fixture
def app(tmp_path):
    # Copy code only: never import a real configuration or leave state in the checkout.
    copy_cli(tmp_path)
    legacy = tmp_path / 'config.py'
    legacy.write_text("from pathlib import Path\nPath('legacy-executed').write_text('yes')\n"
                      "START_DATE='2026-01-01'\nEND_DATE='2026-01-30'\n"
                      "TARGET_PRICE=9876\nSCHEDULE_INTERVAL_MINUTES=11\n")
    legacy.chmod(0o600)
    return tmp_path


def write_json(app, value):
    path = app / 'config.json'
    path.write_text(json.dumps(value), encoding='utf-8')
    path.chmod(0o600)
    return path


def run(app, code):
    env = {key: value for key, value in os.environ.items()
           if not key.startswith('EZTRAVEL_')}
    # test_run_schedule sets a process-wide override during collection.
    env.pop('SCHEDULER_STATE_PATH', None)
    env['PYTHONPATH'] = str(app)
    env['SCHEDULER_LOG_PATH'] = str(app / 'schedule.log')
    return subprocess.run([sys.executable, '-c', code], cwd=app, env=env,
                          text=True, capture_output=True, timeout=20)


def test_json_used_by_both_cli_modules_and_timeout(app):
    write_json(app, SETTINGS)
    result = run(app, "import scraper, run_schedule as s; "
                      "assert s.initialize_cli() == 0; print(scraper.load_cli_settings().TARGET_PRICE, s.INTERVAL_MINUTES, s.JOB_TIMEOUT_SECONDS)")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '1234.0 17 2121' in result.stdout
    assert not (app / 'legacy-executed').exists()


@pytest.mark.parametrize('bad_json', ['{"TARGET_PRICE": "SECRET_SENTINEL",}',
                                      '{"SECRET_SENTINEL": 1}'])
def test_invalid_json_does_not_execute_legacy_or_expose_contents(app, bad_json):
    path = app / 'config.json'
    path.write_text(bad_json)
    path.chmod(0o600)
    for module in ('scraper', 'run_schedule'):
        result = run(app, f'import {module}; raise SystemExit({module}.main())')
        assert result.returncode == 1
        assert 'SECRET_SENTINEL' not in result.stdout + result.stderr
        assert not (app / 'legacy-executed').exists()
    assert not (app / 'schedule.log').exists()


def test_json_snapshot_reload_permissions_and_deletion_fail_closed(app):
    write_json(app, SETTINGS)
    code = '''
import json, os
import scraper
import sanitize_util as s
scraper.load_cli_settings()
p = 'config.json'
v = s.config_version()
assert v is not None
assert not s.config_permission_blocked(v)[0]
data = json.load(open(p))
data['TARGET_PRICE'] = 56789
with open(p, 'w') as f: json.dump(data, f)
assert s.config_permission_blocked(v)[0]
assert s.get_config().TARGET_PRICE == 56789
v2 = s.config_version()
assert v2 != v and not s.config_permission_blocked(v2)[0]
os.chmod(p, 0o644)
assert s.config_permission_blocked(v2)[0]
os.chmod(p, 0o600)
os.unlink(p)
assert s.get_config() is None
assert s.config_permission_blocked(v2)[0]
'''
    result = run(app, code)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (app / 'legacy-executed').exists()


def test_legacy_timestamp_bytecode_cannot_rebind_old_settings(app):
    import py_compile

    path = app / 'config.py'
    path.write_text("START_DATE=END_DATE='2030-01-01'\nTARGET_PRICE=4321\nTO_CITY='NRT'\n")
    stamp = path.stat().st_mtime_ns
    py_compile.compile(str(path), doraise=True,
                       invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP)
    path.write_text(path.read_text().replace('NRT', 'LAX'))
    os.utime(path, ns=(stamp, stamp))
    result = run(app, """
import os, subprocess, sys, run_schedule, sanitize_util
assert run_schedule.initialize_cli() == 0
assert sanitize_util.get_config().TO_CITY == 'LAX'
env = os.environ.copy()
env[sanitize_util.EXPECTED_VERSION_ENV] = sanitize_util.version_fingerprint(sanitize_util.config_version())
subprocess.run([sys.executable, '-c', "import scraper; assert scraper.load_cli_settings().TO_CITY=='LAX'"],
               env=env, check=True, timeout=10)
""")
    assert result.returncode == 0, result.stderr


def test_legacy_fallback_and_warning(app):
    result = run(app, """
from pathlib import Path
import scraper, run_schedule as s
assert s.initialize_cli() == 0
first = scraper.load_cli_settings()
print(first.TARGET_PRICE, s.INTERVAL_MINUTES)
legacy = Path("config.py")
legacy.write_text(legacy.read_text().replace("9876", "4567"))
assert scraper.load_cli_settings().TARGET_PRICE == 4567
assert first.TARGET_PRICE == 9876
legacy.unlink()
assert scraper.main() == scraper.EXIT_CONFIG_ERROR
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert '9876.0 11' in result.stdout
    assert (app / 'legacy-executed').exists()
    assert 'config.py' in result.stdout + result.stderr


@pytest.mark.parametrize('kind', ['unreadable', 'broken_symlink'])
def test_unavailable_json_never_falls_back_to_executable_config(app, kind):
    path = app / 'config.json'
    if kind == 'unreadable':
        write_json(app, SETTINGS).chmod(0)
    else:
        path.symlink_to(app / 'absent.json')
    for module in ('scraper', 'run_schedule'):
        result = run(app, f'import {module}; raise SystemExit({module}.initialize_cli())' if module == 'run_schedule'
                     else 'import scraper; raise SystemExit(scraper.main())')
        assert result.returncode == 1, result.stdout + result.stderr
        assert 'config.json' in result.stderr and 'Traceback' not in result.stderr
        assert not (app / 'legacy-executed').exists()


def test_missing_required_fields_fail_both_entrypoints(app):
    for name in ('START_DATE', 'END_DATE', 'TARGET_PRICE', 'FROM_CITY', 'TO_CITY'):
        write_json(app, {k: v for k, v in SETTINGS.items() if k != name})
        result = run(app, """
import scraper, run_schedule
assert scraper.main() == 1
assert run_schedule.initialize_cli() == 1
""")
        assert result.returncode == 0, result.stderr
        assert result.stderr.count(name) == 2
        assert not (app / 'schedule.log').exists()
        assert not (app / 'legacy-executed').exists()


@pytest.mark.parametrize('name', [*SETTINGS, 'LINE_USER_ID'])
def test_explicit_null_fails_both_entrypoints(app, name):
    write_json(app, SETTINGS | {name: None})
    result = run(app, """
import scraper, run_schedule
assert scraper.main() == 1
assert run_schedule.initialize_cli() == 1
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stderr.count(name) == 2
    assert not (app / 'schedule.log').exists()
    assert not (app / 'legacy-executed').exists()


def test_omitted_sources_default_and_generic_null_remains_compatible(app):
    write_json(app, {k: v for k, v in SETTINGS.items() if k != 'RESOURCE_TYPES'})
    result = run(app, """
import scraper, run_schedule
from settings_loader import Settings
assert scraper.load_cli_settings().RESOURCE_TYPES == ('Ct', 'EzTravel')
assert run_schedule.initialize_cli() == 0
assert Settings(source='json', FROM_CITY=None, RESOURCE_TYPES=None).RESOURCE_TYPES == ('Ct', 'EzTravel')
assert Settings(source='json', FROM_CITY=None).FROM_CITY == 'SPK'
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_symlink_entrypoints_use_real_state_and_child(app):
    write_json(app, SETTINGS | dict(START_DATE='2099-01-01', END_DATE='2099-01-01'))
    (app / '.scraper_state.json').write_text('{"request_blocked":"http_403"}')
    alias = app / 'alias'
    alias.mkdir()
    for name in ('scraper.py', 'run_schedule.py'):
        (alias / name).symlink_to(app / name)
    # Block all network even if the state-path check regresses.
    (app / 'sitecustomize.py').write_text(
        "import socket\n"
        "def blocked(*args, **kwargs): raise AssertionError('network forbidden')\n"
        "socket.socket.connect = blocked\n"
        "socket.create_connection = blocked\n")
    result = run(app, """
import os, runpy, subprocess, sys
from unittest.mock import patch
env = dict(os.environ)
child = subprocess.run([sys.executable, 'alias/scraper.py'], env=env,
                       text=True, capture_output=True, timeout=10)
assert child.returncode == 7, (child.stdout, child.stderr)
assert 'request_blocked' in child.stdout + child.stderr
assert 'network forbidden' not in child.stdout + child.stderr
s = runpy.run_path('alias/run_schedule.py', run_name='scheduler_test')
assert s['SCRAPER_PATH'] == os.path.abspath('scraper.py')
assert s['STATE_PATH'] == os.path.abspath('.scheduler_state.json')
assert s['initialize_cli']() == 0
with patch.object(s['subprocess'], 'run') as mocked:
    mocked.return_value.returncode = 0
    mocked.return_value.stdout = mocked.return_value.stderr = ''
    s['run_script'](s['SCRAPER_PATH'], 'test')
    assert mocked.call_args.args[0][1] == os.path.abspath('scraper.py')
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (alias / '.scraper_state.json').exists()
    assert not (app / 'legacy-executed').exists()


def test_json_rejects_invalid_query_without_silent_normalization(app):
    write_json(app, SETTINGS)
    result = run(app, """
import json, os
import scraper, run_schedule
from pathlib import Path
p = Path('config.json')
valid = json.loads(p.read_text())
for change in ([dict(RESOURCE_TYPES=v) for v in ([], [''], ['Ct', ' '], ['Ct', 'Ct'], ['OTHER'])]
               + [dict(TARGET_PRICE=0), dict(FROM_CITY=''), dict(TO_CITY='TPE'),
                  dict(START_DATE='2026-02-30'), dict(END_DATE='2025-01-01')]):
    q = Path('next.json')
    q.write_text(json.dumps(valid | change))
    q.chmod(0o600)
    os.replace(q, p)
    assert scraper.main() == 1
    assert run_schedule.initialize_cli() == 1
""")
    assert result.returncode == 0, result.stderr
    assert 'OTHER' not in result.stderr
    assert not (app / 'schedule.log').exists()
    assert not (app / 'legacy-executed').exists()


def test_script_link_selects_real_config_and_rechecks_json_before_send(app):
    write_json(app, SETTINGS | dict(LINE_CHANNEL_ACCESS_TOKEN='offline', LINE_USER_ID='U'+'1'*32))
    result = run(app, """
from pathlib import Path
from unittest.mock import patch
import notification_util, scraper, sanitize_util
link = Path('alias/scraper.py')
link.parent.mkdir()
link.symlink_to(Path('scraper.py').resolve())
link.with_name('config.json').write_text('invalid')
assert sanitize_util.startup_config(link).TARGET_PRICE == 1234
original = notification_util._send_line
def replace(*args, **kwargs):
    Path('config.json').unlink()
    return original(*args, **kwargs)
with patch.object(notification_util, '_send_line', replace), patch.object(notification_util, '_http_post') as post:
    assert not scraper.send_notification_text('test')
    post.assert_not_called()
assert not Path('config.json').exists()
""")
    assert result.returncode == 0, result.stderr
    assert not (app / 'legacy-executed').exists()


def test_scheduler_child_keeps_json_selection_after_deletion(app):
    write_json(app, SETTINGS)
    (app / 'config.py').write_text(
        "from pathlib import Path\nPath('legacy-executed').write_text('yes')\n"
        "raise RuntimeError('stop before any query')\n")
    result = run(app, "import os, run_schedule as s; assert s.initialize_cli() == 0; os.unlink('config.json'); "
                      "s.run_script(s.SCRAPER_PATH, 'test', timeout_seconds=10)")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (app / 'legacy-executed').exists()


def test_legacy_scheduler_stops_on_format_change(app):
    write_json(app, SETTINGS).rename(app / 'prepared')
    result = run(app, """
import os
from unittest.mock import patch
import run_schedule as scheduler
import sanitize_util as settings
assert scheduler.initialize_cli() == 0
version = settings.config_version()
os.replace('prepared', 'config.json')
with patch.object(scheduler.subprocess, 'run') as child, \
     patch.object(scheduler, 'notify_failure') as notify:
    assert scheduler.run_script(scheduler.SCRAPER_PATH, 'test') == 1
    child.assert_not_called()
    notify.assert_not_called()
assert settings.get_config() is None
assert settings.config_permission_blocked(version)[0]
""")
    assert result.returncode == 0, result.stdout + result.stderr


def test_child_rejects_format_change_after_parent_check(app):
    write_json(app, SETTINGS)
    result = run(app, """
import os
import sanitize_util
os.environ[sanitize_util.REQUIRE_LEGACY_ENV] = '1'
import scraper
raise SystemExit(scraper.main())
""")
    assert result.returncode == 1
    assert 'Traceback' not in result.stderr
    assert not (app / 'legacy-executed').exists()


def test_standalone_helpers_select_json_before_any_legacy_read(app):
    write_json(app, SETTINGS)
    for call in (
        "scraper.send_notification_text_detailed('test')",
        "scheduler.notify_failure('test', 'detail')",
        "scheduler.job()",
        "scheduler.run_script(scheduler.SCRAPER_PATH, 'test', timeout_seconds=30)",
    ):
        result = run(app, f"""
from unittest.mock import patch
import run_schedule as scheduler
import scraper
import sanitize_util as settings
with patch.object(scheduler.subprocess, 'run') as child:
    child.return_value.returncode = 0
    child.return_value.stdout = child.return_value.stderr = ''
    {call}
    if child.called:
        assert child.call_args.kwargs['env'][settings.REQUIRE_JSON_ENV] == '1'
assert settings.using_json_config()
assert settings.get_config().TARGET_PRICE == 1234
""")
        assert result.returncode == 0, (call, result.stdout, result.stderr)
        assert not (app / 'legacy-executed').exists(), call


def test_first_install_shows_json_setup_hint(app):
    (app / 'config.py').unlink()
    result = run(app, 'import scraper; raise SystemExit(scraper.main())')
    assert result.returncode == 1
    assert 'config.json.example' in result.stdout + result.stderr
    assert 'RuntimeError' not in result.stdout + result.stderr


@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX directory fsync')
def test_ledger_directory_sync_failure_stops_before_http(app):
    write_json(app, SETTINGS | dict(START_DATE='2099-01-01', END_DATE='2099-01-01'))
    result = run(app, """
import os, stat, scraper
from unittest.mock import patch
sync = os.fsync
def fail_directory(fd):
    if stat.S_ISDIR(os.fstat(fd).st_mode):
        raise OSError('directory sync failed')
    sync(fd)
with patch.object(os, 'fsync', fail_directory), patch('requests.post') as post:
    code = scraper.main()
    post.assert_not_called()
    raise SystemExit(code)
""")
    assert result.returncode == 7, result.stdout + result.stderr
    assert 'EZTRAVEL_STOP_REASON=ledger_record_failed' in result.stderr
    # The replace succeeded. Never refund an attempt whose durability is unknown.
    assert json.loads((app / '.request_ledger.json').read_text())['used'] == 1


@pytest.mark.skipif(os.name != 'posix', reason='requires POSIX directory fsync')
def test_cooldown_directory_sync_failure_stops_scheduler(app):
    write_json(app, SETTINGS | dict(START_DATE='2099-01-01', END_DATE='2099-01-01'))
    (app / 'offline_child.py').write_text("""
import os, stat, scraper
from unittest.mock import patch
sync = os.fsync
def fail_after_response(fd):
    if post.called and stat.S_ISDIR(os.fstat(fd).st_mode):
        raise OSError('directory sync failed')
    sync(fd)
with patch('requests.post') as post, patch.object(os, 'fsync', fail_after_response):
    post.return_value.status_code = 429
    post.return_value.headers = {'Retry-After': '300'}
    raise SystemExit(scraper.main())
""")
    result = run(app, """
import run_schedule as scheduler
from unittest.mock import patch
assert scheduler.initialize_cli() == 0
with patch.object(scheduler.subprocess, 'run', wraps=scheduler.subprocess.run) as child:
    scheduler.run_script('offline_child.py', 'test')
    assert scheduler._SAFETY_STOPPED
    scheduler.run_script('offline_child.py', 'test')
    child.assert_called_once()
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads((app / '.request_ledger.json').read_text())['used'] == 1
    assert 'rate_limit_until' in json.loads((app / '.scraper_state.json').read_text())


@pytest.mark.skipif(os.name != 'posix', reason='POSIX symlink traversal')
def test_rejects_ambiguous_data_directory_before_http(app):
    write_json(app, SETTINGS | dict(START_DATE='2099-01-01', END_DATE='2099-01-01'))
    a, b = app / 'A', app / 'B'
    a.mkdir(mode=0o700)
    b.mkdir(mode=0o700)
    (b / 'sub').mkdir()
    (a / 'current').symlink_to(b / 'sub')
    result = run(app, """
import os, scraper, request_ledger
from unittest.mock import patch
os.environ['EZTRAVEL_DATA_DIR'] = os.path.join(os.getcwd(), 'A', 'current', '..')
with open('B/.request_ledger.json', 'w') as stream:
    import json
    json.dump(dict(version=1, date_local=request_ledger.local_today_str(), used=800), stream)
with patch('requests.post') as post:
    assert scraper.main() == scraper.EXIT_CONFIG_ERROR
    post.assert_not_called()
""")
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (a / '.request_ledger.json').exists()
    assert json.loads((b / '.request_ledger.json').read_text())['used'] == 800
