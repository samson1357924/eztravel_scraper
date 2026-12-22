"""Offline CLI tests use only synthetic temporary databases."""

import json
from datetime import datetime
from unittest.mock import patch

import pytest

from backend.maintenance import main
from v3_tests.test_catalog_retention import LATER, active, ready  # noqa: F401
from v3_tests.test_catalog_store import stored


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls.fromtimestamp(LATER.timestamp(), tz)


def invoke(args):
    with patch("datetime.datetime", Clock):
        main(args)


def test_preview_and_confirmed_single_batch(ready, capsys):  # noqa: F811
    store, _, _ = ready
    invoke(["catalog-preview", str(store.path)])
    output = json.loads(capsys.readouterr().out)
    assert output["policy"] == {"version": 2, "days": 30}
    assert output["capacity"]["active_catalogs"] == 1
    plan = output["preview"]
    assert plan["batch_catalogs"] == 1
    args = ["catalog-prune", str(store.path), "--version", str(plan["version"]),
            "--cutoff", plan["cutoff"], "--batch-token", plan["batch_token"]]
    with pytest.raises(SystemExit):
        invoke(args)
    assert stored(store)[1]
    with pytest.raises(SystemExit):
        invoke(args[:-1] + ["bad", "--confirm"])
    assert stored(store)[1]
    invoke(args + ["--confirm"])
    result = json.loads(capsys.readouterr().out)
    assert result["pruned_catalogs"] == 1
    assert not stored(store)[1]
    with pytest.raises(SystemExit):
        invoke(args + ["--confirm"])


def test_missing_database_is_refused(tmp_path):
    path = tmp_path / "missing.sqlite"
    with pytest.raises(SystemExit):
        invoke(["catalog-preview", str(path)])
    assert not path.exists()


def test_preview_handles_blocked_data_cleanly(ready, capsys):  # noqa: F811
    store, _, _ = ready
    with store.write() as conn:
        conn.exec_driver_sql(
            "UPDATE fare_catalog_entries SET payload=x'ff' WHERE ordinal=0"
        )
    before = stored(store)
    with pytest.raises(SystemExit) as exc_info:
        invoke(["catalog-preview", str(store.path)])
    assert exc_info.value.code != 0
    captured = capsys.readouterr()
    assert "damaged_catalog_batch" in captured.err
    assert "Traceback" not in captured.err
    assert stored(store) == before


def test_preview_reads_policy_and_capacity_in_one_transaction(ready, capsys):  # noqa: F811
    from sqlalchemy import event
    from backend import database

    store, _, _ = ready
    begins = 0
    original = database.Database

    class ObservedDatabase(original):
        def __init__(self, path):
            super().__init__(path)

            def count_begin(conn, cursor, sql, *args):
                nonlocal begins
                if sql.strip().upper().startswith("BEGIN"):
                    begins += 1

            event.listen(self.engine, "before_cursor_execute", count_begin)

    with patch.object(database, "Database", ObservedDatabase):
        invoke(["catalog-preview", str(store.path)])
    output = json.loads(capsys.readouterr().out)
    assert output["capacity"]["active_catalogs"] == 1
    assert output["preview"]["batch_catalogs"] == 1
    assert begins == 1


def test_missing_policy_blocks_cli_without_traceback(ready, capsys):  # noqa: F811
    store, _, _ = ready
    with store.write() as conn:
        conn.exec_driver_sql("DELETE FROM catalog_policy")
    before = stored(store)
    with pytest.raises(SystemExit):
        invoke(["catalog-preview", str(store.path)])
    err = capsys.readouterr().err
    assert "invalid_catalog_policy" in err and "Traceback" not in err
    assert stored(store) == before
