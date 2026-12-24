"""Build a Python path for legacy subprocess tests without local configuration."""

from functools import lru_cache
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory


def copy_cli(destination):
    root = Path(__file__).resolve().parents[1]
    for name in ('scraper.py', 'run_schedule.py', 'sanitize_util.py',
                 'notification_util.py', 'state_util.py', 'request_ledger.py',
                 'settings_loader.py', 'cli_policy.py', 'timing_policy.py'):
        shutil.copyfile(root / name, Path(destination) / name)


@lru_cache(maxsize=1)
def _isolated_cli():
    directory = TemporaryDirectory(prefix='cli-code-')
    copy_cli(directory.name)
    return directory


def child_root():
    # Keep the temporary directory alive until the last subprocess has exited.
    return _isolated_cli().name
