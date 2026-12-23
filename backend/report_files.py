"""Report persistence. Writers hold sender_lock from read through publication."""

import hashlib
import json
import os
import re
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


def require_lock_support():
    if state_util.fcntl is None or not hasattr(os, "O_NOFOLLOW"):
        raise OSError("report locking unavailable")


@contextmanager
def sender_lock(path):
    """Exclude maintenance and other senders, including during channel I/O."""
    require_lock_support()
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


def _digest(raw):
    return hashlib.sha256(raw).hexdigest()


def _marker(raw, generation):
    if type(generation) is not int or not 1 <= generation < 2**63:
        raise ValueError("invalid report generation")
    # Bind the sequence number as well as the bytes to the publication.
    digest = hashlib.sha256(f"{generation}\n".encode("ascii"))
    digest.update(raw)
    return {"version": 2, "generation": generation, "digest": digest.hexdigest()}


def _decode(raw):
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
    return saved


def _load_marker(path):
    try:
        with _open_regular_state_file(marker_path(path)) as stream:
            raw = stream.buffer.read(1025)
        if len(raw) > 1024:
            raise ValueError("oversized marker")
        marker = _decode(raw)
    except FileNotFoundError:
        return None, None
    except (ValueError, RecursionError):
        raise ValueError("invalid report migration marker") from None
    if not isinstance(marker, dict):
        raise ValueError("invalid report migration marker")
    version = marker.get("version")
    if (
        type(version) is not int or version != 2
        or marker.keys() - {"version", "generation", "digest"}
    ):
        raise ValueError("invalid report migration marker")
    if "generation" in marker:
        generation = marker["generation"]
        if type(generation) is not int or not 1 <= generation < 2**63 or "digest" not in marker:
            raise ValueError("invalid report migration marker")
    return marker, raw


def _generation(raw, marker, verified_marker):
    if marker is None:
        if verified_marker:
            raise ValueError("missing report migration marker")
    elif "digest" not in marker:
        if verified_marker:
            raise ValueError("report migration marker missing digest")
    elif "generation" in marker:
        generation = marker["generation"]
        if marker != _marker(raw, generation):
            raise ValueError("report migration marker mismatch")
        return generation
    elif marker["digest"] != _digest(raw):
        raise ValueError("report migration marker mismatch")
    elif verified_marker:
        raise ValueError("report migration marker missing generation")
    return 0  # Missing or legacy marker. Only offline maintenance may upgrade it.


def _check_backups(path, generation=None):
    # A completed publication always postdates every retained backup. Compare
    # names only, without following links or loading old, unbounded ledgers.
    path = Path(path)
    prefixes = (path.name + ".bak.", marker_path(path).name + ".bak.")
    try:
        children = os.scandir(path.parent)
    except FileNotFoundError:
        return
    with children:
        for entry in children:
            if not entry.name.startswith(prefixes):
                continue
            if generation is None:
                raise ValueError("report state rolled back after migration")
            suffix = entry.name.split(".bak.", 1)[1]
            if entry.name.startswith(prefixes[0]) and re.fullmatch(r"[0-9a-f]{32}", suffix):
                continue  # Old primary backups predate numbered publications.
            match = re.fullmatch(r"(0|[1-9][0-9]{0,18})[.][0-9a-f]{32}", suffix)
            # A missing marker can only be repaired alongside migration
            # backups from before the first numbered publication.
            if not match or int(match[1]) >= max(1, generation):
                raise ValueError("report backup conflicts with publication")


def _require_legacy(path):
    _require_no_mirror(path)
    try:
        marker_path(path).lstat()
    except FileNotFoundError:
        _check_backups(path)
        return
    raise ValueError("report state rolled back after migration")


def _require_no_mirror(path):
    try:
        mirror_path(path).lstat()
    except FileNotFoundError:
        return
    raise ValueError("unexpected report mirror")


def read(path, *, required=False, verified_marker=True):
    """Parse the same bytes we compare, even for unlocked scope probes.

    Normal sender/scope reads require a numbered, digest-bound v2 marker.
    Only offline maintenance may accept missing or legacy markers.

    Lockless readers can observe a transient fail-closed state during publish;
    hold sender_lock when the read must not race a writer.
    """
    try:
        stream = _open_regular_state_file(path)
    except FileNotFoundError:
        try:
            _require_legacy(path)
        except ValueError:
            raise ValueError("report state missing after migration") from None
        if required:
            raise
        return prepare({"version": 1, "slots": {}})
    with stream:
        raw = stream.buffer.read()
    state, _, _ = parse_state(path, raw, verified_marker=verified_marker)
    return state


def parse_state(path, raw, *, verified_marker=True):
    """Return the state and its validated generation from this exact snapshot."""
    state = prepare(_decode(raw))
    if state["version"] == 1:
        _require_legacy(path)
        return state, 0, None
    try:
        with _open_regular_state_file(mirror_path(path)) as mirror:
            if mirror.buffer.read(len(raw) + 1) != raw:
                raise ValueError("report mirror mismatch")
    except FileNotFoundError:
        raise ValueError("missing report mirror") from None
    marker, marker_raw = _load_marker(path)
    generation = _generation(raw, marker, verified_marker)
    _check_backups(path, generation)
    return state, generation, marker_raw


def publish(path, saved, *, writer=None, previous_generation=None):
    """Publish mirror, marker, then main. Readers may see a transient mismatch.

    Writers validate the previous state under sender_lock before changing it.
    Maintenance passes the generation it validated before creating backups.
    """
    write = writer if writer is not None else atomic_write_json
    _validate_strict_json_value(saved)
    state = prepare(saved)
    if state["version"] == 2:
        if previous_generation is None:
            marker, _ = _load_marker(path)
            if marker is None:
                _require_legacy(path)
                previous_generation = 0
            elif "generation" in marker:
                previous_generation = marker["generation"]
                _check_backups(path, previous_generation)
            else:
                raise ValueError("report migration marker needs repair")
        raw = json.dumps(state, ensure_ascii=False).encode()
        wanted = _marker(raw, previous_generation + 1)
        write(mirror_path(path), state, require_dir_sync=True)
        write(marker_path(path), wanted, require_dir_sync=True)
    else:
        _require_legacy(path)
    write(path, state, require_dir_sync=True)
