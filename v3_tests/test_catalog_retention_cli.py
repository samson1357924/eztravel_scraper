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
