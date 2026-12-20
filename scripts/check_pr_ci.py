"""Read-only PR check for maintainers. Run from a trusted checkout with gh."""

import argparse
import json
import subprocess
import sys

# Never let a checkout's fork or GH_REPO select the evidence for upstream CI.
HOST = "github.com"
REPOSITORY = "samson1357924/eztravel_scraper"

REQUIRED = {
    "audit",
    "monitor",
    "monitor-tests (3.12)",
    "monitor-tests (3.15)",
    "docker-smoke",
    "image-check (amd64)",
    "image-check (arm64)",
} | {f"test (3.{minor})" for minor in range(10, 16)}


def run_url(run, attempt):
    return f"https://{HOST}/{REPOSITORY}/actions/runs/{run}/attempts/{attempt}"


def api(path):
    return json.loads(
        subprocess.check_output(
            ["gh", "api", "--hostname", HOST, f"repos/{REPOSITORY}/{path}"], timeout=30
        )
    )


def verify_jobs(fetch, head, run_id, attempt):
    data = fetch(f"actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")
    jobs = data["jobs"]
    if (
        len(jobs) != data["total_count"]
        or not REQUIRED.issubset({j["name"] for j in jobs})
        or any(
            j["status"] != "completed"
            or j["conclusion"] != "success"
            or j["head_sha"] != head
            or j["run_id"] != run_id
            or j["run_attempt"] != attempt
            for j in jobs
        )
    ):
        raise ValueError("missing, skipped or unsuccessful jobs")


def check(number, fetch=api):
    if number < 1:
        raise ValueError("invalid PR number")
    endpoint = f"pulls/{number}"
    pr = fetch(endpoint)
    head, base = pr["head"]["sha"], pr["base"]["sha"]
    if pr["state"] != "open":
        raise ValueError("PR is not open")
    runs = (
        f"actions/workflows/ci.yml/runs?event=pull_request&head_sha={head}&per_page=100"
    )

    def latest():
        data = fetch(runs)
        if data["total_count"] != len(data["workflow_runs"]):
            raise ValueError("incomplete workflow list")
        matches = [
            r
            for r in data["workflow_runs"]
            if r["event"] == "pull_request"
            and r["head_sha"] == head
            and r["path"] == ".github/workflows/ci.yml"
            # An unassociated or stale run must not expose an older success.
            and (
                not r["pull_requests"]
                or any(p["number"] == number for p in r["pull_requests"])
            )
        ]
        run = max(matches, key=lambda r: r["run_number"], default=None)
        if not run or run["status"] != "completed" or run["conclusion"] != "success":
            raise ValueError("missing or unsuccessful current pull_request run")
        if not any(
            p["number"] == number
            and p["head"]["sha"] == head
            and p["base"]["sha"] == base
            for p in run["pull_requests"]
        ):
            raise ValueError("unverified latest PR association")
        return run["id"], run["run_attempt"]

    run_id, attempt = latest()
    verify_jobs(fetch, head, run_id, attempt)
    current = fetch(endpoint)
    if (
        current["state"] != "open"
        or current["head"]["sha"] != head
        or current["base"]["sha"] != base
        or latest() != (run_id, attempt)
    ):
        raise ValueError("PR or workflow changed during check")
    return head, base, run_id, attempt


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number", type=int)
    try:
        sha, base, run, attempt = check(parser.parse_args().number)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        sys.exit("Unable to verify all required CI jobs for the current PR and base.")
    print(f"CI passed for {sha} against {base} ({run_url(run, attempt)})")
