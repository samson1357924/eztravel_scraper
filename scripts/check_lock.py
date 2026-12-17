#!/usr/bin/env python3
"""Strictly verify that the hash lock exactly covers the runtime manifest.

This replaces the old CI heredoc that only compared *already listed* lock
packages against the installed environment.  The old check passed even when
``requirements.txt`` gained a brand-new runtime dependency that was never
added to ``requirements.lock.txt`` (and dev requirements used to pull the
manifest in floating via ``-r requirements.txt``).

Checks performed (all failures are collected and reported together):

* strict parsing of the lock file -- every non-empty, non-comment line must
  belong to a ``name==version`` entry or its ``--hash=sha256:<64 hex>``
  continuation lines; URL/editable/option lines (``-e``, ``--index-url``,
  ...), extras (``name[extra]==...``), non-``==`` specifiers, entries
  without any hash and duplicate entries (same normalized name *and* same
  marker) are failures.  Marker-split entries (same name, different
  markers, as produced by ``uv pip compile --universal``) are kept as a
  list of entries, never folded into a dict keyed by name only.  An empty
  lock file is a failure.
* every manifest (root) requirement whose marker applies in the current
  environment is present in the lock by PEP 503-normalized name (a root
  whose marker does not apply here is not required in the lock);
* the locked version satisfies each root specifier.  Specifier semantics
  are deliberately *not* "any applicable entry satisfies it": an
  unconditional root specifier must be satisfied by *every* lock entry
  for that name, including entries dormant in the current environment
  (e.g. a win32-only ``requests==2.19`` must not slip past a root
  ``requests>=2.33`` on Linux), and an unconditional transitive
  specifier likewise constrains every entry -- unless its parent is
  branched in the lock, tightly defined as: more than one lock entry
  for the parent name, *every* entry carries a marker (no
  unconditional entry), and more than one distinct version.  A
  branched parent's installed metadata here represents only the entry
  applicable in the current environment, so its unconditional edge
  constrains only the child entries applicable here (all of them must
  satisfy it, never ``any()``).  Mixed sets (any unconditional entry)
  and same-version multi-marker sets are *not* branched and keep the
  strict all-entries check: an unconditional entry applies in every
  environment, so its specifier is a real constraint on dormant child
  entries too, and same-version branches share the same
  ``Requires-Dist``, so applying the specifier to a dormant child is
  not a misattribution.  A marker-gated
  root or transitive edge that applies here likewise constrains only
  the entries that apply in the current environment (all of them must
  satisfy it), and a gated requirement whose own marker does not apply
  here is not included at all; a legal marker-split such as
  ``filelock`` with both versions inside the range, or a gated split
  such as ``packaging`` 23.x on win32 / 26.x elsewhere under companion
  gated specifiers, therefore passes.  Residual: a gated edge whose
  marker does not apply here is verified only in environments where it
  applies, and this CI has no win32 runner, so dormant gated (e.g.
  win32-only) edges remain unverified here.  The same residual applies
  to a (tightly defined) branched parent: the dormant branch's
  ``Requires-Dist`` is not in the lock, so its edge specifiers cannot
  be verified here; that environment combination is verified only
  where that branch applies.  Mixed and same-version parents are not
  branched, so no such loosening (and no such residual) arises there:
  their dormant children remain under the strict all-entries check.
* full mode: the transitive closure computed from installed metadata
  ``requires()`` (markers evaluated against the current environment)
  equals the set of currently-applicable lock names exactly -- no missing
  packages and no orphan applicable lock entries (entries dormant in
  this environment are not orphans here) -- every included transitive
  edge's specifier is satisfied as above, and every applicable lock
  entry's version equals the installed version;
* ``--static`` mode: a *limited* pre-install check only -- roots coverage,
  strict lock format, and reachability computed from the ``# via <parent>``
  comment graph embedded in the lock (manifest roots are the seeds).
  Static mode can only see names already present in the lock: a transitive
  entry missing from the lock is invisible to it, as is a transitive
  dependency pulled in only by a root extra.  Static mode must therefore
  never be described as a complete closure check; completeness is
  established by the test job's full mode (installed metadata) together
  with hash-locked installation.

``packaging`` is used for specifier/marker semantics.  It is tried as a
top-level import first, then via ``pip._vendor.packaging`` (so the
pre-install static checks can run with a bare ``setup-python`` interpreter
that has pip but no site ``packaging`` yet).  If it is nevertheless missing,
the checker fails closed (exit 1 with a clear message) instead of passing
silently.

The parsers and check functions are pure functions over text / injected
metadata dicts so unit tests can drive them with synthetic data, offline.
Installed metadata is only collected in :func:`main` via
``importlib.metadata``.
"""

