"""Offline release checks use only tracked project inputs."""

import re
from shutil import copyfile

import pytest

from scripts.check_versions import CPYTHON_SHA256, OPENSSL, OPENSSL_SHA256, ROOT, check

FILES = (
    ".dockerignore",
    "Dockerfile",
    "scripts/smoke_compose.py",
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
        ("Dockerfile", "gcc libc6-dev", "gcc curl libc6-dev"),
        ("Dockerfile", "libbluetooth-dev", "libbluetooth-dev git"),
        ("Dockerfile", "shared no-tests", "shared no-tests no-tls1_3"),
        ("Dockerfile", "--libdir=lib", "--libdir=lib enable-weak-ssl-ciphers"),
        ("Dockerfile", "--openssldir=/usr/lib/ssl", "--openssldir=/tmp"),
        ("Dockerfile", "WORKDIR /build", "ENV CFLAGS=-O0\nWORKDIR /build"),
        ("Dockerfile", "python3-config --cflags", "python3-config --includes"),
        ("Dockerfile", "-fPIC", "-fPIC -fno-stack-protector"),
        ("Dockerfile", "no-tests -fstack-protector-strong", "no-tests"),
        ("Dockerfile", "-Wl,-z,relro,-z,now", "-Wl,-z,relro"),
        ("Dockerfile", "--cflags) -fstack-protector-strong", "--cflags)"),
        ("Dockerfile", "PYTHONUNBUFFERED=1", "PYTHONUNBUFFERED=1 LD_LIBRARY_PATH=/opt"),
        ("Dockerfile", "USER 10001", "ENV PYTHONOPTIMIZE=1\nUSER 10001"),
        ("Dockerfile", "import _hashlib", "raise SystemExit(0)\nimport _hashlib"),
        ("Dockerfile", "ssl.CERT_REQUIRED", "ssl.CERT_NONE"),
        ("Dockerfile", "not context.get_ca_certs()", "False"),
        ("Dockerfile", 'raise SystemExit(f"Unexpected runtime:', 'print(f"Unexpected runtime:'),
        ("Dockerfile", "COPY --from=openssl", "COPY --from=ui"),
        ("Dockerfile", "WORKDIR /app", "WORKDIR /app\nADD extra /tmp/"),
        ("Dockerfile", "github.com/openssl", "example.org/openssl"),
        ("Dockerfile", OPENSSL_SHA256, "0" * 64),
        ("Dockerfile", CPYTHON_SHA256, "0" * 64),
        ("Dockerfile", f"openssl-{OPENSSL}.tar.gz", "openssl-0.0.0.tar.gz"),
        ("Dockerfile", f"!= '{OPENSSL}'", "!= '3.6.5'"),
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
        ("scripts/smoke_compose.py", "TLS_CHECK =", "REMOVED ="),
        ("scripts/smoke_compose.py", '("127.0.0.1", cert), ', ""),
        ("scripts/smoke_compose.py", '("localhost", True), ', ""),
        ("scripts/smoke_compose.py", ', ("localhost", cert)', ""),
        ("scripts/smoke_compose.py", "https://{host}", "https://localhost"),
        ("scripts/smoke_compose.py", "verify=trust", "verify=False"),
        ("scripts/smoke_compose.py", "assert valid and response", "assert response"),
        ("scripts/smoke_compose.py", "session.trust_env = False", "pass"),
        ("scripts/smoke_compose.py", "import _hashlib", "raise SystemExit(0)\nimport _hashlib"),
        ("scripts/smoke_compose.py", "{OPENSSL!r}", "'4.1.0'"),
        ("scripts/smoke_compose.py", 'run_probe(compose, service, RUNTIME_CHECK)', 'pass'),
        ("scripts/smoke_compose.py", 'run_probe(compose, "worker", TLS_CHECK)', 'pass'),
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


def test_smoke_probe_requires_completion_with_assertions():
    import subprocess
    import sys

    from scripts.smoke_compose import run_probe

    def compose(*args, **kwargs):
        assert args[:-1] == ("exec", "-T", "worker", "python", "-c")
        return subprocess.run([sys.executable, *flags, "-c", args[-1]], text=True, check=True, **kwargs)

    flags = []
    run_probe(compose, "worker", "assert True")
    with pytest.raises(RuntimeError, match="did not finish"):
        run_probe(compose, "worker", "raise SystemExit(0)")
    flags = ["-O"]
    with pytest.raises(RuntimeError, match="assertions enabled"):
        run_probe(compose, "worker", "assert False")
