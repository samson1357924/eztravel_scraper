"""Malformed pagination never authorizes an early retry."""
from datetime import datetime, timedelta

import pytest

from backend.detail import DetailProvider
from v3_tests.test_coverage_integration import listing
from v3_tests.test_scoped_round import task_spec
from v3_tests.test_transient_cache import DAY, NOW, http as mock_http

http = mock_http


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("head,data,minutes", [
    ({}, {"hasMore": True}, 2),
    ({}, {"totalCount": 3}, 2),
    ({}, {"page": 1, "totalPages": 2}, 2),
    ({}, {"nextPageToken": "token"}, 2),
    ({}, {"hasMore": "true"}, 15),
    ({"hasMore": True}, {"totalCount": "3"}, 15),
    ({"hasMore": True}, {"has_next": False}, 15),
    ({"complete": True}, {"hasMore": True}, 15),
    ({"hasMore": True}, {"totalCount": 2}, 15),
    ({"hasMore": False}, {"totalCount": 3}, 15),
    ({}, {"page": 3, "totalPages": 2}, 15),
    ({}, {"totalCount": 1}, 15),
    ({}, {"pagination": {}}, 15),
    ({}, {"nextPageToken": []}, 15),
    ({}, {"offset": False}, 15),
    ({}, {"totalPages": 2, "hasPrevious": True, "hasNext": True}, 15),
    ({}, {"totalPages": 3, "hasNext": False, "offset": 1}, 15),
    ({}, {"totalPages": 2, "hasNext": False}, 2),
    ({}, {"totalPages": 3, "hasPrevious": True, "hasNext": True}, 2),
    ({}, {"totalPages": 3, "hasPrevious": False, "hasNext": False}, 15),
    ({}, {"offset": 1, "total": 6, "hasMore": False}, 15),
    ({}, {"page": 2, "total": 3, "hasMore": True}, 15),
    ({}, {"page": 3, "offset": 1}, 15),
    ({}, {"page": 2, "totalPages": 5, "total": 4}, 15),
    ({}, {"offset": 1, "total": 3, "hasMore": False}, 2),
    ({}, {"page": 2, "total": 4, "hasMore": True}, 2),
])
def test_partial_pagination_expiry(tmp_path, http, scoped, head, data, minutes):
    spec = task_spec(retain_connecting=scoped, direct_only=scoped)
    http.return_value = listing(None)
    body = http.return_value.json.return_value
    body["head"].update(head)
    body["data"].update(data)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        row = provider.fetch(spec, DAY, "Ct", NOW)
    assert row["offers"] and not row["complete"]
    assert datetime.fromisoformat(row["diagnostic"]["cache_expires_at"]) == NOW + timedelta(minutes=minutes)
    assert http.call_count == 1
    with DetailProvider(tmp_path, allow_live=True) as provider:
        next_row = provider.fetch(spec, DAY, "Ct", NOW + timedelta(seconds=120))
    assert next_row["requests"] == int(minutes == 2)
    assert http.call_count == (2 if minutes == 2 else 1)
