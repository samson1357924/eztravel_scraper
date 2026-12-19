"""Check repository build inputs offline, optionally verifying CI interpreters."""

import argparse
from ast import literal_eval
import json
from pathlib import Path
import re
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
CLI = [f"3.{minor}" for minor in range(10, 16)]
MONITOR = ["3.12", "3.15"]


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_workflow(workflow):
    # Only the inline matrix form in this repository is supported. Reject
    # changes to its layout until this guard and the PR check agree on it.
    for job, expected in (("test", CLI), ("monitor-tests", MONITOR)):
        block = workflow.split(f"\n  {job}:\n", 1)[-1]
        block = re.split(r"^  [a-z0-9-]+:$", block, maxsplit=1, flags=re.M)[0]
        matrix = re.findall(r"^        python-version: (\[.*\])$", block, re.M)
        require(
            len(matrix) == 1 and literal_eval(matrix[0]) == expected,
            f"{job} must test Python {expected}",
        )
        require(
            "          python-version: ${{ matrix.python-version }}"
            in block.splitlines(),
            f"{job} must use its Python matrix",
        )
    require(
        "          node-version-file: frontend/.node-version" in block.splitlines(),
        "monitor-tests must use frontend/.node-version",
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
            and entry["version"].startswith(f"{version}.")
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
        len(stages) == 2
        and re.fullmatch(
            re.escape(f"node:{node}-bookworm-slim") + digest + " AS ui", stages[0]
        )
        and re.fullmatch(
            re.escape(f"python:{python}-slim-bookworm") + digest, stages[1]
        ),
        "Dockerfile must pin the selected Node and Python images by tag and digest",
    )
    require(
        "!frontend/.node-version" in (root / ".dockerignore").read_text().splitlines()
        and 'RUN test "$(node -p process.versions.node)" = "$(cat .node-version)"'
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
