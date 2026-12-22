"""Check repository build inputs offline, optionally verifying CI interpreters."""

import argparse
from ast import literal_eval
import json
from pathlib import Path
import re
import subprocess
import sys

if __package__:
    from .check_tracked_files import private_path
else:  # CI runs python scripts/check_versions.py before installing dependencies.
    from check_tracked_files import private_path


ROOT = Path(__file__).resolve().parents[1]
CLI = [f"3.{minor}" for minor in range(10, 16)]
MONITOR = ["3.12", "3.15"]
CPYTHON = "3.15.3"
CPYTHON_SHA256 = "56662f9aa410e0477977b21dcda5f81884e5e0083c915e7259d2f4ccde4fb1a8"
OPENSSL = "4.1.1"
OPENSSL_SHA256 = "cb6a1080edd2f71fd0cf785d57df479fe67998aa166151f407cb50e50db8fc62"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_workflow(workflow):
    # Only the current inline, one-axis matrix and simple run steps are supported.
    # Normalize quoted YAML keys and spaces before the colon so a conditional
    # or an unpinned action cannot evade the checks below by changing spelling.
    workflow = re.sub(
        r"""^([ ]*(?:-[ ]+)?)["']?(if|continue-on-error|uses|shell|working-directory)["']?[ \t]*:""",
        r"\1\2:",
        workflow,
        flags=re.M,
    )

    def job_block(job):
        match = re.search(
            rf"^  {re.escape(job)}:\n(.*?)(?=^  [a-z0-9-]+:|\Z)", workflow, re.M | re.S
        )
        require(match is not None, f"missing {job} job")
        return match.group(1)

    for job, expected in (("test", CLI), ("monitor-tests", MONITOR)):
        block = job_block(job)
        matrix_block = re.search(
            r"^      matrix:\n(.*?)(?=^    \S|\Z)", block, re.M | re.S
        )
        require(matrix_block is not None, f"{job} missing matrix")
        matrix = [
            line.strip()
            for line in matrix_block.group(1).splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        ]
        require(
            len(matrix) == 1
            and matrix[0].startswith("python-version: [")
            and literal_eval(matrix[0].removeprefix("python-version: ")) == expected,
            f"{job} must test Python {expected} without matrix modifiers",
        )
        require(
            "          python-version: ${{ matrix.python-version }}"
            in block.splitlines(),
            f"{job} must use its Python matrix",
        )
        require(
            not re.search(r"^    (?:if|continue-on-error):", block, re.M),
            f"{job} must always run and fail on errors",
        )
        steps = re.split(r"^      - ", block, flags=re.M)[1:]
        command = (
            'python scripts/check_versions.py --python "${{ matrix.python-version }}"'
        )
        if job == "monitor-tests":
            command += " --node"
        checks = [
            step for step in steps if f"        run: {command}" in step.splitlines()
        ]
        require(
            len(checks) == 1
            and not re.search(
                r"^ *(?:if|continue-on-error|shell|working-directory):",
                checks[0],
                re.M,
            ),
            f"{job} must run its interpreter verification unconditionally",
        )
    require(
        "          node-version-file: frontend/.node-version"
        in job_block("monitor-tests").splitlines(),
        "monitor-tests must use frontend/.node-version",
    )
    require(
        "          python-version: '3.12'" in job_block("audit").splitlines(),
        "audit must use Python 3.12",
    )
    uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)", workflow, re.M)
    require(
        uses and all(re.fullmatch(r"[^@\s]+@[0-9a-fA-F]{40}", use) for use in uses),
        "workflow actions must use full commit pins",
    )


def satisfies_locked(spec, locked):
    """Support the exact and caret numeric versions used by this repository."""
    match = re.fullmatch(r"(\^?)(\d+)\.(\d+)\.(\d+)", spec)
    actual = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", locked)
    if not match or not actual:
        return False
    minimum = tuple(map(int, match.groups()[1:]))
    value = tuple(map(int, actual.groups()))
    if not match.group(1):
        return value == minimum
    major, minor, patch = minimum
    upper = (
        (major + 1, 0, 0)
        if major
        else (0, minor + 1, 0)
        if minor
        else (0, 0, patch + 1)
    )
    return minimum <= value < upper


