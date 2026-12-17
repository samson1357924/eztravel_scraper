#!/usr/bin/env bash
# Shared compileall entry point for CI (.github/workflows/ci.yml) and
# tests/test_ci_compileall.py: both run this exact script, so the
# filename handling exercised in tests is the handling CI gets.
#
# Failure semantics (fail-closed):
#   * `set -euo pipefail`: any failing command aborts non-zero.
#   * The file list is redirected to a temp file first (not process
#     substitution, which would hide `git ls-files` failure behind the
#     reader's exit status). If the cwd is not a git work tree, the
#     redirection fails and `set -e` propagates that failure.
#   * Empty-list guard: with no tracked .py files we exit 1 instead of
#     calling compileall with no arguments (which would compile the
#     cwd/sys.path and could exit 0 having checked nothing).
#   * Filenames are handled losslessly: `git ls-files -z` emits
#     NUL-terminated entries and the quoted "${files[@]}" expansion
#     passes each entry as a single argv word, so names containing
#     spaces, newlines, unicode or glob characters survive intact
#     (the old `$(git ls-files '*.py')` form word-split on spaces and
#     then silently exited 0 via compileall's "Can't list" path).
#   * `--` ends compileall's option parsing (argparse-based CLI,
#     verified locally and in CPython 3.10 source) so a tracked file
#     literally named e.g. `-dash.py` is compiled as a file instead
#     of being misparsed as options.
set -euo pipefail

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
git ls-files -z -- '*.py' > "$tmp"

mapfile -d '' -t files < "$tmp"

if [ "${#files[@]}" -eq 0 ]; then
    echo "compile_all.sh: no tracked .py files found (git ls-files '*.py' is empty); refusing to run compileall with no arguments" >&2
    exit 1
fi

"${PYTHON:-python}" -m compileall -q -- "${files[@]}"
