"""Offline CLI integration checks for JSON selection and pinned snapshots."""
import json
import os
import subprocess
import sys

import pytest

from cli_fixture import copy_cli

SETTINGS = {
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


@pytest.mark.parametrize('kind', ['unreadable', 'missing_target'])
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
        assert not (app / 'legacy-executed').exists()


def test_missing_required_fields_fail_scraper(app):
    write_json(app, {'TARGET_PRICE': 100})
    result = run(app, 'import scraper; raise SystemExit(scraper.main())')
    assert result.returncode == 1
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