def check_context(ignore):
    # This repository denies everything then lists individual build inputs.
    # Reject exceptions to this format rather than approximating Docker globs.
    rules = [
        line.strip()
        for line in ignore.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    allowed = (
        r"requirements(?:-v3|-browser)?\.lock\.txt"
        r"|(?:cli_policy|domain_models|notification_util|price_rules|request_ledger|"
        r"sanitize_util|scraper|settings_loader|state_util|deploy/worker_health)\.py"
        r"|scripts/(?:calendar_picker|live_calendar)\.py"
        r"|(?:backend/\w+|migrations/env|migrations/versions/\d{4}_\w+)\.py"
        r"|frontend/(?:\.node-version|package(?:-lock)?\.json|tsconfig\.json|"
        r"vite\.config\.ts|index\.html|public/mark\.svg|src/(?:styles\.css|schema\.d\.ts|[\w-]+\.tsx?))"
    )
    require(
        rules[:1] == ["**"]
        and "!frontend/.node-version" in rules
        and all(
            rule.startswith("!")
            and re.fullmatch(allowed, rule[1:])
            and not private_path(rule[1:])
            for rule in rules[1:]
        ),
        "Docker context must only include explicit build inputs",
    )


def check(root=ROOT):
    ui = root / "frontend"
    node = (ui / ".node-version").read_text().strip()
    require(re.fullmatch(r"26\.\d+\.\d+", node), "expected a pinned Node 26 patch")
    major = int(node.split(".")[0])
    manifest = json.loads((ui / "package.json").read_text())
    packages = json.loads((ui / "package-lock.json").read_text())["packages"]
    for package in (manifest, packages[""]):
        require(
            package["engines"]["node"] == f">={major} <{major + 1}",
            "package engines must match the Node major",
        )
    for name, version, prefix in (
        ("@types/node", major, ""),
        ("typescript", 5, ""),
        ("typescript-compiler", 7, "npm:typescript@"),
    ):
        spec = manifest["devDependencies"][name]
        entry = packages["node_modules/" + name]
        require(
            spec == packages[""]["devDependencies"][name]
            and re.fullmatch(re.escape(prefix) + rf"\^?{version}\.\d+\.\d+", spec)
            and satisfies_locked(spec.removeprefix(prefix), entry["version"])
            and (not prefix or entry.get("name") == "typescript"),
            f"check {name} declaration and lock, expected major {version}",
        )
    require(
        manifest["scripts"]["typecheck"]
        == "node node_modules/typescript-compiler/bin/tsc --noEmit"
        and manifest["scripts"]["build"].startswith("npm run typecheck && "),
        "use TypeScript 7 to check the build and keep TypeScript 5 for tooling",
    )

    check_docker((root / "Dockerfile").read_text(), node)
    check_smoke((root / "scripts/smoke_compose.py").read_text())
    check_context((root / ".dockerignore").read_text())
    check_workflow((root / ".github/workflows/ci.yml").read_text())
    return node


def check_docker(docker, node):
    instructions = re.sub(r"[ \t]*\\\n\s*", " ", docker)
    parts = re.split(r"^\s*from\s+(.+)$", instructions, flags=re.I | re.M)
    stages = parts[1::2]
    digest = r"@sha256:[0-9a-f]{64}"
    python = MONITOR[-1]
    require(
        len(stages) == 3
        and re.fullmatch(
            re.escape(f"node:{node}-bookworm-slim") + digest + " AS ui", stages[0]
        )
        and re.fullmatch(
            re.escape(f"python:{python}-slim-trixie") + digest, stages[2]
        )
        and stages[1] == stages[2] + " AS openssl",
        "Dockerfile must pin the selected Node and Python images by tag and digest",
    )
    ui, builder, runtime = parts[2::2]
    check_openssl_builder(builder, python)
    # The builder accounts for both allowed ADDs. Reject extra ADDs in other stages.
    require(
        len(re.findall(r"^\s*ADD\b", instructions, re.I | re.M)) == 2,
        "Only the pinned OpenSSL and CPython sources may use ADD",
    )
    copies = re.findall(r"^\s*COPY\b([^\n]*)", instructions, re.I | re.M)
    require(
        [copy.strip() for copy in copies if re.search(r"--from\b", copy, re.I)] == [
            "--from=openssl /build/libssl.so.4 /build/libcrypto.so.4 /opt/openssl/lib/",
            "--from=openssl /build/LICENSE.txt /opt/openssl/",
            f"--from=openssl /extensions/ /usr/local/lib/python{python}/lib-dynload/",
            "--from=ui /frontend/dist/ frontend/dist/",
        ],
        "COPY --from must use the declared OpenSSL and UI artifacts",
    )
    require(
        re.findall(r"^\s*((?:ENV|USER)\s+.+)$", runtime, re.I | re.M)
        == ["ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1", "USER 10001:10001"]
        and not re.search(r"^\s*RUN\s+.*lib(?:ssl|crypto)\.so\.3\b", instructions, re.I | re.M),
        "Keep the non-root runtime environment and OpenSSL 4 ABI",
    )
    check_openssl_probe(runtime)
    require(
        'RUN test "$(node -p process.versions.node)" = "$(cat .node-version)"'
        in ui.splitlines()
        and f'RUN python -c "import sys; sys.exit(sys.version_info[:2] != ({python.replace(".", ", ")}))"'
        in runtime.splitlines(),
        "Docker build must verify both actual interpreters",
    )


def check_openssl_builder(builder, python):
    # Pin complete shell commands so added flags, overrides and skipped steps fail.
    commands = [
        line.strip()
        for line in builder.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    openssl = f"https://github.com/openssl/openssl/releases/download/openssl-{OPENSSL}/openssl-{OPENSSL}.tar.gz"
    cpython = f"https://www.python.org/ftp/python/{CPYTHON}/Python-{CPYTHON}.tar.xz"
    install = "RUN apt-get update && apt-get install -y --no-install-recommends"
    cleanup = "&& rm -rf /var/lib/apt/lists/*"
    hardening = "-fstack-protector-strong -Wl,-z,relro,-z,now"
    require(
        CPYTHON.startswith(python + ".")
        and commands == [
            f"{install} gcc libc6-dev make perl {cleanup}",
            "WORKDIR /build",
            f"ADD --checksum=sha256:{OPENSSL_SHA256} {openssl} openssl.tar.gz",
            "RUN tar -xzf openssl.tar.gz --strip-components=1 "
            f"&& ./Configure shared no-tests {hardening} "
            "--prefix=/opt/openssl --openssldir=/usr/lib/ssl "
            "--libdir=lib && make -j2 build_libs",
            f"{install} libbluetooth-dev {cleanup}",
            f"ADD --checksum=sha256:{CPYTHON_SHA256} {cpython} /tmp/python.tar.xz",
            f'RUN set -eu; test "$PYTHON_VERSION" = {CPYTHON}; '
            "python -m tarfile -e /tmp/python.tar.xz /tmp; mkdir /extensions; "
            'suffix="$(python3-config --extension-suffix)"; '
            "for pair in _ssl:_ssl _hashlib:_hashopenssl; do "
            "gcc -shared -fPIC -DPy_BUILD_CORE_MODULE $(python3-config --cflags) "
            f"{hardening} -I/usr/local/include/python{python}/internal -I/build/include "
            '"/tmp/Python-$PYTHON_VERSION/Modules/${pair#*:}.c" '
            "-L/build -Wl,-rpath,/opt/openssl/lib -lssl -lcrypto "
            '-o "/extensions/${pair%:*}$suffix"; done',
        ],
        "Check OpenSSL builder packages, source pins, Configure and CPython extension build",
    )


def check_openssl_probe(runtime):
    # Check the complete heredoc, including control flow and failures.
    expected = """
USER 10001:10001
RUN python - <<'PY'
import _hashlib
import _ssl
import ctypes.util
import os
import ssl

if ssl.OPENSSL_VERSION.split()[1] != '@OPENSSL@':
    raise SystemExit(f"Unexpected runtime: {ssl.OPENSSL_VERSION}")
if _ssl._OPENSSL_API_VERSION != ssl.OPENSSL_VERSION_INFO:
    raise SystemExit("OpenSSL headers and runtime differ")
if _hashlib.openssl_sha256(b"abc").hexdigest() != "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad":
    raise SystemExit("Unexpected _hashlib SHA-256 result")
loaded = {
    path for path in ctypes.util.dllist()
    if os.path.basename(path).startswith(("libssl.so", "libcrypto.so"))
}
if loaded != {"/opt/openssl/lib/libssl.so.4", "/opt/openssl/lib/libcrypto.so.4"}:
    raise SystemExit(f"Unexpected OpenSSL libraries: {loaded}")
context = ssl.create_default_context()
if context.verify_mode != ssl.CERT_REQUIRED or not context.check_hostname or not context.get_ca_certs():
    raise SystemExit("TLS verification or trusted roots unavailable")
PY
""".replace("@OPENSSL@", OPENSSL)
    require(
        expected in runtime,
        "Docker build must verify the pinned OpenSSL ABI and paths as the runtime user",
    )


def check_smoke(smoke):
    # Inspect the source without importing or executing repository probes in CI.
    # Pin the TLS outcomes, load order and calls in start().
    required = (
        'RUNTIME_CHECK = f"""\nimport _hashlib',
        'assert loaded_tls() == ["/opt/openssl/lib/libcrypto.so.4"], loaded_tls()\n'
        'import _ssl\nimport ssl',
        "assert ssl.OPENSSL_VERSION.split()[1] == {OPENSSL!r}, ssl.OPENSSL_VERSION",
        "assert _ssl._OPENSSL_API_VERSION == ssl.OPENSSL_VERSION_INFO",
        'assert loaded_tls() == ["/opt/openssl/lib/libcrypto.so.4", "/opt/openssl/lib/libssl.so.4"], loaded_tls()',
        'TLS_CHECK = """\nfrom http.server import BaseHTTPRequestHandler, HTTPServer',
        "            session.trust_env = False\n"
        "            assert session.verify is True\n"
        '            for host, trust in (("localhost", True), ("127.0.0.1", cert), ("localhost", cert)):\n'
        '                valid = host == "localhost" and trust == cert\n'
        '                url = f"https://{host}:{server.server_port}/"\n'
        "                try:\n"
        "                    response = session.get(url, verify=trust, timeout=5, allow_redirects=False)\n"
        "                except requests.exceptions.SSLError as exc:\n"
        '                    if valid or "CERTIFICATE_VERIFY_FAILED" not in str(exc):\n'
        "                        raise\n"
        "                else:\n"
        "                    assert valid and response.status_code == 204, host",
        '    for service in ("web", "worker"):\n'
        '        run_probe(compose, service, RUNTIME_CHECK)\n'
        '    run_probe(compose, "worker", TLS_CHECK)',
    )
    require(
        all(f"\n{block}\n" in smoke for block in required),
        "Compose smoke must check the runtime and all three offline TLS cases",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", choices=CLI)
    parser.add_argument("--node", action="store_true")
    args = parser.parse_args()
    try:
        pinned = check()
        if args.python:
            require(
                args.python == f"{sys.version_info.major}.{sys.version_info.minor}",
                "running Python differs from CI matrix",
            )
        if args.node:
            installed = subprocess.check_output(
                ["node", "-p", "process.versions.node"], text=True
            )
            require(
                installed.strip() == pinned, "running Node differs from pinned patch"
            )
    except (
        KeyError,
        ValueError,
        SyntaxError,
        OSError,
        subprocess.CalledProcessError,
    ) as exc:
        sys.exit(f"Version check failed: {exc}")
