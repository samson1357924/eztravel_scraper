"""Offline Git remotes and a fake gh CLI exercise scheduled maintenance."""

import json
import os
from pathlib import Path
from shutil import copyfile, which
import subprocess
import sys
import textwrap

import pytest

from scripts import openssl_update as update


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/image-maintenance.yml").read_text()
NEW = f"4.1.{update.patch(update.OPENSSL) + 1}"
BRANCH = f"codex/openssl-{NEW}"
REF = f"refs/heads/{BRANCH}"


def test_maintenance_guards():
    guard = "github.repository == 'samson1357924/eztravel_scraper' && github.ref == 'refs/heads/main'"
    assert WORKFLOW.count(guard) == 4
    assert "pull_request" not in WORKFLOW.split("permissions:", 1)[0]
    assert "invalid-dispatch:" in WORKFLOW and "github.ref != 'refs/heads/main'" in WORKFLOW
    assert "cancel-in-progress: false" in WORKFLOW
    assert WORKFLOW.count("persist-credentials: false") == 3
    assert "image_policy.py --upstream" in WORKFLOW
    assert "scan_openssl.py --advisories" in WORKFLOW
    assert "OPENSSL_RELEASES_TOKEN: ${{ github.token }}" in WORKFLOW
    assert WORKFLOW.index("openssl_update.py apply") < WORKFLOW.index(
        "actions/upload-artifact@"
    ) < WORKFLOW.index("secrets.OPENSSL_UPDATE_TOKEN")
    assert "needs: [support, advisories, patch]" in WORKFLOW
    assert "if: always() && " + guard in WORKFLOW
    assert "affected: ${{ steps.scan.outputs.affected }}" in WORKFLOW
    assert "AFFECTED: ${{ needs.advisories.outputs.affected }}" in WORKFLOW


@pytest.fixture
def env(tmp_path):
    return {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1",
        "GITHUB_REPOSITORY_OWNER": "owner", "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_SERVER_URL": "https://example.invalid", "GITHUB_RUN_ID": "123",
        "VERSION": NEW, "GIT_ALLOW_PROTOCOL": "file",
    }


def test_alert_reuses_bot_issue_and_reports_new_failures(tmp_path, env):
    script = textwrap.dedent(WORKFLOW.split("        run: |\n")[-1])
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/bash
set -eu
if [[ "$2" == *'?'* ]]; then
    [[ "$*" == *'--paginate --jq .[] | @json'* ]]
    cat issues.json
else
    printf '%s\\0' "$@" >> writes
fi
""")
    gh.chmod(0o755)
    title = "[maintenance] OpenSSL security and support"
    bot = {"title": title, "user": {"login": "github-actions[bot]"}, "number": 7}
    unrelated = [dict(bot, pull_request={}), dict(bot, user={"login": "owner"})]
    issues = []
    writes = tmp_path / "writes"

    def run(attempt, support="failure", advisories="success", patch="success", affected=""):
        (tmp_path / "issues.json").write_text("\n".join(map(json.dumps, unrelated + issues)))
        writes.write_bytes(b"")
        subprocess.run(
            [sys.executable, "-c", script], cwd=tmp_path, check=True,
            env=dict(env, GITHUB_RUN_ATTEMPT=str(attempt), SUPPORT=support,
                     ADVISORIES=advisories, PATCH=patch, AFFECTED=affected),
        )
        args = writes.read_text().split("\0")
        if "api" in args:
            assert f"/runs/123/attempts/{attempt}" in args[-2] or "assignees[]=owner" in args
            body = [arg[5:] for arg in args if arg.startswith("body=")][-1]
            issues[:] = [dict(bot, body=body)]
        return args

    assert "api" not in run(1, support="success")
    assert "assignees[]=owner" in run(2)
    issues[0]["body"] += "\nOperator notes"
    cve = "CVE-2026-12345"
    comment = "repos/owner/repo/issues/7/comments"
    assert run(3, advisories="failure", affected=cve).count(comment) == 1
    assert cve in issues[0]["body"] and "Operator notes" in issues[0]["body"]
    assert comment not in run(4, advisories="failure", affected=cve)
    assert comment in run(5, advisories="failure", affected=cve + ",CVE-2026-1234")
    assert comment in run(6, patch="cancelled")
    assert comment not in run(7, support="success")
    assert comment in run(8)
    issues[0]["body"] = "Legacy issue"
    assert comment in run(9, patch="failure")
    assert "Legacy issue" in issues[0]["body"]
    for state in ("123", "[{}]", "not JSON"):
        issues[0]["body"] = f"<!-- image-maintenance {state} -->\nOperator notes"
        assert comment in run(10, patch="failure")
        assert "Operator notes" in issues[0]["body"]
        assert comment not in run(11, patch="failure")


@pytest.mark.parametrize("existing", [
    "absent", "identical", "main-advanced", "diverged", "open", "withdrawn", "wrong-digest",
    "missing-doc", "foreign", "stale-head", "stale-main", "race", "moved-draft", "error",
])
def test_proposal(tmp_path, env, existing):
    gh = tmp_path / "gh"
    gh.write_text("""#!/bin/bash
