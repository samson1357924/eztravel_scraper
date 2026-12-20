"""Offline Git remotes and a fake gh CLI exercise scheduled patch proposals."""

import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def test_maintenance_guards():
    workflow = (ROOT / ".github/workflows/image-maintenance.yml").read_text()
    guard = "github.repository == 'samson1357924/eztravel_scraper' && github.ref == 'refs/heads/main'"
    assert workflow.count(guard) == 4
    assert "pull_request" not in workflow.split("permissions:", 1)[0]
    assert workflow.count("persist-credentials: false") == 3
    assert "image_policy.py --upstream" in workflow
    assert "scan_openssl.py --advisories" in workflow
    assert workflow.index("openssl_update.py apply") < workflow.index(
        "actions/upload-artifact@"
    ) < workflow.index("secrets.OPENSSL_UPDATE_TOKEN")
    assert "needs: [support, advisories, patch]" in workflow
    assert "if: failure()" in workflow
    assert '--assignee "$GITHUB_REPOSITORY_OWNER"' in workflow


@pytest.mark.parametrize("existing", ["absent", "identical", "diverged", "open", "error"])
def test_proposal(tmp_path, existing):
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
        "GITHUB_REPOSITORY_OWNER": "owner", "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_SERVER_URL": "https://example.invalid", "GITHUB_RUN_ID": "123",
        "VERSION": "4.1.2", "EXISTING": existing, "GIT_ALLOW_PROTOCOL": "file",
    }
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/bash
if [[ "$1" == api ]]; then
    case "$EXISTING" in
        open) echo https://example.invalid/pull/1 ;;
        error) exit 1 ;;
    esac
else
    echo "$@" >> proposals
fi
""")
    gh.chmod(0o755)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, env=env)

    git("init", "-b", "main")
    git("init", "--bare", "remote.git")
    git("remote", "add", "origin", str(tmp_path / "remote.git"))
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    for name in ("Dockerfile", "scripts/check_versions.py", "docs/deploy.md", "docs/release.md"):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text("base")
        git("add", name)
    git("commit", "-m", "base")
    ref = "refs/heads/codex/openssl-4.1.2"
    if existing in ("identical", "diverged"):
        (tmp_path / "Dockerfile").write_text("patch" if existing == "identical" else "unrelated")
        git("commit", "-am", "previous")
        git("push", "origin", "HEAD:" + ref)
        git("checkout", "-b", "test", "HEAD^")
    (tmp_path / "Dockerfile").write_text("patch")
    previous = git("ls-remote", "origin", ref)
    result = subprocess.run(["bash", ROOT / "scripts/propose_openssl.sh"], cwd=tmp_path, env=env)
    assert bool(result.returncode) == (existing in ("diverged", "error"))
    after = git("ls-remote", "origin", ref)
    assert (previous != after) == (existing == "absent")
    proposals = tmp_path / "proposals"
    if existing in ("absent", "identical"):
        assert "--draft --base main --head codex/openssl-4.1.2" in proposals.read_text()
    else:
        assert not proposals.exists()