from __future__ import annotations

import argparse
import importlib.metadata
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    import packaging
    from packaging.markers import InvalidMarker, Marker
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version
except ImportError:  # pragma: no cover - fallback for bare interpreters
    try:
        from pip._vendor import packaging
        from pip._vendor.packaging.markers import InvalidMarker, Marker
        from pip._vendor.packaging.requirements import (
            InvalidRequirement,
            Requirement,
        )
        from pip._vendor.packaging.specifiers import (
            InvalidSpecifier,
            SpecifierSet,
        )
        from pip._vendor.packaging.utils import canonicalize_name
        from pip._vendor.packaging.version import InvalidVersion, Version
    except ImportError:  # pragma: no cover - exercised only without packaging
        packaging = None
        InvalidMarker = InvalidRequirement = InvalidSpecifier = InvalidVersion = None  # type: ignore[assignment]
        Marker = Requirement = SpecifierSet = Version = None  # type: ignore[assignment]
        canonicalize_name = None  # type: ignore[assignment]

PACKAGING_MISSING_MESSAGE = (
    "packaging is required to verify specifiers/markers but is not "
    "importable; refusing to pass (fail-closed). Install the dev "
    "requirements (pytest pulls in packaging) or, for --static mode, run "
    "with the audit venv python (pip-audit pulls in packaging)."
)

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]$|^[A-Za-z0-9]$")
_LOCK_ENTRY_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9]|[A-Za-z0-9])"
    r"==([^\s;\\]+)"
    r"(?:\s*;\s*(.*?))?"
    r"\s*(\\?)$"
)
_LOCK_EXTRAS_RE = re.compile(r"^[A-Za-z0-9._-]+\[[^\]]*\]\s*==")
_HASH_RE = re.compile(r"^--hash=sha256:([0-9a-fA-F]{64})\s*(\\?)$")
_VIA_RE = re.compile(r"^#\s*via\s+(.+?)\s*$")
_VIA_BARE_RE = re.compile(r"^#\s*via\s*$")

_ECHO_LIMIT = 200


def _echo(text: str) -> str:
    """``repr`` of a source line, truncated to at most 200 characters."""
    rendered = repr(text)
    if len(rendered) > _ECHO_LIMIT:
        rendered = rendered[: _ECHO_LIMIT - 3] + "..."
    return rendered


def _repo_root() -> Path:
    try:
        return Path(__file__).resolve().parent.parent
    except NameError:  # pragma: no cover
        return Path.cwd()


REPO_ROOT = _repo_root()


def normalize_name(name: str) -> str:
    """PEP 503-normalize a distribution name."""
    if canonicalize_name is not None:
        return canonicalize_name(name)
    return re.sub(r"[-_.]+", "-", name).lower()


@dataclass
class LockEntry:
    name: str  # PEP 503-normalized
    raw_name: str
    version: str
    marker: str | None
    hashes: list[str] = field(default_factory=list)
    via: list[str] = field(default_factory=list)
    lineno: int = 0


@dataclass
class RootRequirement:
    name: str  # PEP 503-normalized
    raw_name: str
    extras: frozenset[str]
    specifier: str
    marker: str | None
    lineno: int
    raw: str


