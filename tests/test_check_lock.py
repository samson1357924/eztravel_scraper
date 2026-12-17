"""Offline synthetic-data tests for scripts/check_lock.py.

The checker module is loaded by path (scripts/ is not a package) and driven
purely with in-memory manifest/lock text and injected installed-metadata
dicts -- no network and no reliance on what happens to be installed.
"""

import importlib.util
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CHECKER_PATH = REPO_ROOT / "scripts" / "check_lock.py"

_spec = importlib.util.spec_from_file_location("check_lock", CHECKER_PATH)
assert _spec is not None and _spec.loader is not None
checker = importlib.util.module_from_spec(_spec)
sys.modules["check_lock"] = checker
_spec.loader.exec_module(checker)

HASH_A = "a" * 64
HASH_B = "b" * 64
HASH_C = "c" * 64
HASH_D = "d" * 64
HASH_E = "e" * 64


OTHER_PLATFORM = "win32" if sys.platform != "win32" else "linux"


def lock_entry(name, version, hashes, via, marker=None):
    suffix = f" ; {marker}" if marker else ""
    lines = [f"{name}=={version}{suffix} \\"]
    for index, digest in enumerate(hashes):
        tail = " \\" if index < len(hashes) - 1 else ""
        lines.append(f"    --hash=sha256:{digest}{tail}")
    for parent in via:
        lines.append(f"    # via {parent}")
    return "\n".join(lines)


def lock_entry_multiline_via(name, version, hashes, parents, marker=None):
    """Entry using uv's multi-parent form: bare '# via' + indented parents."""
    suffix = f" ; {marker}" if marker else ""
    lines = [f"{name}=={version}{suffix} \\"]
    for index, digest in enumerate(hashes):
        tail = " \\" if index < len(hashes) - 1 else ""
        lines.append(f"    --hash=sha256:{digest}{tail}")
    lines.append("    # via")
    for parent in parents:
        lines.append(f"    #   {parent}")
    return "\n".join(lines)


VALID_MANIFEST = "requests>=2.33.0,<3\nschedule>=1.2.0,<2\n"

VALID_LOCK = "\n".join(
    [
        "# synthetic lock header",
        lock_entry("requests", "2.34.2", [HASH_A, HASH_B], ["-r requirements.txt"]),
        lock_entry("certifi", "2026.1.1", [HASH_C], ["requests"]),
        lock_entry("schedule", "1.2.2", [HASH_D], ["-r requirements.txt"]),
    ]
) + "\n"

VALID_INSTALLED = {
    "requests": {"version": "2.34.2", "requires": ["certifi>=2017.4.17"]},
    "certifi": {"version": "2026.1.1", "requires": []},
    "schedule": {"version": "1.2.2", "requires": []},
}


def test_valid_lock_passes_full_mode():
    errors = checker.run_checks(
        VALID_MANIFEST, VALID_LOCK, static=False, installed=VALID_INSTALLED
    )
    assert errors == []


def test_valid_lock_passes_static_mode():
    errors = checker.run_checks(VALID_MANIFEST, VALID_LOCK, static=True)
    assert errors == []


def test_manifest_new_dependency_not_in_lock_fails():
    manifest = VALID_MANIFEST + "flask>=3\n"
    full_errors = checker.run_checks(
        manifest, VALID_LOCK, static=False, installed=VALID_INSTALLED
    )
    static_errors = checker.run_checks(manifest, VALID_LOCK, static=True)
    assert any("flask" in error for error in full_errors)
    assert any("flask" in error for error in static_errors)


def test_lock_orphan_entry_fails_full_mode():
    lock = VALID_LOCK + lock_entry("orphanpkg", "1.0", [HASH_E], ["requests"]) + "\n"
    installed = dict(VALID_INSTALLED)
    installed["orphanpkg"] = {"version": "1.0", "requires": []}
    errors = checker.run_checks(
        VALID_MANIFEST, lock, static=False, installed=installed
    )
    assert any("orphanpkg" in error for error in errors)


def test_lock_orphan_entry_fails_static_mode():
    # Isolated orphan subgraph: both parents are in the lock (so no
    # dangling-via error can mask the orphan report), but the subgraph
    # is unreachable from the roots.
    lock = (
        VALID_LOCK
        + lock_entry("orphana", "1.0", [HASH_E], ["orphanb"])
        + "\n"
        + lock_entry("orphanb", "1.0", [HASH_E], ["orphana"])
        + "\n"
    )
    errors = checker.run_checks(VALID_MANIFEST, lock, static=True)
    assert any("orphan" in error for error in errors)
    assert any("orphana" in error for error in errors)
    assert not any("is not in the lock file" in error for error in errors)


def test_lock_dangling_via_parent_fails_static_mode():
    lock = (
        VALID_LOCK
        + lock_entry("orphanpkg", "1.0", [HASH_E], ["ghostparent"])
        + "\n"
    )
    errors = checker.run_checks(VALID_MANIFEST, lock, static=True)
    assert any("ghostparent" in error for error in errors)
    assert any("is not in the lock file" in error for error in errors)


