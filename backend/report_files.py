"""Report persistence. Writers hold sender_lock from read through publication."""

import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path

import state_util
from state_util import (
    _object_pairs_no_duplicates,
    _open_regular_state_file,
    _parse_finite_float,
    _reject_json_constant,
    _validate_strict_json_value,
    atomic_write_json,
)

from .report_retention import prepare


@contextmanager
def sender_lock(path):
    """Exclude maintenance and other senders, including during channel I/O."""
    if state_util.fcntl is None:
        raise OSError("report locking unavailable")
    fd = state_util.try_acquire_lock(path)
    if fd is None:
        raise BlockingIOError("report state busy")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid report lock")
        yield
    finally:
        os.close(fd)


def mirror_path(path):
    return Path(path).with_suffix(".current.json")


def marker_path(path):
    return Path(path).with_name(Path(path).name + ".migrated")


def _has_migration_evidence(path):
    try:
        marker_path(path).lstat()
        return True
    except FileNotFoundError:
        pass
    name = Path(path).name
    prefix = name + ".bak."
    try:
        children = list(Path(path).parent.iterdir())
    except FileNotFoundError:
        return False
    for child in children:
        if child.name.startswith(prefix):
            return True
    return False


def _require_no_mirror(path):
    try:
        mirror_path(path).lstat()
    except FileNotFoundError:
        return
    raise ValueError("unexpected report mirror")


def read(path, *, required=False):
    """Parse the same bytes we compare, even for unlocked scope probes."""
    try:
        stream = _open_regular_state_file(path)
    except FileNotFoundError:
        _require_no_mirror(path)
        if _has_migration_evidence(path):
            raise ValueError("report state missing after migration")
        if required:
            raise
        return prepare({"version": 1, "slots": {}})
    with stream:
        raw = stream.buffer.read()
    try:
        saved = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_object_pairs_no_duplicates,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except RecursionError:
        raise ValueError("report state too deeply nested") from None
    _validate_strict_json_value(saved)
    state = prepare(saved)
    if state["version"] == 1:
        _require_no_mirror(path)
        if _has_migration_evidence(path):
            raise ValueError("report state rolled back after migration")
    else:
        try:
            with _open_regular_state_file(mirror_path(path)) as mirror:
                if mirror.buffer.read(len(raw) + 1) != raw:
                    raise ValueError("report mirror mismatch")
        except FileNotFoundError:
            raise ValueError("missing report mirror") from None
    return state


def publish(path, saved, *, writer=None):
    """Mirror first so a stale primary or interrupted publication blocks sending."""
    write = writer if writer is not None else atomic_write_json
    _validate_strict_json_value(saved)
    state = prepare(saved)
    if state["version"] == 2:
        write(mirror_path(path), state, require_dir_sync=True)
        # Marker after mirror preserves a fail-closed mismatch window; before
        # main it ensures "missing both but migrated" is still detectable.
        marker = marker_path(path)
        try:
            marker.lstat()
        except FileNotFoundError:
            write(marker, {"version": 2}, require_dir_sync=True)
    else:
        _require_no_mirror(path)
        if _has_migration_evidence(path):
            raise ValueError("report state rolled back after migration")
    write(path, state, require_dir_sync=True)
