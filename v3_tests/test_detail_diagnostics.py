"""Per-source diagnostics through the real worker, synthetic transport only."""

from datetime import datetime, timedelta
import json
from unittest.mock import Mock

import pytest
import requests

from backend.detail import CACHE_TTL, DetailProvider
from v3_tests.test_detail import DAY, NOW, STATE, TASK, response
from v3_tests.test_worker_conditions import listings, setup
from v3_tests.test_fare_matching import offer


@pytest.mark.parametrize("second", ["connect_timeout", "http_error", "price"])
def test_worker_preserves_per_source_facts_and_cached_origin(tmp_path, monkeypatch, capsys, second):
    worker, http, run = setup(tmp_path, monkeypatch, enabled=False)
    private = "synthetic-sensitive-marker"
    http.side_effect = [
        requests.ReadTimeout(private),
        {
            "connect_timeout": requests.ConnectTimeout(private),
            "http_error": response(status=502),
            "price": listings([offer(n) for n in (100, 120, 150, 170)])[1],
        }[second],
    ]

    def collect(cached):
        result = run()
        assert result["requests"] == (0 if cached else 2)
        assert result["status"] == ("partial" if second == "price" else "failed")
        rows = worker.store.list_prices(result["task_id"], run_id=result["id"])
        assert len(rows) == 2
        diagnostics = {row["source"]: row["diagnostic"] for row in rows}
        for item in diagnostics.values():
            assert item["cached"] is cached
            expiry = 60 if item.get("reason") in {"read_timeout", "connect_timeout"} else 900
            assert datetime.fromisoformat(item["cache_expires_at"]) == NOW + timedelta(seconds=expiry)
            assert item["duration_ms"] >= 0
        assert diagnostics["Ct"]["reason"] == "read_timeout"
        assert "http_status" not in diagnostics["Ct"]
        ez = diagnostics["EzTravel"]
        if second == "price":
            assert ez["http_status"] == 200 and "reason" not in ez
            assert next(row for row in rows if row["source"] == "EzTravel")["price_minor"] == 12000
        else:
            assert ez["reason"] == second
            assert ez.get("http_status") == (502 if second == "http_error" else None)
        return diagnostics

    first = collect(False)
    assert collect(True) == {src: dict(item, cached=True) for src, item in first.items()}
    assert http.call_count == 2
    assert private not in str(capsys.readouterr())
    for path in tmp_path.iterdir():
        if path.is_file():
            assert private.encode() not in path.read_bytes()


@pytest.mark.parametrize("value", [None, {"reason": "unsafe"}, {"reason": "read_timeout", "duration_ms": -1}])
def test_legacy_and_invalid_cached_diagnostics_are_unknown(tmp_path, monkeypatch, value):
    path = tmp_path / (STATE + ".detail")
    row = dict(observed_at=NOW.isoformat(), status="error", price_minor=None, complete=False)
    if value is not None:
        row["diagnostic"] = value
    path.write_text(json.dumps({"entries": {f"SPK>TPE|{DAY}|Ct": row}}))
    post = Mock()
    monkeypatch.setattr(requests, "post", post)
    with DetailProvider(tmp_path, allow_live=True) as provider:
        hit = provider.fetch(TASK, DAY, "Ct", NOW + timedelta(seconds=899))
    assert hit["status"] == "error" and hit["requests"] == 0
    assert hit["observed_at"] == NOW
    assert hit["diagnostic"]["cached"] is True
    assert datetime.fromisoformat(hit["diagnostic"]["cache_expires_at"]) == NOW + CACHE_TTL
    assert hit["diagnostic"].keys() == {"cached", "cache_expires_at"}
    post.assert_not_called()