def test_dangling_via_isolated_reachable_entry_only_reports_dangling():
    # certifi is reachable via requests, so the extra ghost parent must
    # produce only a dangling-via report -- no orphan report.
    lock = "\n".join(
        [
            "# synthetic lock header",
            lock_entry("requests", "2.34.2", [HASH_A, HASH_B], ["-r requirements.txt"]),
            lock_entry("certifi", "2026.1.1", [HASH_C], ["requests", "ghostparent"]),
            lock_entry("schedule", "1.2.2", [HASH_D], ["-r requirements.txt"]),
        ]
    ) + "\n"
    errors = checker.run_checks(VALID_MANIFEST, lock, static=True)
    assert any("ghostparent" in error for error in errors)
    assert any("is not in the lock file" in error for error in errors)
    assert not any("orphan" in error for error in errors)


def test_root_version_not_satisfying_specifier_fails():
    manifest = "requests>=3\nschedule>=1.2.0,<2\n"
    full_errors = checker.run_checks(
        manifest, VALID_LOCK, static=False, installed=VALID_INSTALLED
    )
    static_errors = checker.run_checks(manifest, VALID_LOCK, static=True)
    assert any("requests" in error for error in full_errors)
    assert any("requests" in error for error in static_errors)


def test_installed_version_mismatch_fails():
    installed = {
        name: dict(metadata) for name, metadata in VALID_INSTALLED.items()
    }
    installed["certifi"] = {"version": "1999.1.1", "requires": []}
    errors = checker.run_checks(
        VALID_MANIFEST, VALID_LOCK, static=False, installed=installed
    )
    assert any("certifi" in error for error in errors)


def test_transitive_specifier_not_satisfied_by_lock_fails():
    installed = {
        name: dict(metadata) for name, metadata in VALID_INSTALLED.items()
    }
    installed["requests"] = {
        "version": "2.34.2",
        "requires": ["certifi>=2999"],
    }
    errors = checker.run_checks(
        VALID_MANIFEST, VALID_LOCK, static=False, installed=installed
    )
    assert any("certifi" in error for error in errors)


def test_transitive_dependency_missing_from_lock_fails():
    installed = {
        name: dict(metadata) for name, metadata in VALID_INSTALLED.items()
    }
    installed["requests"] = {
        "version": "2.34.2",
        "requires": ["certifi>=2017.4.17", "missingdep>=1"],
    }
    installed["missingdep"] = {"version": "1.0", "requires": []}
    errors = checker.run_checks(
        VALID_MANIFEST, VALID_LOCK, static=False, installed=installed
    )
    assert any("missingdep" in error for error in errors)


# Each case is a single-point mutation of the *complete* VALID_LOCK (the
# empty case excepted), asserted against the specific reason keyword, so a
# downstream error (missing root, orphan, ...) cannot mask a parser
# regression: swallowing the parser error makes the keyword disappear.
MALFORMED_LOCKS = {
    "duplicate_entry": (
        VALID_LOCK
        + lock_entry("requests", "2.34.2", [HASH_E], ["-r requirements.txt"])
        + "\n",
        "duplicate",
    ),
    "missing_hash": (
        VALID_LOCK.replace(
            f"certifi==2026.1.1 \\\n    --hash=sha256:{HASH_C}\n",
            "certifi==2026.1.1\n",
        ),
        "hash",
    ),
    "short_hash": (VALID_LOCK.replace(HASH_C, "c" * 32), "malformed hash continuation"),
    "option_line": (
        VALID_LOCK.replace(
            "# synthetic lock header\n",
            "# synthetic lock header\n--index-url https://example.invalid/simple\n",
            1,
        ),
        "option",
    ),
    "extras_entry": (
        VALID_LOCK.replace("requests==2.34.2", "requests[socks]==2.34.2", 1),
        "extras",
    ),
    "url_entry": (
        VALID_LOCK.replace(
            "requests==2.34.2 \\\n",
            "requests @ https://example.invalid/requests-2.34.2.tar.gz\n",
            1,
        ),
        "URL",
    ),
    "bare_url_line": (
        VALID_LOCK.replace(
            "# synthetic lock header\n",
            "# synthetic lock header\nhttps://example.invalid/requests-2.34.2.tar.gz\n",
            1,
        ),
        "URL",
    ),
    "non_exact_specifier": (
        VALID_LOCK.replace("requests==2.34.2", "requests>=2.33.0", 1),
        "malformed entry",
    ),
    "empty_lock": ("# only a header comment\n", "no entries"),
}


@pytest.mark.parametrize(
    "lock_text,keyword",
    MALFORMED_LOCKS.values(),
    ids=MALFORMED_LOCKS.keys(),
)
def test_malformed_lock_fails(lock_text, keyword):
    errors = checker.run_checks(VALID_MANIFEST, lock_text, static=True)
    assert errors != []
    assert any(keyword in error for error in errors), errors


def test_marker_split_entries_are_preserved_as_list():
    lock = "\n".join(
        [
            lock_entry(
                "example",
                "1.0",
                [HASH_A],
                ["-r requirements.txt"],
                marker='python_version < "3.12"',
            ),
            lock_entry(
                "example",
                "2.0",
                [HASH_B],
                ["-r requirements.txt"],
                marker='python_version >= "3.12"',
            ),
        ]
    )
    entries, errors = checker.parse_lock_text(lock)
    assert errors == []
    assert [entry.version for entry in entries] == ["1.0", "2.0"]
    assert entries[0].marker != entries[1].marker


