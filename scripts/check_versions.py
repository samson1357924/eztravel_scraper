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
        r"requirements(?:-v3)?\.lock\.txt"
        r"|(?:cli_policy|domain_models|notification_util|price_rules|request_ledger|"
        r"sanitize_util|scraper|settings_loader|state_util|deploy/worker_health)\.py"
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

    docker = (root / "Dockerfile").read_text()
    stages = re.findall(r"^\s*from\s+(.+)$", docker, re.I | re.M)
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
    instructions = re.sub(r"[ \t]*\\\n\s*", " ", docker)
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
    openssl = f"https://github.com/openssl/openssl/releases/download/openssl-{OPENSSL}/openssl-{OPENSSL}.tar.gz"
    cpython = f"https://www.python.org/ftp/python/{CPYTHON}/Python-{CPYTHON}.tar.xz"
    require(
        re.findall(r"^\s*ADD\s+(.+)$", instructions, re.I | re.M)
        == [
            f"--checksum=sha256:{OPENSSL_SHA256} {openssl} openssl.tar.gz",
            f"--checksum=sha256:{CPYTHON_SHA256} {cpython} /tmp/python.tar.xz",
        ],
        "OpenSSL and CPython sources must match pinned upstream releases and checksums",
    )
    # A major ABI change requires rebuilding both extensions against the new libraries.
    runs = re.findall(r"^\s*RUN\s+(.+)$", instructions, re.I | re.M)
    require(
        CPYTHON.startswith(python + ".")
        and any(
            run.startswith(f'set -eu; test "$PYTHON_VERSION" = {CPYTHON}; ')
            and 'suffix="$(python3-config --extension-suffix)";' in run
            and "for pair in _ssl:_ssl _hashlib:_hashopenssl; do gcc -shared" in run
            and "-I/build/include" in run
            and '"/tmp/Python-$PYTHON_VERSION/Modules/${pair#*:}.c"' in run
            and "-L/build -Wl,-rpath,/opt/openssl/lib -lssl -lcrypto" in run
            for run in runs
        )
        and not any(re.search(r"lib(?:ssl|crypto)\.so\.3\b", run) for run in runs),
        "Rebuild _ssl and _hashlib for the pinned CPython and OpenSSL ABI",
    )
    runtime = docker.partition("USER 10001:10001\nRUN python - <<'PY'\n")[2].partition("\nPY\n")[0]
    require(
        f"if ssl.OPENSSL_VERSION.split()[1] != '{OPENSSL}':" in runtime.splitlines()
        and "if _ssl._OPENSSL_API_VERSION != ssl.OPENSSL_VERSION_INFO:" in runtime.splitlines()
        and 'if loaded != {"/opt/openssl/lib/libssl.so.4", "/opt/openssl/lib/libcrypto.so.4"}:'
        in runtime.splitlines(),
        "Docker build must verify the pinned OpenSSL ABI and paths as the runtime user",
    )
    check_context((root / ".dockerignore").read_text())
    require(
        'RUN test "$(node -p process.versions.node)" = "$(cat .node-version)"'
        in docker.splitlines()
        and f'RUN python -c "import sys; sys.exit(sys.version_info[:2] != ({python.replace(".", ", ")}))"'
        in docker.splitlines(),
        "Docker build must verify both actual interpreters",
    )
    check_workflow((root / ".github/workflows/ci.yml").read_text())
    return node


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