if [[ "$1" == api ]]; then
    cat pulls.json
elif [[ "$2" == view ]]; then
    [[ "$3" == https://example.invalid/pull/1 ]] || exit 2
    if [[ "$SCENARIO" == moved-draft ]]; then
        echo "$BASE"
    else
        git ls-remote origin "refs/heads/codex/openssl-$VERSION" | cut -f1
    fi
else
    echo "$@" >> proposals
    echo https://example.invalid/pull/1
fi
""")
    gh.chmod(0o755)

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, env=env, text=True).strip()

    git("init", "-b", "main")
    git("init", "--bare", "remote.git")
    git("remote", "add", "origin", str(tmp_path / "remote.git"))
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    patch = update.prepare(ROOT, NEW, "a" * 64)
    for path in patch:
        target = tmp_path / path.relative_to(ROOT)
        target.parent.mkdir(exist_ok=True)
        copyfile(path, target)
        git("add", str(target))
    git("commit", "-m", "base")
    git("push", "origin", "main")
    base = git("rev-parse", "HEAD")

    def prepare():
        for path, text in update.prepare(tmp_path, NEW, "a" * 64).items():
            path.write_text(text)

    env.update(SCENARIO=existing, BASE=base)
    pulls = []
    if existing not in ("absent", "race", "error"):
        git("checkout", "-b", "candidate")
        if existing != "withdrawn":
            prepare()
        if existing == "wrong-digest":
            path = tmp_path / "Dockerfile"
            path.write_text(path.read_text().replace("a" * 64, "b" * 64))
        if existing == "missing-doc":
            git("restore", "docs/deploy.md")
        if existing in ("diverged", "open", "withdrawn", "stale-main"):
            with (tmp_path / "Dockerfile").open("a") as f:
                f.write("\n# unrelated edit\n")
        git("commit", "-am", "previous")
        git("push", "origin", "HEAD:" + ("main" if existing == "stale-main" else REF))
        if existing in ("open", "withdrawn", "wrong-digest", "missing-doc", "foreign", "stale-head"):
            pulls.append({
                "base": {"ref": "main"},
                "head": {
                    "ref": BRANCH, "sha": base if existing == "stale-head" else git("rev-parse", "HEAD"),
                    "repo": {"full_name": "fork/repo" if existing == "foreign" else "owner/repo"},
                },
            })
        git("checkout", "main")
    if existing == "main-advanced":
        with (tmp_path / "Dockerfile").open("a") as f:
            f.write("\n# unrelated edit on main\n")
        git("commit", "-am", "advance main")
        git("push", "origin", "main")
    if existing != "error":
        (tmp_path / "pulls.json").write_text(json.dumps(pulls))
    if existing == "race":
        # A branch created at the base would accept a normal fast-forward push.
        wrapper = tmp_path / "git"
        real_git = which("git")
        wrapper.write_text(f"""#!/bin/bash
if [[ "$*" == *" push "* ]]; then
    "{real_git}" push origin "{base}:{REF}"
fi
exec "{real_git}" "$@"
""")
        wrapper.chmod(0o755)
    prepare()
    previous = git("ls-remote", "origin", REF)
    result = subprocess.run(["bash", ROOT / "scripts/propose_openssl.sh"], cwd=tmp_path, env=env)
    create = existing in ("absent", "identical", "main-advanced", "foreign")
    assert (result.returncode == 0) == (create or existing == "open")
    after = git("ls-remote", "origin", REF)
    if existing == "race":
        assert after.split()[0] == base
    else:
        assert (previous != after) == (existing == "absent")
    proposals = tmp_path / "proposals"
    if create or existing == "moved-draft":
        assert after.split()[0] in proposals.read_text()
        assert f"--draft --base main --head {BRANCH}" in proposals.read_text()
    else:
        assert not proposals.exists()