def parse_lock_text(text: str) -> tuple[list[LockEntry], list[str]]:
    """Strictly parse a hash-lock file. Returns (entries, errors).

    ``# via`` comments are supported in both uv forms: single-line
    ``# via <parent>`` and the multi-parent form (a bare ``# via`` line
    followed by one indented ``#   <parent>`` comment per parent).  The
    multi-parent form is handled by a pending-via state machine: after a
    bare ``# via``, each consecutive comment line's token is appended to
    the current entry; the first non-comment (or blank) line resets it.
    """
    entries: list[LockEntry] = []
    errors: list[str] = []
    seen: set[tuple[str, str]] = set()
    current: LockEntry | None = None
    current_open = False  # expecting --hash continuations for `current`
    last_entry: LockEntry | None = None
    pending_via = False
    pending_target: LockEntry | None = None

    def _report_truncated(lineno: int) -> None:
        nonlocal current, current_open, last_entry, pending_via, pending_target
        if current is None:
            return
        errors.append(
            f"lock line {lineno}: entry {current.raw_name}=={current.version} "
            f"(line {current.lineno}) is truncated: expected a --hash "
            f"continuation line before this line"
        )
        last_entry = current
        current = None
        current_open = False
        pending_via = False
        pending_target = None

    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            pending_via = False
            pending_target = None
            if current is not None and current_open:
                _report_truncated(lineno)
            continue
        if line.startswith("#"):
            if current is not None and current_open:
                # A '#' line while a hash continuation is expected means
                # the hash block was truncated ('# via' comments are only
                # allowed after the hash block has ended).
                _report_truncated(lineno)
                continue
            if pending_via:
                token = line[1:].strip()
                if token and pending_target is not None:
                    pending_target.via.append(token)
                continue
            if _VIA_BARE_RE.match(line):
                target = current if current is not None else last_entry
                if target is None:
                    errors.append(
                        f"lock line {lineno}: '# via' comment before any entry"
                    )
                pending_via = True
                pending_target = target
                continue
            via_match = _VIA_RE.match(line)
            if via_match:
                target = current if current is not None else last_entry
                if target is None:
                    errors.append(
                        f"lock line {lineno}: '# via' comment before any entry"
                    )
                else:
                    target.via.append(via_match.group(1).strip())
            continue
        pending_via = False
        pending_target = None
        if line.startswith("--hash"):
            hash_match = _HASH_RE.match(line)
            if not hash_match:
                errors.append(
                    f"lock line {lineno}: malformed hash continuation "
                    f"(expected '--hash=sha256:<64 hex>'): {_echo(line)}"
                )
                continue
            if current is None or not current_open:
                errors.append(
                    f"lock line {lineno}: hash line outside a lock entry: {_echo(line)}"
                )
                continue
            current.hashes.append(hash_match.group(1).lower())
            if hash_match.group(2):
                current_open = True
            else:
                current_open = False
                last_entry = current
                current = None
            continue
        if current is not None and current_open:
            _report_truncated(lineno)
        if line.startswith("-"):
            errors.append(
                f"lock line {lineno}: option lines are not allowed in the "
                f"lock file: {_echo(line)}"
            )
            continue
        if "://" in line or "@" in line:
            errors.append(
                f"lock line {lineno}: URL/direct references are not allowed "
                f"in the lock file: {_echo(line)}"
            )
            continue
        if _LOCK_EXTRAS_RE.match(line):
            errors.append(
                f"lock line {lineno}: extras are not allowed in lock "
                f"entries (expected plain 'name==version'): {_echo(line)}"
            )
            continue
        entry_match = _LOCK_ENTRY_RE.match(line)
        if not entry_match:
            errors.append(
                f"lock line {lineno}: malformed entry (expected "
                f"'name==version[; marker]'): {_echo(line)}"
            )
            continue
        raw_name, version, marker, backslash = entry_match.groups()
        marker = marker.strip() if marker else None
        if Version is not None:
            try:
                Version(version)
            except InvalidVersion:
                errors.append(
                    f"lock line {lineno}: invalid version {version!r} "
                    f"for {raw_name!r}"
                )
                continue
        key = (normalize_name(raw_name), marker or "")
        if key in seen:
            errors.append(
                f"lock line {lineno}: duplicate lock entry for "
                f"{normalize_name(raw_name)!r} with marker {marker!r}"
            )
        seen.add(key)
        if marker and Marker is not None:
            try:
                Marker(marker)
            except InvalidMarker:
                errors.append(
                    f"lock line {lineno}: invalid environment marker "
                    f"{marker!r} for {raw_name!r}"
                )
        entry = LockEntry(
            name=normalize_name(raw_name),
            raw_name=raw_name,
            version=version,
            marker=marker,
            lineno=lineno,
        )
        entries.append(entry)
        current = entry
        last_entry = entry
        current_open = bool(backslash)

    if current is not None and current_open:
        errors.append(
            f"lock entry {current.raw_name}=={current.version} "
            f"(line {current.lineno}) is truncated at end of file: "
            f"expected --hash continuation lines"
        )
    for entry in entries:
        if not entry.hashes:
            errors.append(
                f"lock entry {entry.raw_name}=={entry.version} "
                f"(line {entry.lineno}) has no --hash lines"
            )
    if not entries:
        errors.append("lock file contains no entries")
    return entries, errors


