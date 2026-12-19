"""Exercise the manual workflow's shell gates without Docker, GitHub or network."""

from pathlib import Path
import subprocess
from textwrap import dedent

import pytest


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/container.yml").read_text()


def test_publish_is_opt_in_and_requires_the_build_matrix():
    build, publish = WORKFLOW.split("\n  publish:\n")
    assert "workflow_dispatch:" in build and "default: false" in build
    assert "packages: write" not in build
    assert "if: inputs.publish &&" in publish and "needs: build" in publish
    for job in (build, publish):
        assert "github.ref == 'refs/heads/main'" in job
        assert 'python3 -m scripts.check_release "$GITHUB_SHA" --tag "$TAG"' in job
    assert "arch: arm64" in build and "arch: amd64" in build
    assert build.index("bash scripts/scan_image.sh") < build.index("docker save")


@pytest.mark.parametrize(
    "tag, accepted",
    [
        ("v1.2.0", True),
        ("v2.0.0-rc.1", True),
        ("latest", False),
        ("v1.02.3", False),
        ("v1.2.3-rc.", False),
        ("v1.2.3\nother", False),
        ("v1.2." + "3" * 124, False),
    ],
)
def test_tag_gate(tag, accepted, tmp_path):
    block = WORKFLOW.split("      - name: Verify selected tag,", 1)[1]
    script = dedent(block.split("run: |\n", 1)[1].split("\n      - ", 1)[0])
    stubs = 'git() { echo "$GITHUB_SHA"; }\npython3() { echo "$*"; }\n'
    result = subprocess.run(
        ["bash", "-c", stubs + script],
        cwd=tmp_path,
        env={"TAG": tag, "GITHUB_SHA": "abc"},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) == accepted
    expected = f"-m scripts.check_release abc --tag {tag}\n" if accepted else ""
    assert result.stdout == expected


@pytest.mark.parametrize("failure", ["remote", "checksum", "findings", "none"])
def test_scan_gates(tmp_path, failure):
    # Stub external commands, but execute the actual scanner wrapper and traps.
    stubs = """
docker() { [[ "$1 $2" == "image save" ]] && touch "$4"; }
uname() { echo aarch64; }
curl() { touch "$tmp/trivy.tar.gz"; }
sha256sum() { [[ $FAILURE != checksum ]]; }
tar() {
    cat > trivy <<'SH'
#!/bin/bash
set -eu
if [[ $1 == convert ]]; then exit 0; fi
[[ $1 == image && $2 == --input && -f $3 ]]
echo '{}' > "${!#}"
if [[ "$*" == *"--scanners vuln"* && $FAILURE == findings ]]; then
    [[ "$*" == *"--severity HIGH,CRITICAL --ignore-unfixed --exit-code 1"* ]] || exit 3
    exit 1
fi
SH
    chmod +x trivy
}
source "$1" local:test reports
"""
    endpoint = "tcp://remote" if failure == "remote" else "unix:///var/run/docker.sock"
    result = subprocess.run(
        ["bash", "-c", stubs, "scan", ROOT / "scripts/scan_image.sh"],
        cwd=tmp_path,
        env={"DOCKER_HOST": endpoint, "FAILURE": failure, "TMPDIR": str(tmp_path)},
    )
    assert (
        result.returncode
        == {"remote": 2, "checksum": 1, "findings": 1, "none": 0}[failure]
    )
    assert not list(tmp_path.glob("tmp.*"))
    reports = tmp_path / "reports"
    for name in ("sbom.cdx.json", "scan.json"):
        assert (reports / name).is_file() == (failure in ("findings", "none"))
