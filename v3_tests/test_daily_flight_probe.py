from datetime import date
from unittest.mock import Mock

import requests
import pytest

from scripts import daily_flight_probe as daily


@pytest.mark.parametrize("status,body,expected", [
    (200, b'{"head":{"code":0},"data":{"routings":[]}}', "ok"),
    (200, b'not-json-private', "other_query_failure"),
    (429, b'private', "http-429"),
    (500, b'private', "http-500"),
])
def test_probe_once(monkeypatch, capsys, status, body, expected):
    response = requests.Response()
    response.status_code = status
    response._content = body
    response._content_consumed = True
    post = Mock(return_value=response)
    monkeypatch.setattr(requests, "post", post)
    assert daily.probe(date(2027, 3, 15), "TYO", "Ct") == expected
    post.assert_called_once()
    assert post.call_args.kwargs["allow_redirects"] is False
    assert capsys.readouterr() == ("", "")


def test_failure_output(monkeypatch, tmp_path, capsys):
    output = tmp_path / "output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setattr(daily.secrets, "choice", lambda options: options[0])
    monkeypatch.setattr(requests, "post", Mock(side_effect=requests.Timeout("private")))
    assert daily.main() == 1
    assert output.read_text().startswith("summary=TPE-TYO Ct transport-error\nday=")
    assert "private" not in str(capsys.readouterr())
