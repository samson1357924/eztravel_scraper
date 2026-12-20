"""Offline release checks use only tracked project inputs."""

import re
from shutil import copyfile

import pytest

from scripts.check_versions import CPYTHON_SHA256, OPENSSL_SHA256, ROOT, check

FILES = (
    ".dockerignore",
    "Dockerfile",
    ".github/workflows/ci.yml",
    "frontend/.node-version",
    "frontend/package.json",
    "frontend/package-lock.json",
)


def copy_inputs(tmp_path):
    for name in FILES:
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        copyfile(ROOT / name, path)


def test_current_build_contract():
    assert check() == (ROOT / "frontend/.node-version").read_text().strip()


@pytest.mark.parametrize(
    ("filename", "before", "after"),
    [
        ("Dockerfile", "node:26.", "node:25."),
        ("Dockerfile", "python:3.15", "python:3.12"),
        ("Dockerfile", "@sha256:", "@sha256:f"),
        ("Dockerfile", "slim-trixie", "slim-bookworm"),
        ("Dockerfile", "AS openssl", "AS other"),
        ("Dockerfile", "COPY --from=openssl", "COPY --from=ui"),
        ("Dockerfile", "github.com/openssl", "example.org/openssl"),
        ("Dockerfile", OPENSSL_SHA256, "0" * 64),
        ("Dockerfile", CPYTHON_SHA256, "0" * 64),
        ("Dockerfile", "openssl-4.1.1.tar.gz", "openssl-4.1.2.tar.gz"),
        ("Dockerfile", "!= '4.1.1'", "!= '3.6.5'"),
        ("Dockerfile", "www.python.org", "example.org"),
        ("Dockerfile", "Python-3.15.3.tar.xz", "Python-3.15.4.tar.xz"),
        ("Dockerfile", 'test "$PYTHON_VERSION" = 3.15.3', "true"),
        ("Dockerfile", "_hashlib:_hashopenssl", "_hashlib:_ssl"),
        ("Dockerfile", "--extension-suffix", "--includes"),
        ("Dockerfile", "-I/build/include", "-I/usr/include"),
        ("Dockerfile", "/tmp/Python-$PYTHON_VERSION/Modules/", "/tmp/other/"),
        ("Dockerfile", "-L/build", "-L/usr/lib"),
        ("Dockerfile", "/extensions/ /usr/local", "/extensions/ /tmp"),
        ("Dockerfile", "/build/libssl.so.4", "/build/libssl.so.3"),
        ("Dockerfile", "USER 10001", "RUN ln -s libssl.so.4 libssl.so.3\nUSER 10001"),
        ("Dockerfile", "_ssl._OPENSSL_API_VERSION", "ssl.OPENSSL_VERSION_INFO"),
        ("Dockerfile", "/opt/openssl/lib/libcrypto.so.4", "/usr/lib/libcrypto.so.4"),
        ("Dockerfile", "USER 10001:10001", "USER root"),
        ("Dockerfile", "(3, 15)", "(3, 12)"),
        ("Dockerfile", "node -p", "node -v"),
        (".dockerignore", "!frontend/.node-version", ""),
        (
            ".dockerignore",
            "!backend/store.py",
            "!backend/store.py\n!backend/secrets.py",
        ),
        (
            ".dockerignore",
            "!backend/store.py",
            "!backend/store.py\n!backend/credentials.py",
        ),
        (".dockerignore", "!backend/store.py", "!backend/store.py\n!backend/config.py"),
        (
            ".dockerignore",
            "!frontend/.node-version",
            "!frontend/.node-version\n!frontend/.env",
        ),
        (
            ".dockerignore",
            "!frontend/.node-version",
            "!frontend/.node-version\n!frontend/**",
        ),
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
        (
            ".github/workflows/ci.yml",
            "      - name: Verify Python interpreter against the matrix",
            "      - if: false",
        ),
        (
            ".github/workflows/ci.yml",
            '        run: python scripts/check_versions.py --python "${{ matrix.python-version }}"\n',
            "",
        ),
        (
            ".github/workflows/ci.yml",
            '        run: python scripts/check_versions.py --python "${{ matrix.python-version }}" --node\n',
            "",
        ),
        (
            ".github/workflows/ci.yml",
            "      - name: Verify Python interpreter against the matrix\n",
            "      - name: Verify Python interpreter against the matrix\n        if: false\n",
        ),
        (
            ".github/workflows/ci.yml",
            "      - name: Verify monitor interpreters and pinned build inputs\n",
            "      - name: Verify monitor interpreters and pinned build inputs\n        continue-on-error: true\n",
        ),
        (
            ".github/workflows/ci.yml",
            "  monitor-tests:\n",
            "  monitor-tests:\n    if: false\n",
        ),
        (
            ".github/workflows/ci.yml",
            "        python-version: ['3.12', '3.15']\n",
            "        python-version: ['3.12', '3.15']\n        exclude: [{python-version: '3.15'}]\n",
        ),
        (
            ".github/workflows/ci.yml",
            "        python-version: ['3.12', '3.15']\n",
            "        python-version: ['3.12', '3.15']\n        include: []\n",
        ),
        (
            ".github/workflows/ci.yml",
            "python-version: '3.12'",
            "python-version: '3.13'",
        ),
        (
            ".github/workflows/ci.yml",
            "actions/checkout@",
            "actions/checkout@v7 # ",
        ),
        (
            ".github/workflows/ci.yml",
            "- uses: actions/checkout@",
            '- "uses": actions/checkout@v7 # ',
        ),
        (
            ".github/workflows/ci.yml",
            "      - name: Verify Python interpreter against the matrix",
            '      - "if": false',
        ),
        (
            ".github/workflows/ci.yml",
            "      - name: Verify Python interpreter against the matrix",
            "      - name: Verify Python interpreter against the matrix\n        if : false",
        ),
        ("Dockerfile", "COPY --from=ui", "COPY --from=busybox:latest"),
        ("Dockerfile", "COPY --from=ui", "COPY --chown=1 --from=busybox:latest"),
        (
            ".dockerignore",
            "!frontend/.node-version\n",
            "!frontend/.node-version\nfrontend/*\n",
        ),
        (
            ".dockerignore",
            "!frontend/.node-version\n",
            "!frontend/.node-version\nfrontend\n",
        ),
        (
            ".dockerignore",
            "!frontend/.node-version\n",
            "!frontend/.node-version\n**/frontend/*\n",
        ),
    ],
)
def test_uncoordinated_updates_fail(tmp_path, filename, before, after):
    copy_inputs(tmp_path)
    path = tmp_path / filename
    text = path.read_text()
    assert before in text
    path.write_text(text.replace(before, after, 1))
    with pytest.raises(ValueError):
        check(tmp_path)


