"""Explicit offline migration and lossless compaction of report state."""

import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import state_util

from . import report_files
from .report_retention import compact, stats


def _check_file(info):
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or info.st_mode & 0o022
    ):
        raise ValueError("unsafe report file")


@contextmanager
def _lock(path):
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(path, flags, 0o600)
    try:
        _check_file(os.fstat(fd))
        fcntl = state_util.fcntl
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _bytes(path):
    with state_util._open_regular_state_file(path) as stream:
        _check_file(os.fstat(stream.fileno()))
        return stream.buffer.read()


def _backup(path, raw, identifier):
    destination = path.with_name(f"{path.name}.bak.{identifier}")
    # Publish only a complete snapshot, without replacing an existing backup.
    with NamedTemporaryFile(
        dir=state_util.state_directory(path), prefix="reports.json.", suffix=".tmp"
    ) as temp:
        temp.write(raw)
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, destination)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    if _bytes(destination) != raw:
        raise ValueError("backup verification failed")
    return destination.name


def _describe(saved, size, generation, marker_bytes):
    version = saved["version"]
    return dict(
        stats(saved),
        version=version,
        generation=generation,
        marker_bytes=marker_bytes,
        primary_bytes=size,
        mirror_bytes=size if version == 2 else 0,
    )


def _run(path, apply):
    raw = _bytes(path)
    saved, generation, marker_raw = report_files.parse_state(path, raw, verified_marker=False)
    marker = report_files.marker_path(path)
    if saved["version"] == 2:
        _check_file(report_files.mirror_path(path).lstat())
        if marker_raw is not None:
            _check_file(marker.lstat())
    if _bytes(path) != raw:
        raise ValueError("report state changed during read")
    candidate = compact(saved)
    changed = candidate != saved
    expected = json.dumps(candidate, ensure_ascii=False).encode() if changed else raw
    repair_marker = saved["version"] == 2 and generation == 0
    marker_size = len(marker_raw or b"")
    next_generation = generation + int(changed or repair_marker)
    next_size = marker_size
    if changed or repair_marker:
        wanted = report_files._marker(expected, next_generation)
        next_size = len(json.dumps(wanted).encode())
    result = dict(
        dry_run=not apply,
        changed=changed,
        repair_marker=repair_marker,
        backup=None,
        marker_backup=None,
        before=_describe(saved, len(raw), generation, marker_size),
        after=_describe(candidate, len(expected), next_generation, next_size),
    )
    if apply and changed:
        identifier = f"{generation}.{uuid4().hex}"
        result["backup"] = _backup(path, raw, identifier)
        if marker_raw is not None:
            result["marker_backup"] = _backup(marker, marker_raw, identifier)
        report_files.publish(path, candidate, previous_generation=generation)
        if (
            report_files.read(path, required=True) != candidate
            or _bytes(path) != expected
        ):
            raise ValueError("report publication verification failed")
    elif apply and repair_marker:
        # Preserve both existing files byte-for-byte for marker-only repairs.
        report_files.atomic_write_json(marker, wanted, require_dir_sync=True)
        if (
            _bytes(report_files.mirror_path(path)) != raw
            or _bytes(path) != raw
            or report_files.read(path, required=True) != candidate
        ):
            raise ValueError("report publication verification failed")
    return result


def compact_reports(directory, *, apply=False):
    """Preview without creating locks, or migrate under all writer locks."""
    directory = Path(directory)
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_mode & 0o077
        or info.st_uid != os.getuid()
    ):
        raise PermissionError("expected a private directory")
    path = directory / "reports.json"
    if not apply:
        return _run(path, False)
    report_files.require_lock_support()
    with _lock(directory / "monitor.sqlite3.worker.lock"):
        try:
            _check_file((directory / "reports.json.run.lock").lstat())
        except FileNotFoundError:
            pass
        with report_files.sender_lock(path), _lock(directory / "reports.json.lock"):
            return _run(path, True)
