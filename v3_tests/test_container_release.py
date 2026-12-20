"""Exercise the manual workflow's shell gates without Docker, GitHub or network."""

from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import subprocess
import tarfile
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
    eol = publish.index("python3 scripts/image_policy.py")
    advisories = publish.index("python3 scripts/scan_openssl.py --advisories")
    assert publish.index("docker load") < eol < advisories < publish.index("docker login")
    assert 'test -s "$RUNNER_TEMP/reports/openssl-scan.json"' in build
    assert build.index("bash scripts/scan_image.sh") < build.index("docker save")


@pytest.mark.parametrize("failure", ["image_policy.py", "scan_openssl.py", "none"])
def test_publish_rechecks_both_openssl_gates(tmp_path, failure):
    step = WORKFLOW.split("      - name: Recheck OpenSSL", 1)[1]
    script = dedent(step.split("run: |\n", 1)[1].split("\n      - ", 1)[0])
    stub = """
python3() {
    echo "$*"
    if [[ $1 == scripts/"$FAILURE" ]]; then return 1; fi
}
"""
    result = subprocess.run(
        ["bash", "-c", stub + script], cwd=tmp_path, env={"FAILURE": failure},
        capture_output=True, text=True,
    )
    assert (result.returncode == 0) == (failure == "none")
    calls = ["scripts/image_policy.py", "scripts/scan_openssl.py --advisories"]
    assert result.stdout.splitlines() == (calls[:1] if failure == "image_policy.py" else calls)


@pytest.mark.parametrize("filename,job", [("ci.yml", "image-check"), ("container.yml", "build")])
def test_native_build_gates(filename, job):
    workflow = (ROOT / ".github/workflows" / filename).read_text()
    build = workflow.split(f"\n  {job}:\n")[1].split("\n\n")[0]
    assert "runs-on: ${{ matrix.runner }}" in build
    assert "ARCH: ${{ matrix.arch }}" in build
    assert "arch: amd64\n            runner: ubuntu-24.04\n" in build
    assert "arch: arm64\n            runner: ubuntu-24.04-arm\n" in build
    if filename == "ci.yml":
        assert "fetch-depth: 2" in build
        assert "if: github.event_name == 'pull_request' && startsWith(github.head_ref, 'codex/openssl-')" in build
        assert "BASE_SHA: ${{ github.event.pull_request.base.sha }}" in build
        gate = 'python3 scripts/openssl_update.py check-base "$BASE_SHA"'
        assert build.index(gate) < build.index("docker build")
    commands = [
        "python3 scripts/check_versions.py",
        "python3 scripts/image_policy.py --indexes",
        "python3 scripts/openssl_update.py verify",
        'docker build --pull --platform "linux/$ARCH"',
        '-t "$MONITOR_IMAGE" .',
        'python3 scripts/image_policy.py --arch "$ARCH" --image "$MONITOR_IMAGE"',
        "python3 scripts/smoke_compose.py --no-build",
    ]
    positions = [build.index(command) for command in commands]
    assert positions == sorted(positions)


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


