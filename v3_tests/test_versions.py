"""Offline release checks use only tracked project inputs."""

from shutil import copyfile

import pytest

from scripts.check_versions import ROOT, check

FILES = (
    ".dockerignore",
    "Dockerfile",
    ".github/workflows/ci.yml",
    "frontend/.node-version",
    "frontend/package.json",
    "frontend/package-lock.json",
)


def test_current_build_contract():
    assert check() == (ROOT / "frontend/.node-version").read_text().strip()


@pytest.mark.parametrize(
    ("filename", "before", "after"),
    [
        ("Dockerfile", "node:26.", "node:25."),
        ("Dockerfile", "python:3.15", "python:3.12"),
        ("Dockerfile", "@sha256:", "@sha256:f"),
        ("Dockerfile", "(3, 15)", "(3, 12)"),
        ("Dockerfile", "node -p", "node -v"),
        (".dockerignore", "!frontend/.node-version", ""),
        ("frontend/.node-version", "26.", "26.1"),
        ("frontend/package.json", ">=26", ">=25"),
        ("frontend/package.json", "typescript-compiler/bin", "typescript/bin"),
        ("frontend/package.json", '"@types/node": "^26', '"@types/node": "^25'),
        ("frontend/package-lock.json", '"typescript": "^5', '"typescript": "^6'),
        ("frontend/package-lock.json", "npm:typescript@^7", "npm:typescript@^6"),
        (".github/workflows/ci.yml", "'3.10', ", ""),
        (".github/workflows/ci.yml", "['3.12', '3.15']", "['3.12']"),
        (".github/workflows/ci.yml", "frontend/.node-version", "frontend/.nvmrc"),
        (
            ".github/workflows/ci.yml",
            "python-version: ${{ matrix.python-version }}",
            "python-version: '3.12'",
        ),
    ],
)
def test_uncoordinated_updates_fail(tmp_path, filename, before, after):
    for name in FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        copyfile(ROOT / name, path)
    path = tmp_path / filename
    previous = path.read_text()
    assert before in previous
    path.write_text(previous.replace(before, after, 1))
    with pytest.raises(ValueError):
        check(tmp_path)
