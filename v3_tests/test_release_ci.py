"""Release checks exercise GitHub responses offline and isolated local Git tags."""

import subprocess

import pytest

from scripts.check_pr_ci import REQUIRED
from scripts.check_release import check


SHA = "abc1" * 10


def responses(case, sha=SHA):
    run = dict(
        id=42,
        run_number=100,
        run_attempt=2,
        head_sha=sha,
        head_branch="main",
        event="push",
        path=".github/workflows/ci.yml",
        status="completed",
        conclusion="success",
    )
    jobs = [
        dict(
            name=name,
            head_sha=sha,
            run_id=42,
            run_attempt=2,
            status="completed",
            conclusion="success",
        )
        for name in sorted(REQUIRED)
    ]
    runs = [run]
    if case == "missing":
        jobs.pop()
    if case == "skipped":
        jobs[0]["conclusion"] = "skipped"
    if case == "old_attempt":
        jobs[0]["run_attempt"] = 1
    if case == "wrong_run":
        jobs[0]["run_id"] = 24
    if case == "wrong_commit":
        jobs[0]["head_sha"] = "b" * 40
    if case == "newer":
        runs.append(
            dict(run, id=43, run_number=101, status="in_progress", conclusion=None)
        )
    if case in ("event", "head_branch", "head_sha", "path"):
        run[case] = "other"

    def fetch(path):
        if (
            path
            == f"actions/workflows/ci.yml/runs?event=push&branch=main&head_sha={sha}&per_page=100"
        ):
            return dict(
                total_count=len(runs) + int(case == "truncated"), workflow_runs=runs
            )
        assert path == "actions/runs/42/attempts/2/jobs?per_page=100"
        if case == "rerun":
            run["run_attempt"] += 1
        return dict(total_count=len(jobs) + int(case == "truncated_jobs"), jobs=jobs)

    return fetch


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "skipped",
        "old_attempt",
        "wrong_run",
        "wrong_commit",
        "newer",
        "event",
        "head_branch",
        "head_sha",
        "path",
        "truncated",
        "rerun",
        "truncated_jobs",
    ],
)
def test_reject_unverified_main_push(case):
    with pytest.raises(ValueError):
        check(SHA, fetch=responses(case))


def test_accept_current_success_only_for_full_sha():
    assert check(SHA.upper(), fetch=responses("success")) == (SHA, 42, 2)
    for invalid in ("main", SHA[:7], SHA + "&branch=dev", "z" * 40):
        with pytest.raises(ValueError):
            check(invalid, fetch=lambda _: pytest.fail("unvalidated SHA used"))


def test_exact_local_tag(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Test",
                "-c",
                "user.email=offline@example.invalid",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "tag.gpgsign=false",
                *args,
            ],
            text=True,
        ).strip()

    git("init", "-q")
    git("commit", "--allow-empty", "-m", "candidate")
    sha = git("rev-parse", "HEAD")
    git("tag", "v1")
    git("tag", "-a", "v2", "-m", "release")
    git("branch", "refs/tags/v3")
    for tag in ("v1", "v2"):
        assert check(sha, tag, fetch=responses("success", sha)) == (sha, 42, 2)
    with pytest.raises(ValueError):
        check(SHA, "v1", fetch=responses("success"))
    for invalid in ("v3", "../heads/main", "v1^{commit}"):
        with pytest.raises(subprocess.CalledProcessError):
            check(sha, invalid, fetch=responses("success", sha))
