"""Verify full CI for a main push and optionally a local tag. Use a trusted checkout."""

import argparse
import re
import subprocess
import sys

from scripts.check_pr_ci import api, run_url, verify_jobs


def tag_commit(tag):
    ref = "refs/tags/" + tag
    subprocess.run(["git", "check-ref-format", ref], check=True, timeout=10)
    # Resolve an exact ref before peeling an annotated tag. A branch named
    # refs/tags/v1 must never substitute for a missing release tag.
    oid = subprocess.check_output(
        ["git", "show-ref", "--verify", "--hash", "--", ref],
        text=True,
        timeout=10,
    ).strip()
    return subprocess.check_output(
        ["git", "rev-parse", "--verify", "--end-of-options", oid + "^{commit}"],
        text=True,
        timeout=10,
    ).strip()


def check(sha, tag=None, fetch=api):
    if not re.fullmatch("[0-9a-fA-F]{40}", sha):
        raise ValueError("expected a full commit SHA")
    sha = sha.lower()
    endpoint = f"actions/workflows/ci.yml/runs?event=push&branch=main&head_sha={sha}&per_page=100"

    def latest():
        data = fetch(endpoint)
        runs = data["workflow_runs"]
        if data["total_count"] != len(runs):
            raise ValueError("incomplete workflow list")
        matching = (
            run
            for run in runs
            if run["head_sha"] == sha
            and run["event"] == "push"
            and run["head_branch"] == "main"
            and run["path"] == ".github/workflows/ci.yml"
        )
        run = max(matching, key=lambda row: row["run_number"], default=None)
        if not run or run["status"] != "completed" or run["conclusion"] != "success":
            raise ValueError("no successful current main run")
        return run["id"], run["run_attempt"]

    run_id, attempt = latest()
    verify_jobs(fetch, sha, run_id, attempt)
    if latest() != (run_id, attempt):
        raise ValueError("workflow changed during verification")
    if tag is not None and tag_commit(tag) != sha:
        raise ValueError("tag does not match verified SHA")
    return sha, run_id, attempt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sha", help="full commit SHA")
    parser.add_argument("--tag", help="local tag name, e.g. v1.0.0")
    args = parser.parse_args()
    try:
        sha, run, attempt = check(args.sha, args.tag)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        sys.exit("Unable to verify main CI or the supplied local tag for this commit.")
    print(f"Main CI passed for {sha} ({run_url(run, attempt)})")