def test_openssl_builder_must_use_same_python_digest(tmp_path):
    copy_inputs(tmp_path)
    docker = tmp_path / "Dockerfile"
    docker.write_text(re.sub(
        r"[a-f0-9]{64} AS openssl", "0" * 64 + " AS openssl", docker.read_text()
    ))
    with pytest.raises(ValueError, match="tag and digest"):
        check(tmp_path)


def test_locked_versions_follow_declared_range():
    from scripts.check_versions import satisfies_locked

    for spec, locked, valid in [
        ("^7.0.2", "7.0.0", False),
        ("^7.0.2", "7.0.2", True),
        ("^7.0.2", "8.0.0", False),
        ("7.0.2", "7.0.3", False),
        ("7.0.2", "7.0.2", True),
        ("^0.2.3", "0.3.0", False),
        ("^0.0.3", "0.0.4", False),
        ("^7.0.2", "7.0.2-beta", False),
    ]:
        assert satisfies_locked(spec, locked) is valid


def test_incompatible_locked_version_fails_check(tmp_path):
    import json

    copy_inputs(tmp_path)
    path = tmp_path / "frontend/package-lock.json"
    lock = json.loads(path.read_text())
    lock["packages"]["node_modules/typescript-compiler"]["version"] = "7.0.0"
    path.write_text(json.dumps(lock))
    with pytest.raises(ValueError):
        check(tmp_path)
