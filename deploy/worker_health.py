"""Exit successfully for a fresh worker heartbeat, without printing private data."""

from contextlib import closing
from pathlib import Path
import sqlite3
import sys


def healthy(database: Path) -> bool:
    try:
        uri = database.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as connection:
            # Same 90-second freshness window as the dashboard.
            return connection.execute(
                "SELECT 1 FROM worker_state WHERE id = 1 "
                "AND unixepoch() - unixepoch(heartbeat_at) BETWEEN 0 AND 89"
            ).fetchone() is not None
    except sqlite3.Error:
        return False


if __name__ == "__main__":
    raise SystemExit(0 if healthy(Path(sys.argv[1])) else 1)