def _logical_lines(text: str) -> list[tuple[int, str]]:
    """Join backslash-continued lines, yielding (first_lineno, joined)."""
    logical: list[tuple[int, str]] = []
    buffer = ""
    start_lineno = 0
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        stripped = raw_line.rstrip()
        if not buffer:
            start_lineno = lineno
        if stripped.endswith("\\"):
            buffer += stripped[:-1] + " "
            continue
        buffer += stripped
        logical.append((start_lineno, buffer.strip()))
        buffer = ""
    if buffer:
        logical.append((start_lineno, buffer.strip()))
    return logical


def parse_manifest_text(text: str) -> tuple[list[RootRequirement], list[str]]:
    """Parse manifest root requirements. Returns (roots, errors)."""
    roots: list[RootRequirement] = []
    errors: list[str] = []
    for lineno, line in _logical_lines(text):
        if not line or line.startswith("#"):
            continue
        # Strip an inline comment introduced by whitespace + '#'.
        line = re.split(r"\s+#", line, maxsplit=1)[0].strip()
        if not line:
            continue
        if line.startswith("-"):
            errors.append(
                f"manifest line {lineno}: option/include lines are not "
                f"supported by this checker: {_echo(line)} (declare one "
                f"requirement per line in the manifest)"
            )
            continue
        if Requirement is None:
            errors.append(PACKAGING_MISSING_MESSAGE)
            return roots, errors
        try:
            req = Requirement(line)
        except InvalidRequirement as exc:
            errors.append(
                f"manifest line {lineno}: cannot parse requirement "
                f"{_echo(line)}: {str(exc)[:_ECHO_LIMIT]}"
            )
            continue
        if req.url is not None:
            errors.append(
                f"manifest line {lineno}: direct URL references are not "
                f"supported by this checker: {_echo(line)}"
            )
            continue
        roots.append(
            RootRequirement(
                name=normalize_name(req.name),
                raw_name=req.name,
                extras=frozenset(req.extras),
                specifier=str(req.specifier),
                marker=str(req.marker) if req.marker is not None else None,
                lineno=lineno,
                raw=line,
            )
        )
    if not roots and not errors:
        errors.append("manifest contains no requirements")
    return roots, errors


def _marker_applies(
    marker: str | None, extras: frozenset[str] | set[str] = frozenset()
) -> bool | None:
    """Evaluate a marker; None means it could not be evaluated (fail-closed)."""
    if marker is None:
        return True
    if Marker is None:
        return None
    try:
        parsed = Marker(marker)
    except Exception:
        return None
    values = sorted(extras) if extras else [""]
    try:
        # Passing {"extra": ...} via the environment works across packaging
        # versions (newer packaging dropped the `extras=` kwarg).
        return any(parsed.evaluate({"extra": value}) for value in values)
    except Exception:
        return None


