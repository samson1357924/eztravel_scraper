from datetime import datetime, timezone
from unittest.mock import Mock

import pytest
import requests

from scripts import daily_flight_probe as daily


@pytest.fixture
def offline(monkeypatch, tmp_path):
    guard = Mock()
    monkeypatch.setattr(daily, "Guard", lambda: guard)
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(daily.secrets, "choice", lambda options: options[-1])
    now = datetime(2026, 12, 31, 16, tzinfo=timezone.utc)
    monkeypatch.setattr(daily, "datetime", Mock(now=now.astimezone))
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    return guard, output, post


@pytest.mark.parametrize("status,body,expected", [
    (200, b'{"head":{"code":0},"data":{"routings":[]}}', "ok"),
    (200, b'{"head":{"code":0},"data":null}', "ok"),
    (200, b'{"head":{"code":0},"data":{"routings":null}}', "ok"),
    (200, b'{"head":{"code":0},"data":{"routings":[{"prices":[{"price":12345}]}]}}', "ok"),
    (200, b'{"head":{"code":0},"data":{"routings":[null,{"prices":[{"price":12345},null]}]}}',
     "price_parse_failed+routing_structure"),
    (200, b'not-json-private', "parse-json"),
    (200, b'{"head":{"code":42,"message":"private"}}', "parse-code"),
    (302, b'private', "http-302"),
    (401, b'private', "http-401"),
    (403, b'private', "http-403"),
    (429, b'private', "http-429"),
    (500, b'private', "http-500"),
    (503, b'private', "http-503"),
])
def test_probe_once(offline, capsys, status, body, expected):
    guard, output, post = offline
    response = requests.Response()
    response.status_code = status
    response.headers["Retry-After"] = "172800"
    response._content = body
    response._content_consumed = True
    post.return_value = response
    assert daily.main() == int(expected != "ok")
    guard.reserve.assert_called_once_with()
    post.assert_called_once()
    kwargs = post.call_args.kwargs
    assert kwargs["allow_redirects"] is False
    assert 0 < kwargs["timeout"] <= 30
    assert kwargs["json"]["data"].items() >= {
        "resourceType": "EzTravel", "fromCityCode": "TPE", "toCityCode": "SYD",
        "outboundDate": "15/02/2027", "journeyType": 1, "adultCnt": 1,
    }.items()
    guard.finish.assert_called_once()
    error, = guard.finish.call_args.args
    if status in (401, 403, 429, 503):
        assert isinstance(error, daily.scraper._RateLimitedError)
        assert error.status_code == status
        assert error.retry_after_deadline is not None
    else:
        assert error is None
    summary = f"TPE-SYD EzTravel {expected}"
    assert capsys.readouterr() == (f"2027-02-15 {summary}\n", "")
    if expected == "ok":
        assert not output.exists()
    else:
        assert output.read_text() == f"summary={summary}\nday=2027-02-15\n"


@pytest.mark.parametrize("stream", [False, True])
def test_transport_error(offline, stream):
    guard, output, post = offline
    if stream:
        response = requests.Response()
        response.status_code = 200
        response.iter_content = Mock(side_effect=requests.ReadTimeout("private"))
        post.return_value = response
    else:
        post.side_effect = requests.Timeout("private")
    assert daily.main() == 1
    assert output.read_text().startswith("summary=TPE-SYD EzTravel transport-error\n")
    if stream:
        guard.finish.assert_called_once_with(None)
    else:
        guard.finish.assert_not_called()


def test_unknown_post_result_blocks_next_run(monkeypatch, tmp_path, capsys):
    from v3_tests.test_daily_flight_state import Store

    store = Store()
    monkeypatch.setenv("PROBE_STATE_REPO", "test/private")
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setattr(daily.Guard, "_api", lambda self, *args: store.api(*args))
    post = Mock(side_effect=requests.ReadTimeout("private"))
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setenv("PROBE_STATE_TOKEN", "synthetic")
    assert daily.main() == 1
    assert capsys.readouterr().out.endswith(" transport-error\n")
    assert store.state["status"] == "in_flight"
    post.assert_called_once()
    post.reset_mock()
    monkeypatch.setenv("PROBE_STATE_TOKEN", "synthetic")
    assert daily.main() == 1
    assert capsys.readouterr().out.endswith(" state-error\n")
    post.assert_not_called()


def test_deadline(monkeypatch, offline):
    guard, output, _ = offline
    clock = Mock(side_effect=[10, 67])
    monkeypatch.setattr(daily, "time", Mock(monotonic=clock))
    query = Mock(return_value=daily.scraper._QueryResult(False, None, deadline_timed_out=True))
    monkeypatch.setattr(daily.scraper, "query_detail", query)
    assert daily.main() == 1
    guard.finish.assert_not_called()
    assert query.call_args.kwargs["deadline"] == 70
    assert query.call_args.kwargs["get_timeout"]() == 3
    assert output.read_text().startswith("summary=TPE-SYD EzTravel timeout\n")


def test_deadline_expired_before_post(monkeypatch, offline):
    guard, output, post = offline
    monkeypatch.setattr(daily, "time", Mock(monotonic=Mock(side_effect=[10, 70])))
    assert daily.main() == 1
    post.assert_not_called()
    guard.finish.assert_called_once_with(None)
    assert output.read_text().startswith("summary=TPE-SYD EzTravel timeout\n")


def test_blocked(offline):
    guard, output, post = offline
    guard.reserve.side_effect = daily.StateError("private")
    assert daily.main() == 1
    post.assert_not_called()
    guard.finish.assert_not_called()
    assert output.read_text().startswith("summary=TPE-SYD EzTravel state-error\n")


@pytest.mark.parametrize("error", [RuntimeError, TimeoutError])
def test_unexpected_error_preserves_reservation(monkeypatch, offline, capsys, error):
    guard, output, _ = offline
    monkeypatch.setattr(daily.scraper, "query_detail", Mock(side_effect=error("private")))
    assert daily.main() == 1
    guard.finish.assert_not_called()
    assert output.read_text().startswith("summary=TPE-SYD EzTravel probe-error\n")
    assert "private" not in str(capsys.readouterr())


def test_unknown_cause_is_never_interpolated():
    result = daily.scraper._QueryResult(True, 12345, causes={"private\nday=override"})
    result.diagnostic = {"http_status": 200}
    assert daily.classify(result) == "invalid-response"


def test_finish_failure_never_retries(monkeypatch, offline, capsys):
    guard, output, post = offline
    monkeypatch.setattr(daily.secrets, "choice", lambda options: options[0])
    guard.finish.side_effect = daily.StateError("private")
    response = requests.Response()
    response.status_code = 500
    post.return_value = response
    assert daily.main() == 1
    post.assert_called_once()
    assert post.call_args.kwargs["json"]["data"]["resourceType"] == "Ct"
    guard.finish.assert_called_once_with(None)
    assert output.read_text() == "summary=TPE-TYO Ct state-error\nday=2027-02-15\n"
    assert "private" not in str(capsys.readouterr())
