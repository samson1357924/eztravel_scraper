"""Offline coverage of the optional list diagnostics column."""

from datetime import UTC, datetime, timedelta

from alembic import command
from alembic.config import Config
import pytest

from backend.contracts import DetailDiagnostic, TaskSpec
from backend.database import MIGRATIONS
from backend.history import calendar_rows
from backend.maintenance import backup_database, restore_database
from backend.store import Store, migrate

NOW = datetime(2030, 1, 1, tzinfo=UTC)
DAY = NOW.date()
FACTS = dict(cached=False, http_status=200, duration_ms=2385,
             cache_expires_at="2030-01-01T00:15:00Z")


def start(path):
    migrate(path)
    store = Store(path)
    spec = TaskSpec(name="demo", origin="AAA", destination="BBB", rolling_days=1)
    key = store.create_task(spec, NOW)["id"]
    rid = store.enqueue(key, NOW)["id"]
    store.claim(NOW)
    return store, key, rid


def downgrade(store):
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS).replace("%", "%%"))
    with store.engine.begin() as conn:
        config.attributes["connection"] = conn
        command.downgrade(config, "0010")


def test_legacy_price_survives_downgrade_and_upgrade_without_inferred_reason(tmp_path):
    store, key, rid = start(tmp_path / "db")
    store.record_price(rid, DAY, "Ct", NOW, "error", complete=False)
    downgrade(store)
    migrate(store.path)
    row, = store.list_prices(key)
    assert row["status"] == "error" and row["diagnostic"] is None


def test_diagnostics_survive_restore_and_guard_downgrade(tmp_path):
    store, key, rid = start(tmp_path / "db")
    facts = dict(FACTS, cached=True, retry_count=1, http_status=502, reason="http_error")
    for _ in range(2):
        store.record_price(rid, DAY, "Ct", NOW, "error", complete=False, diagnostic=facts)
    store.record_price(rid, DAY, "EzTravel", NOW, "price", 300, diagnostic=FACTS)
    backup_database(store.path, tmp_path / "backup")
    restore_database(tmp_path / "backup", tmp_path / "copy")
    restored = Store(tmp_path / "copy")
    with pytest.raises(RuntimeError, match="detail diagnostics"):
        downgrade(restored)
    assert restored.schema_ready()
    assert {r["source"]: r["diagnostic"] for r in restored.list_prices(key)} == {
        "Ct": facts, "EzTravel": FACTS,
    }


@pytest.mark.parametrize("invalid", [
    {"retry_count": -1}, {"retry_count": 2}, {"retry_count": True}, {"retry_count": "1"},
    {"reason": "private"}, {"raw": "private"}, {"http_status": 99},
    {"http_status": 600}, {"cached": 1}, {"duration_ms": False},
    {"duration_ms": -1}, {"duration_ms": 2**31}, {"cache_expires_at": "private"},
    {"cache_expires_at": "2030-01-01T00:15:00+00:99"},
    {"cache_expires_at": "2030-01-01T00:15:00-12:60"},
    {"cache_expires_at": "2030-01-01T00:15:00+24:00"},
    {"cache_expires_at": "2030-01-01T00:15:00"}, {"cache_expires_at": 2000000000},
])
def test_diagnostics_are_strict(invalid):
    with pytest.raises(ValueError):
        DetailDiagnostic.model_validate(FACTS | invalid)


@pytest.mark.parametrize("offset", ["Z", "+00:00", "-07:30"])
def test_expiry_preserves_valid_offset(offset):
    expiry = f"2030-01-01T00:15:00{offset}"
    facts = DetailDiagnostic.model_validate(dict(FACTS, cache_expires_at=expiry))
    assert facts.cache_expires_at.isoformat() == expiry.replace("Z", "+00:00")


def test_corrupt_or_masked_diagnostic_never_hides_price_or_carries_forward(tmp_path):
    store, key, rid = start(tmp_path / "db")
    with pytest.raises(ValueError):
        store.record_price(rid, DAY, "Ct", NOW, "price", 300, diagnostic=dict(FACTS, raw="private"))
    store.record_price(rid, DAY, "Ct", NOW, "price", 300, diagnostic=FACTS)
    store.finish(rid, "partial", NOW, completed=1)
    assert calendar_rows(store, key, DAY, DAY)[0]["diagnostic"] == FACTS
    later = NOW + timedelta(minutes=1)
    second = store.enqueue(key, later)["id"]
    store.claim(later)
    store.finish(second, "failed", later, error="provider")
    row = calendar_rows(store, key, DAY, DAY)[0]
    assert row["status"] == "missing" and row["diagnostic"] is None
    for raw in (b'{"cached":true,"raw":"private"}', b'\xff', b'x' * 513):
        with store.write() as conn:
            conn.exec_driver_sql("UPDATE price_observations SET diagnostic=?", (raw,))
        row, = store.list_prices(key)
        assert row["price_minor"] == 300 and row["diagnostic"] is None


@pytest.mark.parametrize(("status", "complete", "facts"), [
    ("price", True, dict(reason="http_error", http_status=502)),
    ("sold_out", True, dict(reason="read_timeout")),
    ("price", False, dict(reason="http_error", http_status=502)),
    ("error", False, dict(reason="http_error", http_status=200)),
    ("error", False, dict(reason="connect_timeout", http_status=200)),
])
def test_inconsistent_cached_diagnostics_preserve_observation(tmp_path, status, complete, facts):
    from backend.detail import _cache_hit
    from backend.dto import Price

    store, key, rid = start(tmp_path / "db")
    amount = 300 if status == "price" else None
    raw = dict(cached=False, **facts)
    hit = _cache_hit(dict(
        status=status, complete=complete, price_minor=amount,
        observed_at=NOW.isoformat(), diagnostic=raw,
    ), "Ct")
    assert hit["diagnostic"] == dict(cached=True, cache_expires_at=FACTS["cache_expires_at"])
    store.record_price(rid, DAY, "Ct", NOW, status, amount, complete=complete, diagnostic=raw)
    row, = store.list_prices(key, audit=True)
    assert row["diagnostic"] == {"cached": False}
    # The wire model also protects records damaged after persistence.
    price = Price.model_validate(dict(row, diagnostic=raw))
    assert price.diagnostic.reason is None and price.diagnostic.http_status is None
    assert price.price_minor == amount


def test_bounded_scope_diagnostic_round_trip():
    from backend.schema import _DiagnosticData

    codec = _DiagnosticData()
    counts = dict(routes=100, offers=100, affected_routes=10, affected_offers=10,
                  issues={"price": 6, "currency": 2, "time": 1, "segments": 1})
    coverage = dict(direct=counts, connecting=counts, all=dict(
        routes=198, offers=198, affected_routes=18, affected_offers=18,
        issues={"price": 12, "currency": 4, "time": 1, "segments": 1},
    ))
    facts = FACTS | dict(reason="invalid_response", coverage=coverage)
    blob = codec.process_bind_param(facts, None)
    assert len(blob) > 512
    assert codec.process_result_value(blob, None)["coverage"] == coverage
    assert codec.process_result_value(blob.ljust(2049), None) is None
    assert codec.process_result_value(b'{"cached":true}'.ljust(513), None) is None
    assert codec.process_result_value(blob.replace(b'"currency"', b'"unexpected"'), None) is None
