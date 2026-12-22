from datetime import date
from unittest.mock import Mock

import pytest

import scraper


@pytest.mark.parametrize("body,stage", [
    (ValueError("private"), "json"),
    (["private"], "body"),
    ({"head": "private"}, "head"),
    ({"head": {"code": "private"}}, "code"),
    ({"head": {"code": 0}}, "data"),
    ({"head": {"code": 0}, "data": "private"}, "data"),
    ({"head": {"code": 0}, "data": {}}, "routings"),
    ({"head": {"code": 0}, "data": {"routings": "private"}}, "routings"),
])
def test_detail_parse_issue(monkeypatch, body, stage):
    response = Mock(status_code=200)
    response.json.side_effect = [body]
    monkeypatch.setattr(scraper.requests, "post", Mock(return_value=response))
    result = scraper.query_detail(
        date(2027, 1, 25), "Ct", origin="TPE", destination="BKI",
        fare_scope="direct", to_minor=int,
    )
    assert result == (False, None, "invalid_response")
    assert result.diagnostic["parse_issue"] == stage
    assert "private" not in repr(result.diagnostic)
    response.close.assert_called_once()
