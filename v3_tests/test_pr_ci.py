"""Offline checks for the read-only PR verifier."""

from copy import deepcopy

import pytest

from scripts.check_pr_ci import REQUIRED, check


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "missing",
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
        dict(name=name, head_sha="a", conclusion="success", status="completed")
        for name in sorted(REQUIRED)
    ]
    runs = [run]
    if case == "missing":
        jobs.pop()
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

    if case == "success":
        assert check(4, fetch) == ("a", "b", 9, 1)
    else:
        with pytest.raises(ValueError):
            check(4, fetch)