def test_packaging_falls_back_to_pip_vendor(monkeypatch):
    try:
        import pip._vendor.packaging  # noqa: F401
    except ImportError:
        pytest.skip("pip vendored packaging unavailable in this environment")
    fallback_spec = importlib.util.spec_from_file_location(
        "check_lock_fallback", CHECKER_PATH
    )
    assert fallback_spec is not None and fallback_spec.loader is not None
    fallback = importlib.util.module_from_spec(fallback_spec)
    monkeypatch.setitem(sys.modules, "packaging", None)
    monkeypatch.setitem(sys.modules, "check_lock_fallback", fallback)
    fallback_spec.loader.exec_module(fallback)
    assert fallback.packaging is not None
    assert "pip._vendor.packaging" in fallback.packaging.__name__
    assert fallback.canonicalize_name("Charset_Normalizer") == "charset-normalizer"
    assert fallback._marker_applies('python_version >= "3.0"', frozenset()) is True


def test_missing_packaging_fails_closed(monkeypatch):
    monkeypatch.setattr(checker, "packaging", None)
    errors = checker.run_checks(
        VALID_MANIFEST, VALID_LOCK, static=False, installed=VALID_INSTALLED
    )
    assert errors != []
    assert any("packaging" in error for error in errors)
    assert checker.main(["--static"]) == 1


def test_main_static_on_synthetic_files(tmp_path):
    manifest_path = tmp_path / "requirements.txt"
    lock_path = tmp_path / "requirements.lock.txt"
    manifest_path.write_text(VALID_MANIFEST, encoding="utf-8")
    lock_path.write_text(VALID_LOCK, encoding="utf-8")
    assert (
        checker.main(
            [
                "--static",
                "--manifest",
                str(manifest_path),
                "--lock",
                str(lock_path),
            ]
        )
        == 0
    )
    manifest_path.write_text(
        VALID_MANIFEST + "brandnewdep>=1\n", encoding="utf-8"
    )
    assert (
        checker.main(
            [
                "--static",
                "--manifest",
                str(manifest_path),
                "--lock",
                str(lock_path),
            ]
        )
        == 1
    )


# ---------------------------------------------------------------------------
# Multi-parent '# via' parsing (uv form) and real-lock integration
# ---------------------------------------------------------------------------


def test_parse_multiline_via_parents():
    lock = "\n".join(
        [
            lock_entry_multiline_via(
                "leafpkg", "1.0", [HASH_E], ["parent-a", "parent-b"]
            ),
            lock_entry("otherpkg", "2.0", [HASH_A], ["leafpkg"]),
        ]
    )
    entries, errors = checker.parse_lock_text(lock)
    assert errors == []
    assert entries[0].via == ["parent-a", "parent-b"]
    # The pending-via state resets at the next entry.
    assert entries[1].via == ["leafpkg"]


def test_static_closure_synthetic_multiline_via_passes():
    lock = "\n".join(
        [
            "# synthetic lock header",
            lock_entry("requests", "2.34.2", [HASH_A, HASH_B], ["-r requirements.txt"]),
            lock_entry("schedule", "1.2.2", [HASH_D], ["-r requirements.txt"]),
            lock_entry("midpkg", "1.0", [HASH_C], ["requests"]),
            lock_entry_multiline_via("leafpkg", "1.0", [HASH_E], ["midpkg", "schedule"]),
        ]
    ) + "\n"
    assert checker.run_checks(VALID_MANIFEST, lock, static=True) == []


def test_static_closure_real_audit_lock_no_orphan_false_positive():
    manifest_text = (REPO_ROOT / "requirements-audit.txt").read_text(
        encoding="utf-8"
    )
    lock_text = (REPO_ROOT / "requirements-audit.lock.txt").read_text(
        encoding="utf-8"
    )
    roots, manifest_errors = checker.parse_manifest_text(manifest_text)
    entries, lock_errors = checker.parse_lock_text(lock_text)
    assert manifest_errors == []
    assert lock_errors == []
    # packaging==... / requests==... in this lock use the multi-parent
    # form; their children must not be misreported as orphans.
    by_raw = {entry.raw_name: entry for entry in entries}
    assert by_raw["packaging"].via == ["pip-audit", "pip-requirements-parser"]
    assert by_raw["requests"].via == ["cachecontrol", "pip-audit"]
    errors = checker.check_static_closure(roots, entries)
    assert not any("orphan" in error for error in errors)
    assert errors == []


def test_truncated_hash_block_blank_and_comment_lines():
    blank_lock = (
        "requests==1.0 \\\n"
        "\n"
        f"    --hash=sha256:{HASH_A}\n"
        "    # via -r requirements.txt\n"
    )
    _, blank_errors = checker.parse_lock_text(blank_lock)
    assert any("truncated" in error for error in blank_errors)
    comment_lock = (
        "requests==1.0 \\\n"
        "    # via requests\n"
        f"    --hash=sha256:{HASH_A}\n"
    )
    _, comment_errors = checker.parse_lock_text(comment_lock)
    assert any("truncated" in error for error in comment_errors)


