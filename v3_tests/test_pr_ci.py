"""Offline checks for the read-only PR verifier."""

from copy import deepcopy

import pytest

from scripts.check_pr_ci import REQUIRED, check


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "missing",
        "image-check (amd64)",
        "image-check (arm64)",
        "skipped",
        "failed",
        "push",
        "stale",
        "base",
        "newer",
        "rerun",
        "moved",
        "incomplete",
        "unrelated",
        "older_base",
        "unassociated",
        "wrong_head",
        "different_pr",
    ],
)
def test_pr_verification(case):
    pr = dict(number=4, head=dict(sha="a"), base=dict(sha="b"), state="open")
    run = dict(
        id=9,
        run_attempt=1,
        run_number=10,
        event="pull_request",
        head_sha="a",
        path=".github/workflows/ci.yml",
        pull_requests=[deepcopy(pr)],
        conclusion="success",
        status="completed",
    )
    jobs = [
        dict(
            name=name,
            head_sha="a",
            conclusion="success",
            status="completed",
            run_id=9,
            run_attempt=1,
        )
        for name in sorted(REQUIRED)
    ]
    runs = [run]
    if case == "missing":
        jobs.pop()
    if case.startswith("image-check"):
        jobs = [job for job in jobs if job["name"] != case]
    if case in ("skipped", "failed"):
        jobs[0]["conclusion"] = case
    if case == "push":
        run["event"] = "push"
    if case == "stale":
        jobs[0]["head_sha"] = "old"
    if case == "base":
        pr["base"]["sha"] = "new"
    if case == "newer":
        runs.append(dict(run, run_number=11, conclusion=None))
    if case == "unrelated":
        run["pull_requests"][0]["number"] = 5

    if case in ("older_base", "unassociated", "wrong_head", "different_pr"):
        newer = deepcopy(run)
        newer.update(id=10, run_number=11)
        runs.append(newer)
        if case == "older_base":
            newer["pull_requests"][0]["base"]["sha"] = "old"
        elif case == "wrong_head":
            newer["pull_requests"][0]["head"]["sha"] = "old"
        elif case == "different_pr":
            newer["pull_requests"][0]["number"] = 5
        else:
            newer["pull_requests"] = []

    def fetch(path):
        if path == "pulls/4":
            return deepcopy(pr)
        if path.startswith("actions/workflows/ci.yml/runs?"):
            return dict(total_count=len(runs), workflow_runs=runs)
        assert path == "actions/runs/9/attempts/1/jobs?per_page=100"
        if case == "rerun":
            run["run_attempt"] += 1
        if case == "moved":
            pr["head"]["sha"] = "other"
        return dict(jobs=jobs, total_count=len(jobs) + (case == "incomplete"))

    if case in ("success", "different_pr"):
        assert check(4, fetch) == ("a", "b", 9, 1)
    else:
        with pytest.raises(ValueError):
            check(4, fetch)


def test_required_checks_match_workflow():
    """Keep gh's independent allowlist in sync with this workflow's job IDs."""
    from ast import literal_eval
    from pathlib import Path
    import re

    workflow = Path(__file__).resolve().parents[1] / ".github/workflows/ci.yml"
    jobs = workflow.read_text(encoding="utf-8").split("\njobs:\n", 1)[1]
    names = set(re.findall(r"^  ([a-z0-9-]+):$", jobs, re.M))
    for job in ("test", "monitor-tests"):
        names.remove(job)
        section = jobs.split(f"  {job}:\n", 1)[1]
        section = re.split(r"^  [a-z0-9-]+:$", section, maxsplit=1, flags=re.M)[0]
        matrix = re.search(r"^        python-version: (\[.*\])$", section, re.M)
        assert matrix
        names.update(f"{job} ({v})" for v in literal_eval(matrix[1]))
    names.remove("image-check")
    image, aggregate = jobs.split("  image-check:\n", 1)[1].split("  docker-smoke:\n")
    assert "name: image-check (${{ matrix.arch }})" in image
    assert "needs: image-check" in aggregate and "if: always()" in aggregate
    assert 'test "${{ needs.image-check.result }}" = success' in aggregate
    names.update(f"image-check ({arch})" for arch in re.findall(r"- arch: (\w+)", image))
    assert REQUIRED == names


def test_verifiers_use_upstream_even_from_fork(monkeypatch):
    from scripts import check_pr_ci

    monkeypatch.setenv("GH_REPO", "someone/fork")
    monkeypatch.setenv("GH_HOST", "example.invalid")

    def read(args, timeout):
        assert args == [
            "gh",
            "api",
            "--hostname",
            "github.com",
            "repos/samson1357924/eztravel_scraper/pulls/4",
        ]
        return b'{"number": 4}'

    monkeypatch.setattr(check_pr_ci.subprocess, "check_output", read)
    assert check_pr_ci.api("pulls/4") == {"number": 4}
    assert check_pr_ci.run_url(42, 2) == (
        "https://github.com/samson1357924/eztravel_scraper/actions/runs/42/attempts/2"
    )
