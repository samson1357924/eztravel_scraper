"""Preview and publish an approved, offline two-month export."""

from collections import Counter
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
import fcntl
from hashlib import sha256
import json
import os
from secrets import token_hex
import stat

from .calendar import Export, OfflineCalendar, advance_month

MAX_BYTES = 2_000_000
MAX_AGE = timedelta(days=7)


class PublishedDurabilityUnknown(OSError):
    """Replacement completed but directory sync failed. Inspect before retrying."""


@contextmanager
def _private_directory(path, parent=None):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("private directory required")
        yield fd
    finally:
        os.close(fd)


def _inventory(directory, target, incoming):
    # Include manually installed windows too. The worker selects by observation
    # time rather than filename, so a managed file alone is not authoritative.
    current = None
    state = []
    count = 0
    with os.scandir(directory) as entries:
        for item in entries:
            count += 1
            if count > OfflineCalendar.scan_limit:
                raise ValueError("calendar directory full")
            if not item.name.endswith(".json"):
                continue
            if not item.is_file(follow_symlinks=False):
                raise ValueError("expected regular export")
            fd = os.open(
                item.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
            )
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("expected standalone export")
                raw = stream.read(MAX_BYTES + 1)
                if len(raw) > MAX_BYTES or len(raw) != info.st_size:
                    raise ValueError("invalid export size")
            previous = Export.from_bytes(raw)
            same_window = (previous.criteria, previous.first_month) == (
                incoming.criteria,
                incoming.first_month,
            )
            if item.name == target:
                if (
                    not same_window
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                ):
                    raise ValueError("unexpected target")
                current = previous
            if same_window:
                if (
                    previous != incoming
                    and previous.observed_at >= incoming.observed_at
                ):
                    raise ValueError("older or conflicting export")
                state.append((item.name, sha256(raw).hexdigest()))
    if current is None and count == OfflineCalendar.scan_limit:
        raise ValueError("calendar directory full")
    return current, sorted(state)


def _publish(root, directory, name, raw):
    temp = ".import-" + token_hex(16)
    fd = os.open(
        temp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=root,
    )
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, name, src_dir_fd=root, dst_dir_fd=directory)
    except BaseException:
        os.unlink(temp, dir_fd=root)
        raise
    try:
        os.fsync(directory)
        os.fsync(root)
    except OSError as exc:
        raise PublishedDurabilityUnknown from exc


def import_calendar(data_dir, stream, confirm=None):
    raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError("oversize export")
    incoming = Export.from_bytes(raw)
    criteria = incoming.criteria
    month = incoming.first_month
    target = f"{criteria.origin}-{criteria.destination}-{month.isoformat()}.json"
    if data_dir.resolve() != data_dir.absolute():
        raise ValueError("use the real data directory path")
    with _private_directory(data_dir) as root, ExitStack() as stack:
        # Serialize local importers without a lock file in the worker's scan.
        fcntl.flock(root, fcntl.LOCK_EX)
        try:
            directory = stack.enter_context(_private_directory("calendar", root))
        except FileNotFoundError:
            directory = None
        current, state = (
            (None, []) if directory is None else _inventory(directory, target, incoming)
        )
        now = datetime.now(UTC)
        if not timedelta(0) <= now - incoming.observed_at <= MAX_AGE:
            raise ValueError("stale or future observation")
        info = os.fstat(root)
        digest = sha256(
            json.dumps(
                [info.st_dev, info.st_ino, target, state, sha256(raw).hexdigest()]
            ).encode()
        ).hexdigest()
        action = (
            "create"
            if current is None
            else "unchanged"
            if current == incoming
            else "replace"
        )
        if confirm is not None:
            if confirm != digest:
                raise ValueError("preview changed")
            if action != "unchanged":
                if directory is None:
                    try:
                        os.mkdir("calendar", mode=0o700, dir_fd=root)
                    except FileExistsError:
                        raise ValueError("preview changed") from None
                    os.fsync(root)
                    directory = stack.enter_context(
                        _private_directory("calendar", root)
                    )
                _publish(root, directory, target, raw)
    total = (advance_month(month, 2) - month).days
    counts = Counter(d.status for d in incoming.days)
    return dict(
        digest=digest,
        target=target,
        action=action,
        committed=confirm is not None,
        criteria=criteria.model_dump(),
        previous_observed_at=current.observed_at.isoformat() if current else None,
        first_month=month.isoformat(),
        observed_at=incoming.observed_at.isoformat(),
        expires_at=(incoming.observed_at + MAX_AGE).isoformat(),
        verified=incoming.verified,
        window_days=total,
        counts={**counts, "missing": total - len(incoming.days)},
        source_requests=None,
        http_requests=0,
    )