def test_long_malformed_line_echo_is_truncated():
    lock = VALID_LOCK.replace(
        "# synthetic lock header\n",
        "# synthetic lock header\n" + "x" * 500 + "\n",
        1,
    )
    _, errors = checker.parse_lock_text(lock)
    assert any("malformed entry" in error for error in errors)
    assert "x" * 201 not in "\n".join(errors)


# ---------------------------------------------------------------------------
# Marker / extras downstream semantics
# ---------------------------------------------------------------------------


def test_marker_applies_direct_regressions():
    # Empty extras must evaluate against extra == "" (not be skipped).
    assert checker._marker_applies('python_version >= "3.0"', frozenset()) is True
    assert checker._marker_applies("extra == 'socks'", frozenset()) is False
    assert checker._marker_applies("extra == 'socks'", frozenset({"socks"})) is True
    assert checker._marker_applies("extra == 'socks'", {"socks"}) is True
    assert checker._marker_applies(None, frozenset()) is True


SOCKS_INSTALLED = {
    "requests": {
        "version": "2.34.2",
        "requires": [
            "certifi>=2017.4.17",
            "PySocks>=1.5,<2 ; extra == 'socks'",
        ],
    },
    "certifi": {"version": "2026.1.1", "requires": []},
    "pysocks": {"version": "1.7.1", "requires": []},
    "schedule": {"version": "1.2.2", "requires": []},
}
SOCKS_MANIFEST = "requests[socks]>=2.33.0,<3\nschedule>=1.2.0,<2\n"
SOCKS_LOCK_WITH = VALID_LOCK + lock_entry("pysocks", "1.7.1", [HASH_E], ["requests"]) + "\n"


def test_socks_extra_gated_transitive_appears_with_extra():
    assert (
        checker.run_checks(
            SOCKS_MANIFEST, SOCKS_LOCK_WITH, static=False, installed=SOCKS_INSTALLED
        )
        == []
    )
    errors = checker.run_checks(
        SOCKS_MANIFEST, VALID_LOCK, static=False, installed=SOCKS_INSTALLED
    )
    assert any("pysocks" in error for error in errors)


def test_socks_extra_gated_transitive_absent_without_extra():
    assert (
        checker.run_checks(
            VALID_MANIFEST, VALID_LOCK, static=False, installed=SOCKS_INSTALLED
        )
        == []
    )
    errors = checker.run_checks(
        VALID_MANIFEST, SOCKS_LOCK_WITH, static=False, installed=SOCKS_INSTALLED
    )
    assert any("pysocks" in error for error in errors)
    assert any("orphan" in error for error in errors)


