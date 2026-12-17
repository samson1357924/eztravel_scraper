from scripts.check_tracked_files import private_path


def test_private_checkout_paths():
    for path in (
        "credentials.py",
        "Config.JSON",
        "local/config.py.bak",
        "backend/__pycache__/x.pyc",
        ".env",
        "tmp/channels.json",
        "dev/monitor.sqlite3-wal",
        "web-auth.sqlite3",
        "monitor-backups/photo",
        "monitor-data/calendar/month.json",
        "cache/file.db.bak",
    ):
        assert private_path(path), path
    for path in (
        "config.py.template",
        "docs/openapi.json",
        "backend/database.py",
        "frontend/package-lock.json",
    ):
        assert not private_path(path), path