def _entries_by_name(
    entries: list[LockEntry],
) -> dict[str, list[LockEntry]]:
    grouped: dict[str, list[LockEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.name, []).append(entry)
    return grouped


def _is_branched_parent(parent_entries: list[LockEntry]) -> bool:
    """Whether a parent is *branched* (tightened definition).

    Branched means: more than one lock entry, every entry carries a
    marker (no unconditional entry), and more than one distinct
    version.  Distinctness is counted after ``Version`` normalization
    (``2.0`` and ``2.0.0`` are the same version); a version string
    that fails to parse keeps its raw string as its key, preserving
    the difference judgement without loosening any other check.
    Mixed sets (any unconditional entry) and same-version
    multi-marker sets are not branched: an unconditional entry applies
    in every environment, so its specifier really constrains dormant
    child entries too, and same-version branches share the same
    ``Requires-Dist``, so there is no misattribution to excuse.
    """

    def _version_key(entry: LockEntry) -> tuple[str, object]:
        if Version is None:
            return ("raw", entry.version)
        try:
            return ("version", Version(entry.version))
        except InvalidVersion:
            return ("raw", entry.version)

    return (
        len(parent_entries) > 1
        and all(entry.marker is not None for entry in parent_entries)
        and len({_version_key(entry) for entry in parent_entries}) > 1
    )


def _specifier_errors(
    entries_by_name: dict[str, list[LockEntry]],
    name: str,
    specifier: str,
    required_by: str,
    extras: frozenset[str] | set[str] = frozenset(),
    *,
    condition_marker: str | None = None,
    check_all_entries: bool | None = None,
    parent_branched: bool = False,
) -> list[str]:
    """Check lock version(s) for `name` satisfy `specifier`.

    Matrix (no ``any()`` pass): every entry selected for checking must
    satisfy the specifier, and at least one entry must apply in the
    current environment.

    * ``check_all_entries`` (unconditional roots, and unconditional
      transitive edges from a non-branched parent): every lock entry
      for the name is selected, including entries dormant in the
      current environment -- a dormant old version cannot hide behind
      an applicable newer one.
    * unconditional transitive edges from a branched parent
      (``parent_branched``, tightly defined -- see
      :func:`_is_branched_parent`: more than one lock entry, every
      entry marker-carrying, more than one distinct version): only
      entries applicable in the current environment are selected (all
      must satisfy), because the installed parent here represents only
      its applicable branch.  Mixed sets (any unconditional entry) and
      same-version multi-marker sets are *not* branched
      (``parent_branched`` false) and keep the strict all-entries
      check above: an unconditional entry applies everywhere, so its
      specifier really constrains dormant children, and same-version
      branches share the same ``Requires-Dist`` (no misattribution).
      The dormant true-branch's ``Requires-Dist`` is not in the lock
      and cannot be verified here; that environment combination is
      verified only where that branch applies (same residual class as
      dormant gated edges below).
    * marker-gated roots / transitive edges (condition marker set,
      ``check_all_entries`` false): only entries applicable in the
      current environment are selected (all must satisfy), because the
      requirement (and its entry partition) is specific to environments
      like this one.  Requirements whose own marker does not apply here
      are never passed in at all (see :func:`check_roots` /
      :func:`check_full_closure`), so their specifiers are not included
      here; they are verified only where they apply (this CI has no
      win32 runner, so dormant gated edges are a residual here).

    An explicit ``check_all_entries`` (the roots path in
    :func:`check_roots`) takes precedence over the derivation from
    ``condition_marker``/``parent_branched``, so unconditional roots
    keep their all-entries check regardless of branching.
    """
    if check_all_entries is None:
        check_all_entries = condition_marker is None and not parent_branched
    candidates = entries_by_name.get(name)
    if not candidates:
        return []  # missing-from-lock is reported by the subset/closure checks
    applicable: list[LockEntry] = []
    errors: list[str] = []
    for entry in candidates:
        applies = _marker_applies(entry.marker, extras)
        if applies is None:
            errors.append(
                f"cannot evaluate marker {entry.marker!r} of lock entry "
                f"{entry.raw_name}=={entry.version} (line {entry.lineno}) "
                f"required by {required_by}; failing closed"
            )
        elif applies:
            applicable.append(entry)
    if errors:
        return errors
    if not applicable:
        return [
            f"no lock entry for {name!r} applies in the current "
            f"environment, but it is required by {required_by} "
            f"(specifier {specifier!r})"
        ]
    if not specifier:
        return []
    try:
        spec_set = SpecifierSet(specifier)
    except InvalidSpecifier:
        return [
            f"invalid specifier {specifier!r} required by {required_by} "
            f"for {name!r}; failing closed"
        ]
    selected = candidates if check_all_entries else applicable
    versions = [entry.version for entry in selected]
    violating = [
        version for version in versions if not spec_set.contains(version)
    ]
    if violating:
        return [
            f"lock version(s) {versions} for {name!r} do not satisfy "
            f"specifier {specifier!r} required by {required_by}"
        ]
    return []


def check_roots(
    roots: list[RootRequirement],
    entries: list[LockEntry],
) -> list[str]:
    """Manifest roots must be in the lock at a specifier-satisfying version.

    A root whose own marker does not apply in the current environment is
    not required in the lock here.  An unconditional root must be
    satisfied by *every* lock entry for the name, including entries
    dormant here; a marker-gated root that applies here must be satisfied
    by every entry applicable here (a legal gated split -- e.g. companion
    ``foo>=2`` on this platform / ``foo<2`` elsewhere with matching split
    entries -- is not misjudged by its dormant counterpart).  See
    :func:`_specifier_errors`.
    """
    errors: list[str] = []
    by_name = _entries_by_name(entries)
    for root in roots:
        applies = _marker_applies(root.marker, root.extras)
        if applies is None:
            errors.append(
                f"cannot evaluate manifest marker {root.marker!r} for "
                f"{_echo(root.raw)} (line {root.lineno}); failing closed"
            )
            continue
        if not applies:
            continue
        if root.name not in by_name:
            errors.append(
                f"manifest requirement {_echo(root.raw)} (line {root.lineno}) "
                f"is missing from the lock file: {root.name!r} is not locked"
            )
            continue
        errors.extend(
            _specifier_errors(
                by_name,
                root.name,
                root.specifier,
                f"manifest line {root.lineno} ({_echo(root.raw)})",
                root.extras,
                check_all_entries=(root.marker is None),
            )
        )
    return errors


def _via_parent_name(raw_via: str) -> str | None:
    """Normalize a '# via <parent>' token; None for the '-r <file>' sentinel."""
    token = raw_via.strip()
    if token.startswith("-r ") or token.startswith("--requirement"):
        return None
    if _NAME_RE.match(token):
        return normalize_name(token)
    return token  # unrecognized; caller reports it as dangling


def _applicable_entry_names(entries: list[LockEntry]) -> set[str]:
    """Names with at least one entry applicable in the current environment.

    Entries whose marker unevaluatably fails are included (fail-closed:
    they are reported elsewhere); entries dormant here (e.g. win32-only
    on Linux) do not make their name an orphan candidate.
    """
    names: set[str] = set()
    for entry in entries:
        if _marker_applies(entry.marker) is not False:
            names.add(entry.name)
    return names


def check_static_closure(
    roots: list[RootRequirement],
    entries: list[LockEntry],
) -> list[str]:
    """Limited static reachability over the lock's '# via' graph.

    Seeds are manifest roots applying in the current environment.  This
    verifies only roots coverage / strict format (in the parser) / via
    reachability of *applicable* lock names.  It cannot see a transitive
    entry that is missing from the lock entirely, nor transitive
    dependencies pulled in only by a root extra, because neither appears
    in the lock text; completeness requires full mode plus hash-locked
    installation.  Dormant-in-this-environment entries are not reported
    as orphans here.
    """
    errors: list[str] = []
    lock_names = {entry.name for entry in entries}
    root_names = {
        root.name
        for root in roots
        if _marker_applies(root.marker, root.extras) is not False
    }
    reachable = root_names & lock_names
    # Surface dangling/unrecognized via parents (fail-closed).
    reported: set[str] = set()
    for entry in entries:
        for raw_via in entry.via:
            parent = _via_parent_name(raw_via)
            if parent is None:
                continue
            if parent not in lock_names and parent not in reported:
                reported.add(parent)
                errors.append(
                    f"lock entry {entry.raw_name}=={entry.version} "
                    f"(line {entry.lineno}) is '# via {raw_via}', but "
                    f"{parent!r} is not in the lock file"
                )
    changed = True
    while changed:
        changed = False
        for entry in entries:
            if entry.name in reachable:
                continue
            parents = {
                parent
                for parent in (_via_parent_name(v) for v in entry.via)
                if parent is not None
            }
            if parents & reachable:
                reachable.add(entry.name)
                changed = True
    orphans = sorted(_applicable_entry_names(entries) - reachable)
    if orphans:
        errors.append(
            "lock entries not reachable from manifest roots via the "
            f"'# via' graph (orphans): {orphans}"
        )
    return errors


def check_installed(
    entries: list[LockEntry],
    installed: dict[str, dict[str, object]] | None,
) -> list[str]:
    """Every applicable lock entry's version must match installed metadata."""
    if installed is None:
        return [
            "installed metadata is required in full mode but was not provided"
        ]
    errors: list[str] = []
    for entry in entries:
        applies = _marker_applies(entry.marker)
        if applies is None:
            errors.append(
                f"cannot evaluate marker {entry.marker!r} of lock entry "
                f"{entry.raw_name}=={entry.version} (line {entry.lineno}); "
                f"failing closed"
            )
            continue
        if not applies:
            continue
        metadata = installed.get(entry.name)
        if metadata is None:
            errors.append(
                f"{entry.name}: not installed "
                f"(lock={entry.version}, line {entry.lineno})"
            )
            continue
        actual = str(metadata.get("version", ""))
        if Version is not None:
            try:
                equal = Version(actual) == Version(entry.version)
            except InvalidVersion:
                errors.append(
                    f"{entry.name}: unparsable versions "
                    f"(installed={actual!r}, lock={entry.version!r})"
                )
                continue
        else:  # pragma: no cover
            equal = actual == entry.version
        if not equal:
            errors.append(
                f"{entry.name}: installed={actual} lock={entry.version}"
            )
    return errors


def check_full_closure(
    roots: list[RootRequirement],
    entries: list[LockEntry],
    installed: dict[str, dict[str, object]] | None,
) -> list[str]:
    """Transitive closure from installed metadata must equal the lock set.

    BFS enqueues each distinct extras context (including the empty
    context) for a name exactly once, regardless of arrival order: a
    package reached both plainly and via ``name[extra]`` (a diamond) is
    visited twice, once per context, so extras-gated edges
    (``extra == ""`` vs ``extra == "x"``) are neither lost nor spuriously
    gained depending on which path is traversed first.  Orphan reporting
    covers only lock names applicable in the current environment.

    For each transitive edge, ``parent_branched`` is computed by
    :func:`_is_branched_parent` from the requiring (parent) name's lock
    entries in ``by_name``: more than one entry, every entry
    marker-carrying, and more than one distinct version (see
    :func:`_specifier_errors`).  When the parent is branched under this
    tightened definition, an unconditional edge constrains only child
    entries applicable here, because installed metadata represents
    only the parent's applicable branch -- the dormant branch's
    ``Requires-Dist`` is not in the lock and is verified only in
    environments where that branch applies (e.g. a win32 deferred
    branch cannot be verified by a Linux CI; same residual class as
    dormant gated edges).  Mixed sets (any unconditional parent entry)
    and same-version multi-marker parents are not branched -- an
    unconditional entry applies in every environment and same-version
    branches share ``Requires-Dist``, so no loosening is warranted
    there -- and keep the strict all-entries check, as does every
    non-branched parent.  Marker-gated edges are unchanged
    (applicable-only), and unconditional roots keep their all-entries
    check in :func:`check_roots`.
    """
    if installed is None:
        return [
            "installed metadata is required in full mode but was not provided"
        ]
    errors: list[str] = []
    by_name = _entries_by_name(entries)
    lock_names = set(by_name)
    queue: list[tuple[str, frozenset[str], str]] = []
    seen_contexts: dict[str, set[frozenset[str]]] = {}

    def enqueue(name: str, extras: frozenset[str], required_by: str) -> None:
        context = frozenset(extras)
        contexts = seen_contexts.setdefault(name, set())
        if context in contexts:
            return
        contexts.add(context)
        queue.append((name, context, required_by))

    for root in roots:
        applies = _marker_applies(root.marker, root.extras)
        if applies is None:
            errors.append(
                f"cannot evaluate manifest marker {root.marker!r} for "
                f"{_echo(root.raw)} (line {root.lineno}); failing closed"
            )
            continue
        if not applies:
            continue
        enqueue(root.name, root.extras, f"manifest line {root.lineno}")
    reachable: set[str] = set()
    index = 0
    while index < len(queue):
        name, extras, required_by = queue[index]
        index += 1
        reachable.add(name)
        metadata = installed.get(name)
        if metadata is None:
            errors.append(
                f"no installed metadata for {name!r} required by "
                f"{required_by}"
            )
            continue
        requires = metadata.get("requires") or []
        parent_branched = _is_branched_parent(by_name.get(name, []))
        for requirement_text in requires:  # type: ignore[union-attr]
            requirement_text = str(requirement_text)
            if Requirement is None:  # pragma: no cover
                errors.append(PACKAGING_MISSING_MESSAGE)
                continue
            try:
                dep = Requirement(requirement_text)
            except InvalidRequirement as exc:
                errors.append(
                    f"cannot parse installed requirement "
                    f"{_echo(requirement_text)} of {name!r}: {str(exc)[:_ECHO_LIMIT]}; failing closed"
                )
                continue
            child = normalize_name(dep.name)
            if dep.marker is not None:
                applies = _marker_applies(str(dep.marker), extras)
                if applies is None:
                    errors.append(
                        f"cannot evaluate marker {str(dep.marker)!r} of "
                        f"{_echo(requirement_text)} required by {name!r}; "
                        f"failing closed"
                    )
                    continue
                if not applies:
                    continue
            errors.extend(
                _specifier_errors(
                    by_name,
                    child,
                    str(dep.specifier),
                    f"{name!r} ({_echo(requirement_text)})",
                    frozenset(dep.extras),
                    condition_marker=str(dep.marker) if dep.marker else None,
                    parent_branched=parent_branched,
                )
            )
            enqueue(child, frozenset(dep.extras), f"{name!r}")
    missing = sorted(reachable - lock_names)
    if missing:
        errors.append(
            "packages in the transitive closure are missing from the lock "
            f"file: {missing}"
        )
    orphans = sorted(_applicable_entry_names(entries) - reachable)
    if orphans:
        errors.append(
            "lock entries not in the transitive closure of the manifest "
            f"(orphans): {orphans}"
        )
    return errors


def run_checks(
    manifest_text: str,
    lock_text: str,
    *,
    static: bool = False,
    installed: dict[str, dict[str, object]] | None = None,
) -> list[str]:
    """Run all checks over in-memory inputs. Empty list means pass."""
    if packaging is None:
        return [PACKAGING_MISSING_MESSAGE]
    roots, manifest_errors = parse_manifest_text(manifest_text)
    entries, lock_errors = parse_lock_text(lock_text)
    parse_errors = manifest_errors + lock_errors
    if parse_errors:
        return parse_errors
    errors = check_roots(roots, entries)
    if static:
        errors.extend(check_static_closure(roots, entries))
    else:
        errors.extend(check_installed(entries, installed))
        errors.extend(check_full_closure(roots, entries, installed))
    # De-duplicate while preserving order.
    deduped: list[str] = []
    seen_messages: set[str] = set()
    for error in errors:
        if error not in seen_messages:
            seen_messages.add(error)
            deduped.append(error)
    return deduped


def _installed_metadata(
    names: set[str] | None = None,
) -> dict[str, dict[str, object]]:
    """Collect *all* installed distributions' metadata.

    ``names`` is accepted for call-site compatibility but intentionally
    unused: collecting everything improves diagnostics (a reachable
    package that is installed but missing from the lock is then reported
    as missing-from-lock rather than as missing metadata) without
    widening any pass condition -- the pure check functions decide what
    is required from the manifest/closure, not from this dict's keys.
    """
    del names  # collected set is deliberately unrestricted; see docstring
    installed: dict[str, dict[str, object]] = {}
    for dist in importlib.metadata.distributions():
        try:
            dist_name = dist.metadata["Name"]
            version = dist.version
            requires = list(dist.requires or [])
        except Exception:
            continue
        if not dist_name:
            continue
        installed[normalize_name(dist_name)] = {
            "version": version,
            "requires": requires,
        }
    return installed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Verify requirements.lock.txt exactly covers requirements.txt "
            "(roots subset, specifiers, transitive closure, installed "
            "versions). --static is limited to roots/format/via-graph "
            "reachability and is not a complete closure check."
        )
    )
    parser.add_argument(
        "--manifest",
        default=str(REPO_ROOT / "requirements.txt"),
        help="path to the manifest (default: repo root requirements.txt)",
    )
    parser.add_argument(
        "--lock",
        default=str(REPO_ROOT / "requirements.lock.txt"),
        help="path to the hash lock (default: repo root requirements.lock.txt)",
    )
    parser.add_argument(
        "--static",
        action="store_true",
        help=(
            "limited pre-install mode: do not consult installed metadata; "
            "check roots coverage, strict lock format, and reachability "
            "from the lock's '# via' graph only (a transitive entry absent "
            "from the lock is invisible here -- not a full closure check)"
        ),
    )
    args = parser.parse_args(argv)
    if packaging is None:
        print(f"FAIL: {PACKAGING_MISSING_MESSAGE}", file=sys.stderr)
        return 1
    try:
        manifest_text = Path(args.manifest).read_text(encoding="utf-8")
        lock_text = Path(args.lock).read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        print(
            f"FAIL: cannot read inputs (not valid UTF-8): {exc}",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print(f"FAIL: cannot read inputs: {exc}", file=sys.stderr)
        return 1
    installed = None
    if not args.static:
        prelim_entries, _ = parse_lock_text(lock_text)
        installed = _installed_metadata({e.name for e in prelim_entries})
    errors = run_checks(
        manifest_text, lock_text, static=args.static, installed=installed
    )
    if errors:
        for error in errors:
            print(f"FAIL: {error}", file=sys.stderr)
        return 1
    roots, _ = parse_manifest_text(manifest_text)
    entries, _ = parse_lock_text(lock_text)
    mode = "static" if args.static else "full"
    print(
        f"OK: {len(roots)} manifest requirement(s) covered by "
        f"{len(entries)} lock entries in {args.manifest} / {args.lock} "
        f"(mode={mode})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