@pytest.mark.parametrize("failure", ["remote", "checksum", "openssl", "findings", "both", "none"])
def test_scan_gates(tmp_path, failure):
    # Stub external commands, but execute the actual scanner wrapper and traps.
    stubs = """
docker() {
    case "$1 $2" in
        "image inspect") echo frozen ;;
        "image save") [[ ${!#} == frozen ]] && touch "$4" ;;
        "run --pull") [[ $* == *"frozen -I"* ]] && echo test-version ;;
        *) return 2 ;;
    esac
}
python3() {
    [[ $1 == */scan_openssl.py && $2 == reports && $3 == test-version ]] || return 3
    echo '{}' > "$2/openssl-scan.json"
    if [[ $FAILURE == openssl || $FAILURE == both ]]; then return 4; fi
}
uname() { echo aarch64; }
curl() { touch "$tmp/trivy.tar.gz"; }
sha256sum() { cat >/dev/null; [[ $FAILURE != checksum ]]; }
tar() {
    cat > trivy <<'SH'
#!/bin/bash
set -eu
if [[ $1 == convert ]]; then exit 0; fi
[[ $1 == image && $2 == --input && -f $3 ]]
echo '{}' > "${!#}"
if [[ "$*" == *"--scanners vuln"* && ( $FAILURE == findings || $FAILURE == both ) ]]; then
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
        == {"remote": 2, "checksum": 1, "openssl": 4, "findings": 1, "both": 4, "none": 0}[failure]
    )
    assert not list(tmp_path.glob("tmp.*"))
    reports = tmp_path / "reports"
    for name in ("sbom.cdx.json", "scan.json", "openssl-scan.json"):
        assert (reports / name).is_file() == (failure not in ("remote", "checksum"))


def _image_fixture(tmp_path, arch, failure):
    # Docker's containerd store can report a manifest or index as the image
    # ID. The actual config is inside the archive produced by docker save.
    config = json.dumps({"architecture": arch, "os": "linux"}).encode()
    digest = sha256(config).hexdigest()
    path = f"blobs/sha256/{digest}" if arch == "amd64" else f"{digest}.json"
    contents = {"manifest.json": json.dumps([{"Config": path}]).encode(), path: config}
    with tarfile.open(tmp_path / "images" / f"{arch}.tar", "w") as archive:
        for name, data in contents.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, BytesIO(data))
    if failure == "config" and arch == "arm64":
        digest = "f" * 64
    manifest = json.dumps({"config": {"digest": f"sha256:{digest}"}}).encode()
    (tmp_path / arch).write_bytes(manifest)
    return "sha256:" + sha256(manifest).hexdigest()


@pytest.mark.parametrize(
    "scenario",
    [
        "success",
        "keep-alias",
        "push",
        "ambiguous",
        "manifest",
        "config",
        "sha-failure",
        "tag-failure",
        "exists",
        "index",
    ],
)
def test_publish_verified_digests_only(tmp_path, scenario):
    (tmp_path / "images").mkdir()
    digests = {a: _image_fixture(tmp_path, a, scenario) for a in ("amd64", "arm64")}
    index = {
        "manifests": [
            {"platform": {"architecture": arch, "os": "linux"}, "digest": digest}
            for arch, digest in digests.items()
        ]
    }
    if scenario == "index":
        index["manifests"].pop()
    (tmp_path / "registry-index").write_text(json.dumps(index))
    script = dedent(
        WORKFLOW.split("      - name: Recheck tag", 1)[1].split("run: |\n", 1)[1]
    )
    stubs = r"""
git() { echo "$GITHUB_SHA"; }
python3() { :; }
docker() {
    case "$1" in
        login) cat >/dev/null ;;
        tag|logout) return 0 ;;
        push)
            local arch=${4##*-}
            echo "${4##*:}: digest: ${!arch} size: 100"
            if [[ $scenario == push ]]; then return 1; fi
            if [[ $scenario == ambiguous ]]; then echo "${4##*:}: digest: $arm64 size: 100"; fi ;;
        buildx)
            case "$3 $4" in
                "inspect $IMAGE@$amd64") cat amd64 ;;
                "inspect $IMAGE@$arm64")
                    cat arm64
                    if [[ $scenario == manifest ]]; then echo; fi ;;  # Valid JSON, wrong digest.
                "inspect $IMAGE:run-"*) cat arm64 ;;  # Mutable tag was replaced.
                "inspect $IMAGE:$TAG") cat registry-index ;;
                "create "*) echo "$*" > created ;;
                *) return 2 ;;
            esac ;;
        *) return 2 ;;
    esac
}
curl() {
    case "${!#}" in
        */token\?*) echo '{"token":"test"}' ;;
        */sha-*)
            if [[ $scenario == keep-alias ]]; then echo 200; else echo 404; fi
            if [[ $scenario == sha-failure ]]; then return 56; fi ;;
        */"$TAG")
            if [[ $scenario == exists ]]; then echo 200; else echo 404; fi
            if [[ $scenario == tag-failure ]]; then return 56; fi ;;
        *) return 2 ;;
    esac
}
"""
    result = subprocess.run(
        ["bash", "-c", stubs + script],
        cwd=tmp_path,
        env={
            **digests,
            "scenario": scenario,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_SHA": "abc",
            "GITHUB_ACTOR": "actor",
            "GH_TOKEN": "test",
            "GITHUB_REPOSITORY": "repo",
            "GITHUB_RUN_ID": "12",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_STEP_SUMMARY": "summary",
            "IMAGE": "registry/repo",
            "TAG": "v1.2.0",
        },
        capture_output=True,
        text=True,
    )
    success = scenario in ("success", "keep-alias")
    assert (result.returncode == 0) == success, result.stderr
    created = tmp_path / "created"
    assert created.exists() == (success or scenario == "index")
    if created.exists():
        args = created.read_text().split()
        assert args[-2:] == [f"registry/repo@{d}" for d in digests.values()]
        assert ("registry/repo:sha-abc" in args) == (scenario != "keep-alias")
