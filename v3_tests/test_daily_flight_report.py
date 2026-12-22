import json
import subprocess
from unittest.mock import Mock, call

import pytest

from scripts import daily_flight_report as daily

ENDPOINT = "repos/org/repo/issues"
KIND = "price_parse_failed+routing_structure"
TITLE = daily.PREFIX + KIND
BOT = {"login": daily.BOT}


def issue(number, title=TITLE, **kwargs):
    return dict({"number": number, "title": title, "user": BOT, "locked": False}, **kwargs)


def response(*pages):
    return Mock(stdout=json.dumps(pages).encode())


@pytest.fixture
def gh(monkeypatch):
    monkeypatch.setenv("SUMMARY", f"TPE-TYO EzTravel {KIND}")
    monkeypatch.setenv("DAY", "2027-01-02")
    monkeypatch.setenv("GITHUB_SERVER_URL", "https://github.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "org/repo")
    monkeypatch.setenv("GITHUB_RUN_ID", "123")
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    return run


def test_create_and_retry_same_run(gh):
    gh.side_effect = [response([]), None]
    assert daily.main() == 0
    args = gh.call_args.args[0]
    assert args[:8] == ["gh", "api", "--silent", "--method", "POST", ENDPOINT, "-f", f"title={TITLE}"]
    body = args[-1].removeprefix("body=")
    assert "TPE-TYO EzTravel" in body and "2027-01-02" in body
    assert "https://github.com/org/repo/actions/runs/123" in body
    gh.side_effect = [response([issue(2, body=body)]), response([])]
    assert daily.main() == 0


def test_unexpected_outputs_and_locked_issue(gh, monkeypatch, capsys):
    monkeypatch.setenv("SUMMARY", "TPE-TYO Ct secret\n@someone")
    monkeypatch.setenv("DAY", "secret")
    gh.side_effect = [response([issue(1, daily.PREFIX + "workflow-error", locked=True)]), None]
    assert daily.main() == 0
    assert "locked" in capsys.readouterr().out
    assert "workflow-error" in str(gh.call_args)
    assert "secret" not in str(gh.call_args)


def test_paginated_legacy_and_retry_after_failed_close(gh, monkeypatch):
    primary = issue(9, daily.PREFIX + "TPE-LAX Ct " + KIND)
    listing = response(
        [issue(1, pull_request={}), issue(2, user={"login": "human"}),
         issue(3, TITLE + "-extra"), issue(4, locked=True), issue(11), primary],
        [primary, issue(12), issue(5, daily.PREFIX + "TPE-X Ct " + KIND)],
    )
    write = Mock(side_effect=[None] * 4 + [subprocess.CalledProcessError(1, "gh")] + [None] * 3)
    monkeypatch.setattr(daily, "write", write)
    gh.side_effect = [listing, response([]), response([]), response([])]
    assert daily.main() == 1
    assert gh.call_args_list[0].args[0] == [
        "gh", "api", "--paginate", "--slurp",
        ENDPOINT + "?state=open&creator=github-actions%5Bbot%5D&per_page=100",
    ]
    path = ENDPOINT + "/9"
    body = write.call_args_list[1].kwargs["body"]
    assert write.call_args_list == [
        call(path, "PATCH", title=TITLE),
        call(path + "/comments", body=body),
        call(path + "/comments", body="同類歷史紀錄見 #11"),
        call(ENDPOINT + "/11/comments", body="後續追蹤請見 #9"),
        call(ENDPOINT + "/11", "PATCH", state="closed"),
        call(path + "/comments", body="同類歷史紀錄見 #12"),
        call(ENDPOINT + "/12/comments", body="後續追蹤請見 #9"),
        call(ENDPOINT + "/12", "PATCH", state="closed"),
    ]
    write.reset_mock(side_effect=True)
    gh.side_effect = [
        response([issue(9), issue(11)]),
        response([{"user": BOT, "body": body}], [{"user": BOT, "body": "同類歷史紀錄見 #11"}]),
        response([], [{"user": BOT, "body": "後續追蹤請見 #9"}]),
    ]
    assert daily.main() == 0
    write.assert_called_once_with(ENDPOINT + "/11", "PATCH", state="closed")


def test_listing_failure_never_creates_issue(gh):
    gh.side_effect = subprocess.CalledProcessError(1, "gh")
    with pytest.raises(subprocess.CalledProcessError):
        daily.main()
    assert gh.call_count == 1


def test_only_a_new_probe_attempt_adds_another_event(gh, monkeypatch):
    monkeypatch.setenv("PROBE_ATTEMPT", "1")
    gh.side_effect = [response([]), None]
    assert daily.main() == 0
    body = gh.call_args.args[0][-1].removeprefix("body=")
    first = response([issue(2, body=body)])
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "2")
    gh.side_effect = [first, response([])]
    assert daily.main() == 0
    monkeypatch.setenv("PROBE_ATTEMPT", "3")
    gh.side_effect = [first, response([]), None]
    assert daily.main() == 0
    assert "daily-flight-run:123:3" in gh.call_args.args[0][-1]
