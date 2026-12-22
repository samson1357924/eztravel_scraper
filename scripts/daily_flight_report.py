"""Aggregate daily probe failures under the workflow's concurrency lock."""
import json
import os
import re
import subprocess

BOT = "github-actions[bot]"
ROUTE = r"TPE-[A-Z]{3} (?:Ct|EzTravel) "
CAUSE = r"(?:currency_excluded|price_parse_failed|routing_structure|other_query_failure)"
OUTCOME = (
    rf"(?:{CAUSE}(?:\+{CAUSE})*|timeout|transport-error|invalid-response|probe-error|"
    r"state-error|http-[1-5][0-9]{2}|parse-(?:json|body|head|code|data|routings))"
)
PREFIX = "[Daily flight] "


def pages(path):
    data = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", path],
        check=True, capture_output=True,
    )
    result = json.loads(data.stdout)
    if not isinstance(result, list) or not result or not all(isinstance(p, list) for p in result):
        raise ValueError("Unexpected GitHub pagination response")
    return [item for page in result for item in page]


def write(path, method="POST", **fields):
    args = ["gh", "api", "--silent", "--method", method, path]
    for key, value in fields.items():
        args.extend(["-f", f"{key}={value}"])
    subprocess.run(args, check=True, capture_output=True)


def matching(endpoint, kind):
    issues = pages(f"{endpoint}?state=open&creator=github-actions%5Bbot%5D&per_page=100")
    pattern = re.compile(re.escape(PREFIX) + f"(?:{ROUTE})?" + re.escape(kind))
    matches = {}
    for issue in issues:
        if ("pull_request" in issue or (issue.get("user") or {}).get("login") != BOT
                or not pattern.fullmatch(issue["title"])):
            continue
        matches[issue["number"]] = issue
    for number in sorted(matches):
        if matches[number]["locked"]:
            print(f"::warning::Skipping locked daily flight issue #{number}")
        else:
            yield matches[number]


def bot_posts(path, issue):
    comments = pages(f"{path}/comments?per_page=100")
    return {issue.get("body")} | {
        comment["body"] for comment in comments
        if (comment.get("user") or {}).get("login") == BOT
    }


def report(endpoint, kind, body, marker):
    title = PREFIX + kind
    matches = list(matching(endpoint, kind))
    if not matches:
        write(endpoint, title=title, body=body)
        return 0

    primary = matches[0]["number"]
    path = f"{endpoint}/{primary}"
    posts = bot_posts(path, matches[0])
    if matches[0]["title"] != title:
        write(path, "PATCH", title=title)
    if not any(marker in (post or "") for post in posts):
        write(f"{path}/comments", body=body)

    failed = False
    for issue in matches[1:]:
        number = issue["number"]
        duplicate = f"{endpoint}/{number}"
        try:
            history = f"同類歷史紀錄見 #{number}"
            redirect = f"後續追蹤請見 #{primary}"
            if history not in posts:
                write(f"{path}/comments", body=history)
            if redirect not in bot_posts(duplicate, issue):
                write(f"{duplicate}/comments", body=redirect)
            write(duplicate, "PATCH", state="closed")
        except (subprocess.CalledProcessError, ValueError):
            print(f"::error::Could not consolidate daily flight issue #{number}")
            failed = True
    return int(failed)


def main():
    summary = os.environ.get("SUMMARY", "")
    if len(summary) > 256 or not re.fullmatch(ROUTE + OUTCOME, summary):
        summary = "workflow-error"
    day = os.environ.get("DAY", "")
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        day = "unknown"
    repository = os.environ["GITHUB_REPOSITORY"]
    run = os.environ["GITHUB_RUN_ID"]
    if not re.fullmatch(r"[0-9]+", run):
        raise ValueError("Invalid run ID")
    url = f"{os.environ['GITHUB_SERVER_URL']}/{repository}/actions/runs/{run}"
    attempt = os.environ.get("PROBE_ATTEMPT") or "0"
    if not re.fullmatch(r"[0-9]+", attempt):
        raise ValueError("Invalid probe attempt")
    marker = f"<!-- daily-flight-run:{run}:{attempt} -->"
    body = f"{summary} · 出發日 {day} · [查看 CI 執行紀錄]({url})\n\n{marker}"
    return report(f"repos/{repository}/issues", summary.split()[-1], body, marker)


if __name__ == "__main__":
    raise SystemExit(main())