def test_python_version_marker_dependency_inclusion():
    manifest = "parentpkg>=1\n"
    installed = {
        "parentpkg": {
            "version": "1.0",
            "requires": [
                'currentdep>=1 ; python_version >= "3.0"',
                'olddep>=1 ; python_version < "3.0"',
            ],
        },
        "currentdep": {"version": "1.0", "requires": []},
        "olddep": {"version": "1.0", "requires": []},
    }
    lock = "\n".join(
        [
            lock_entry("parentpkg", "1.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry("currentdep", "1.0", [HASH_B], ["parentpkg"]),
        ]
    ) + "\n"
    assert checker.run_checks(manifest, lock, static=False, installed=installed) == []
    lock_without_current = lock_entry(
        "parentpkg", "1.0", [HASH_A], ["-r requirements.txt"]
    ) + "\n"
    errors = checker.run_checks(
        manifest, lock_without_current, static=False, installed=installed
    )
    assert any("currentdep" in error for error in errors)
    assert not any("olddep" in error for error in errors)


def test_sys_platform_marker_dependency_inclusion():
    manifest = "parentpkg>=1\n"
    installed = {
        "parentpkg": {
            "version": "1.0",
            "requires": [
                f'platformcurrent>=1 ; sys_platform == "{sys.platform}"',
                f'platformother>=1 ; sys_platform == "{OTHER_PLATFORM}"',
            ],
        },
        "platformcurrent": {"version": "1.0", "requires": []},
        "platformother": {"version": "1.0", "requires": []},
    }
    lock = "\n".join(
        [
            lock_entry("parentpkg", "1.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry("platformcurrent", "1.0", [HASH_B], ["parentpkg"]),
        ]
    ) + "\n"
    assert checker.run_checks(manifest, lock, static=False, installed=installed) == []
    lock_parent_only = lock_entry(
        "parentpkg", "1.0", [HASH_A], ["-r requirements.txt"]
    ) + "\n"
    errors = checker.run_checks(
        manifest, lock_parent_only, static=False, installed=installed
    )
    assert any("platformcurrent" in error for error in errors)
    assert not any("platformother" in error for error in errors)


def test_marker_split_transitive_applicable_version_checked():
    # The edge gated to this environment requires splitpkg>=2; the
    # entry for the other partition (1.0) is not applicable here and
    # must not be reported, the applicable 2.0 is selected.
    manifest = "parentpkg>=1\n"
    installed = {
        "parentpkg": {
            "version": "1.0",
            "requires": [
                'splitpkg>=2 ; python_version >= "3.0"',
                'splitpkg>=1,<2 ; python_version < "3.0"',
            ],
        },
        "splitpkg": {"version": "2.0", "requires": []},
    }
    lock = "\n".join(
        [
            lock_entry("parentpkg", "1.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry(
                "splitpkg",
                "2.0",
                [HASH_B],
                ["parentpkg"],
                marker='python_version >= "3.0"',
            ),
            lock_entry(
                "splitpkg",
                "1.0",
                [HASH_C],
                ["parentpkg"],
                marker='python_version < "3.0"',
            ),
        ]
    ) + "\n"
    assert checker.run_checks(manifest, lock, static=False, installed=installed) == []
    # Applicable entry at the wrong version is still caught.
    installed["splitpkg"] = {"version": "1.5", "requires": []}
    bad_lock = lock.replace("splitpkg==2.0", "splitpkg==1.5")
    errors = checker.run_checks(manifest, bad_lock, static=False, installed=installed)
    assert any("splitpkg" in error for error in errors)
    assert any("do not satisfy" in error for error in errors)


def test_unconditional_transitive_spec_blocks_dormant_entry():
    manifest = "parentpkg>=1\n"
    installed = {
        "parentpkg": {"version": "1.0", "requires": ["splitpkg>=2"]},
        "splitpkg": {"version": "2.0", "requires": []},
    }
    lock = "\n".join(
        [
            lock_entry("parentpkg", "1.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry(
                "splitpkg",
                "2.0",
                [HASH_B],
                ["parentpkg"],
                marker='python_version >= "3.0"',
            ),
            lock_entry(
                "splitpkg",
                "1.0",
                [HASH_C],
                ["parentpkg"],
                marker=f'sys_platform == "{OTHER_PLATFORM}"',
            ),
        ]
    ) + "\n"
    errors = checker.run_checks(manifest, lock, static=False, installed=installed)
    assert any("splitpkg" in error for error in errors)
    assert any("1.0" in error for error in errors)
    assert any("do not satisfy" in error for error in errors)


def _branched_parent_case(
    *,
    applicable_child_version="2.0",
    include_applicable_child=True,
    extra_child_root=False,
):
    # Marker strings are built from sys.platform so the applicable /
    # dormant partition is correct on any host platform.
    current_marker = f'sys_platform == "{sys.platform}"'
    other_marker = f'sys_platform != "{sys.platform}"'
    manifest = "parentpkg>=1\n" + ("childpkg>=2\n" if extra_child_root else "")
    lock_parts = [
        lock_entry(
            "parentpkg",
            "2.0",
            [HASH_A],
            ["-r requirements.txt"],
            marker=current_marker,
        ),
        lock_entry(
            "parentpkg",
            "1.0",
            [HASH_B],
            ["-r requirements.txt"],
            marker=other_marker,
        ),
    ]
    if include_applicable_child:
        lock_parts.append(
            lock_entry(
                "childpkg",
                applicable_child_version,
                [HASH_C],
                ["parentpkg"],
                marker=current_marker,
            )
        )
    lock_parts.append(
        lock_entry(
            "childpkg", "1.0", [HASH_D], ["parentpkg"], marker=other_marker
        )
    )
    lock = "\n".join(lock_parts) + "\n"
    installed = {
        # The installed parent is the branch applicable here; its edge
        # to childpkg is unconditional.
        "parentpkg": {"version": "2.0", "requires": ["childpkg>=2"]},
        "childpkg": {"version": applicable_child_version, "requires": []},
    }
    return manifest, lock, installed


def test_branched_parent_unconditional_edge_ignores_dormant_child():
    # Both parent and child are marker-split; the installed (applicable)
    # parent's unconditional childpkg>=2 must not be applied to the
    # dormant childpkg 1.0 entry belonging to the other branch.
    manifest, lock, installed = _branched_parent_case()
    assert checker.run_checks(manifest, lock, static=True) == []
    assert checker.run_checks(manifest, lock, static=False, installed=installed) == []


def test_branched_parent_applicable_child_violation_blocked():
    manifest, lock, installed = _branched_parent_case(
        applicable_child_version="1.5"
    )
    errors = checker.run_checks(manifest, lock, static=False, installed=installed)
    assert errors != []
    assert any(
        "childpkg" in error and "1.5" in error and "do not satisfy" in error
        for error in errors
    ), errors


def test_branched_parent_missing_applicable_child_blocked():
    manifest, lock, installed = _branched_parent_case(
        include_applicable_child=False
    )
    errors = checker.run_checks(manifest, lock, static=False, installed=installed)
    assert errors != []
    assert any(
        "childpkg" in error
        and ("no lock entry" in error or "missing" in error)
        and "applies" in error
        for error in errors
    ), errors


def test_unconditional_child_root_still_blocks_dormant_under_branched_parent():
    # An unconditional manifest root keeps its all-entries check even
    # when the transitive parent is branched: the dormant childpkg 1.0
    # still violates childpkg>=2.
    manifest, lock, installed = _branched_parent_case(extra_child_root=True)
    static_errors = checker.run_checks(manifest, lock, static=True)
    full_errors = checker.run_checks(
        manifest, lock, static=False, installed=installed
    )
    for errors in (static_errors, full_errors):
        assert errors != []
        assert any(
            "childpkg" in error
            and "1.0" in error
            and "do not satisfy" in error
            for error in errors
        ), errors


def test_mixed_unconditional_and_marker_parent_not_branched():
    # Tightened definition: a mixed parent set (an unconditional 2.0
    # entry plus a marker 1.0 entry) is NOT branched -- distinct
    # versions are two, so only the all-marker condition blocks it;
    # the unconditional entry applies in every environment, so its
    # installed unconditional edge childpkg>=2 still constrains the
    # dormant child entry and the bad dormant 0.5 must be blocked.
    current_marker = f'sys_platform == "{sys.platform}"'
    other_marker = f'sys_platform != "{sys.platform}"'
    manifest = "parentpkg>=1\n"
    lock = "\n".join(
        [
            lock_entry("parentpkg", "2.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry(
                "parentpkg",
                "1.0",
                [HASH_B],
                ["-r requirements.txt"],
                marker=other_marker,
            ),
            lock_entry(
                "childpkg", "2.0", [HASH_C], ["parentpkg"], marker=current_marker
            ),
            lock_entry(
                "childpkg", "0.5", [HASH_D], ["parentpkg"], marker=other_marker
            ),
        ]
    ) + "\n"
    installed = {
        "parentpkg": {"version": "2.0", "requires": ["childpkg>=2"]},
        "childpkg": {"version": "2.0", "requires": []},
    }
    errors = checker.run_checks(manifest, lock, static=False, installed=installed)
    assert errors != []
    assert any(
        "childpkg" in error and "0.5" in error and "do not satisfy" in error
        for error in errors
    ), errors


def test_same_version_multi_marker_parent_not_branched():
    # Tightened definition: same-version multi-marker parents are NOT
    # branched (all entries carry markers but there is a single
    # distinct version).  Both branches share the same Requires-Dist,
    # so the unconditional edge childpkg>=2 still constrains the
    # dormant child entry and the bad dormant 0.5 must be blocked.
    current_marker = f'sys_platform == "{sys.platform}"'
    other_marker = f'sys_platform != "{sys.platform}"'
    manifest = "parentpkg>=1\n"
    lock = "\n".join(
        [
            lock_entry(
                "parentpkg",
                "2.0",
                [HASH_A],
                ["-r requirements.txt"],
                marker=current_marker,
            ),
            lock_entry(
                "parentpkg",
                "2.0",
                [HASH_B],
                ["-r requirements.txt"],
                marker=other_marker,
            ),
            lock_entry(
                "childpkg", "2.0", [HASH_C], ["parentpkg"], marker=current_marker
            ),
            lock_entry(
                "childpkg", "0.5", [HASH_D], ["parentpkg"], marker=other_marker
            ),
        ]
    ) + "\n"
    installed = {
        "parentpkg": {"version": "2.0", "requires": ["childpkg>=2"]},
        "childpkg": {"version": "2.0", "requires": []},
    }
    errors = checker.run_checks(manifest, lock, static=False, installed=installed)
    assert errors != []
    assert any(
        "childpkg" in error and "0.5" in error and "do not satisfy" in error
        for error in errors
    ), errors


def test_equivalent_version_spellings_parent_not_branched():
    # Distinct versions are counted after Version normalization:
    # parent entries 2.0 and 2.0.0 (both marker-carrying) are a single
    # distinct version, so the parent is NOT branched, the
    # unconditional edge childpkg>=2 still constrains the dormant
    # child entry, and the bad dormant 0.5 must be blocked.  Counting
    # raw version strings instead would wrongly flip this to branched.
    current_marker = f'sys_platform == "{sys.platform}"'
    other_marker = f'sys_platform != "{sys.platform}"'
    manifest = "parentpkg>=1\n"
    lock = "\n".join(
        [
            lock_entry(
                "parentpkg",
                "2.0",
                [HASH_A],
                ["-r requirements.txt"],
                marker=current_marker,
            ),
            lock_entry(
                "parentpkg",
                "2.0.0",
                [HASH_B],
                ["-r requirements.txt"],
                marker=other_marker,
            ),
            lock_entry(
                "childpkg", "2.0", [HASH_C], ["parentpkg"], marker=current_marker
            ),
            lock_entry(
                "childpkg", "0.5", [HASH_D], ["parentpkg"], marker=other_marker
            ),
        ]
    ) + "\n"
    installed = {
        "parentpkg": {"version": "2.0", "requires": ["childpkg>=2"]},
        "childpkg": {"version": "2.0", "requires": []},
    }
    errors = checker.run_checks(manifest, lock, static=False, installed=installed)
    assert errors != []
    assert any(
        "childpkg" in error and "0.5" in error and "do not satisfy" in error
        for error in errors
    ), errors


def test_legal_marker_split_both_versions_within_range_passes():
    manifest = "filelock>=3,<5\n"
    lock = "\n".join(
        [
            lock_entry(
                "filelock",
                "3.9",
                [HASH_A],
                ["-r requirements.txt"],
                marker="python_full_version < '3.11'",
            ),
            lock_entry(
                "filelock",
                "4.6",
                [HASH_B],
                ["-r requirements.txt"],
                marker="python_full_version >= '3.11'",
            ),
        ]
    ) + "\n"
    assert checker.run_checks(manifest, lock, static=True) == []


def test_dormant_entry_violating_unconditional_root_spec_blocked():
    lock = (
        VALID_LOCK
        + lock_entry(
            "requests",
            "2.19.0",
            [HASH_E],
            ["-r requirements.txt"],
            marker=f'sys_platform == "{OTHER_PLATFORM}"',
        )
        + "\n"
    )
    errors = checker.run_checks(VALID_MANIFEST, lock, static=True)
    assert any("2.19" in error for error in errors)
    assert any("do not satisfy" in error for error in errors)


def test_gated_root_split_uv_style_passes_static_and_full():
    # uv-style gated split: an unconditional floor plus companion gated
    # roots for this platform vs elsewhere, with matching split entries.
    # The dormant entry (1.5 elsewhere) violates the gated >=2 spec that
    # applies here, but that spec constrains only applicable entries.
    current_marker = f'sys_platform == "{sys.platform}"'
    other_marker = f'sys_platform != "{sys.platform}"'
    manifest = (
        "foopkg>=1\n"
        f'foopkg>=2 ; {current_marker}\n'
        f"foopkg<2 ; {other_marker}\n"
    )
    lock = "\n".join(
        [
            lock_entry(
                "foopkg", "2.5", [HASH_A], ["-r requirements.txt"], marker=current_marker
            ),
            lock_entry(
                "foopkg", "1.5", [HASH_B], ["-r requirements.txt"], marker=other_marker
            ),
        ]
    ) + "\n"
    assert checker.run_checks(manifest, lock, static=True) == []
    installed = {"foopkg": {"version": "2.5", "requires": []}}
    assert checker.run_checks(manifest, lock, static=False, installed=installed) == []


def test_gated_root_applicable_entry_violation_blocked():
    current_marker = f'sys_platform == "{sys.platform}"'
    other_marker = f'sys_platform != "{sys.platform}"'
    manifest = (
        "foopkg>=1\n"
        f'foopkg>=2 ; {current_marker}\n'
        f"foopkg<2 ; {other_marker}\n"
    )
    lock = "\n".join(
        [
            lock_entry(
                "foopkg", "1.9", [HASH_A], ["-r requirements.txt"], marker=current_marker
            ),
            lock_entry(
                "foopkg", "1.5", [HASH_B], ["-r requirements.txt"], marker=other_marker
            ),
        ]
    ) + "\n"
    errors = checker.run_checks(manifest, lock, static=True)
    assert any("foopkg" in error for error in errors)
    assert any("1.9" in error for error in errors)
    assert any("do not satisfy" in error for error in errors)


def test_nonapplicable_transitive_edge_spec_not_included():
    # Matrix fix: a transitive edge whose own marker does not apply in
    # this environment contributes no specifier (and no closure member)
    # here, even though its dormant lock entry violates that spec.
    manifest = "parentpkg>=1\n"
    installed = {
        "parentpkg": {
            "version": "1.0",
            "requires": [f'winchild>=99 ; sys_platform == "{OTHER_PLATFORM}"'],
        },
        "winchild": {"version": "1.0", "requires": []},
    }
    lock = "\n".join(
        [
            lock_entry("parentpkg", "1.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry(
                "winchild",
                "1.0",
                [HASH_B],
                ["parentpkg"],
                marker=f'sys_platform == "{OTHER_PLATFORM}"',
            ),
        ]
    ) + "\n"
    assert checker.run_checks(manifest, lock, static=False, installed=installed) == []


def test_root_marker_not_applicable_not_required_in_lock():
    manifest = (
        VALID_MANIFEST
        + f'winonlypkg>=1 ; sys_platform == "{OTHER_PLATFORM}"\n'
    )
    assert checker.run_checks(manifest, VALID_LOCK, static=True) == []


def test_dormant_transitive_entry_not_orphan_or_installed_mismatch():
    installed = {
        name: dict(metadata) for name, metadata in VALID_INSTALLED.items()
    }
    installed["requests"] = {
        "version": "2.34.2",
        "requires": [
            "certifi>=2017.4.17",
            f'winonlydep>=1 ; sys_platform == "{OTHER_PLATFORM}"',
        ],
    }
    lock = (
        VALID_LOCK
        + lock_entry(
            "winonlydep",
            "1.0",
            [HASH_E],
            ["requests"],
            marker=f'sys_platform == "{OTHER_PLATFORM}"',
        )
        + "\n"
    )
    # winonlydep is neither installed nor reachable here -> still passes.
    assert (
        checker.run_checks(VALID_MANIFEST, lock, static=False, installed=installed)
        == []
    )


def test_dormant_static_entries_not_reported_as_orphans():
    lock = (
        VALID_LOCK
        + lock_entry(
            "winparent",
            "1.0",
            [HASH_E],
            ["winchild"],
            marker=f'sys_platform == "{OTHER_PLATFORM}"',
        )
        + "\n"
        + lock_entry(
            "winchild",
            "1.0",
            [HASH_E],
            ["winparent"],
            marker=f'sys_platform == "{OTHER_PLATFORM}"',
        )
        + "\n"
    )
    errors = checker.run_checks(VALID_MANIFEST, lock, static=True)
    assert not any("orphan" in error for error in errors)
    assert errors == []


def test_bfs_diamond_extras_both_orders():
    installed = {
        "apkg": {"version": "1.0", "requires": ["ppkg>=1"]},
        "bpkg": {"version": "1.0", "requires": ["ppkg[x]>=1"]},
        "ppkg": {
            "version": "1.0",
            "requires": ['qdep>=1 ; extra == ""', 'rdep>=1 ; extra == "x"'],
        },
        "qdep": {"version": "1.0", "requires": []},
        "rdep": {"version": "1.0", "requires": []},
    }
    lock = "\n".join(
        [
            lock_entry("apkg", "1.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry("bpkg", "1.0", [HASH_B], ["-r requirements.txt"]),
            lock_entry("ppkg", "1.0", [HASH_C], ["apkg"]),
            lock_entry("qdep", "1.0", [HASH_D], ["ppkg"]),
            lock_entry("rdep", "1.0", [HASH_E], ["ppkg"]),
        ]
    ) + "\n"
    for manifest in ("apkg>=1\nbpkg>=1\n", "bpkg>=1\napkg>=1\n"):
        errors = checker.run_checks(
            manifest, lock, static=False, installed=installed
        )
        assert errors == [], (manifest, errors)


def test_depth3_closure_chain_passes_and_deep_missing_fails():
    manifest = "chaina>=1\n"
    installed = {
        "chaina": {"version": "1.0", "requires": ["chainb>=1"]},
        "chainb": {"version": "1.0", "requires": ["chainc>=1"]},
        "chainc": {"version": "1.0", "requires": ["chaind>=1"]},
        "chaind": {"version": "1.0", "requires": []},
    }
    lock = "\n".join(
        [
            lock_entry("chaina", "1.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry("chainb", "1.0", [HASH_B], ["chaina"]),
            lock_entry("chainc", "1.0", [HASH_C], ["chainb"]),
            lock_entry("chaind", "1.0", [HASH_D], ["chainc"]),
        ]
    ) + "\n"
    assert checker.run_checks(manifest, lock, static=False, installed=installed) == []
    shallow_lock = "\n".join(
        [
            lock_entry("chaina", "1.0", [HASH_A], ["-r requirements.txt"]),
            lock_entry("chainb", "1.0", [HASH_B], ["chaina"]),
            lock_entry("chainc", "1.0", [HASH_C], ["chainb"]),
        ]
    ) + "\n"
    errors = checker.run_checks(
        manifest, shallow_lock, static=False, installed=installed
    )
    assert any("chaind" in error for error in errors)


def test_name_normalization_positive():
    assert checker.normalize_name("Charset_Normalizer") == "charset-normalizer"
    manifest = "Charset_Normalizer>=3\n"
    lock = (
        lock_entry(
            "charset-normalizer", "3.4.0", [HASH_A], ["-r requirements.txt"]
        )
        + "\n"
    )
    installed = {
        "charset-normalizer": {"version": "3.4.0", "requires": []}
    }
    assert checker.run_checks(manifest, lock, static=False, installed=installed) == []


# ---------------------------------------------------------------------------
# main() full mode with stubbed installed metadata, file errors
# ---------------------------------------------------------------------------


def test_main_full_mode_stubbed_installed_metadata(tmp_path, monkeypatch):
    manifest_path = tmp_path / "requirements.txt"
    lock_path = tmp_path / "requirements.lock.txt"
    manifest_path.write_text(VALID_MANIFEST, encoding="utf-8")
    lock_path.write_text(VALID_LOCK, encoding="utf-8")
    argv = [
        "--manifest",
        str(manifest_path),
        "--lock",
        str(lock_path),
    ]
    monkeypatch.setattr(
        checker, "_installed_metadata", lambda names=None, *a, **k: VALID_INSTALLED
    )
    assert checker.main(argv) == 0
    bad_installed = {
        name: dict(metadata)
        for name, metadata in VALID_INSTALLED.items()
    }
    bad_installed["certifi"] = {"version": "1999.1.1", "requires": []}
    monkeypatch.setattr(
        checker, "_installed_metadata", lambda names=None, *a, **k: bad_installed
    )
    assert checker.main(argv) == 1


def test_main_missing_file_fails_cleanly(tmp_path):
    assert (
        checker.main(
            [
                "--static",
                "--manifest",
                str(tmp_path / "nope.txt"),
                "--lock",
                str(tmp_path / "nope.lock.txt"),
            ]
        )
        == 1
    )


def test_main_non_utf8_input_fails_cleanly(tmp_path):
    manifest_path = tmp_path / "requirements.txt"
    lock_path = tmp_path / "requirements.lock.txt"
    manifest_path.write_bytes(b"\xff\xfe not utf-8\n")
    lock_path.write_text(VALID_LOCK, encoding="utf-8")
    assert (
        checker.main(
            [
                "--static",
                "--manifest",
                str(manifest_path),
                "--lock",
                str(lock_path),
            ]
        )
        == 1
    )
    # Also when the *lock* is the undecodable input.
    manifest_path.write_text(VALID_MANIFEST, encoding="utf-8")
    lock_path.write_bytes(b"\xff\xfe not utf-8\n")
    assert (
        checker.main(
            [
                "--static",
                "--manifest",
                str(manifest_path),
                "--lock",
                str(lock_path),
            ]
        )
        == 1
    )
