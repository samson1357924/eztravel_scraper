"""Exit successfully for a fresh worker heartbeat, without printing private data."""

from contextlib import closing
from datetime import datetime
from pathlib import Path
import time
import sqlite3
import sys


def healthy(database: Path, started: Path) -> bool:
    """A heartbeat from a prior container must never satisfy startup."""
    try:
        minimum = started.stat().st_mtime
        uri = database.absolute().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as connection:
            row = connection.execute(
                "SELECT heartbeat_at, activity FROM worker_state WHERE id = 1"
            ).fetchone()
        if not row:
            return False
        stamp = datetime.fromisoformat(row[0])
        if stamp.utcoffset() is None:
            return False
        observed = stamp.timestamp()
        timeout = (
            300
            if row[1]
            in ("collecting", "evaluating", "testing", "delivering", "warning")
            else 90
        )
        return minimum <= observed and 0 <= time.time() - observed < timeout
    except (sqlite3.Error, OSError, TypeError, ValueError, OverflowError):
        return False


if __name__ == "__main__":
    raise SystemExit(0 if healthy(Path(sys.argv[1]), Path(sys.argv[2])) else 1)
