"""Failure injection at the online release publication boundary."""

import json
import os
from unittest.mock import Mock

import pytest

from backend import detail, stops
import scraper
import state_util
from v3_tests import test_stop_management as management

round_clock = management.round_clock


@pytest.mark.parametrize("fault", ["state_sync", "audit", "audit_sync", "crash"])
def test_incomplete_release_keeps_collectors_out(tmp_path, monkeypatch, fault):
    management.block(tmp_path)
    body = management.request(tmp_path)
    write = state_util.atomic_write_json
    send = Mock(side_effect=AssertionError)
    monkeypatch.setattr("requests.post", send)

    def inject(path, payload, **kwargs):
        final = path == tmp_path / stops.HISTORY and payload["actions"][0]["result"] == "released"
        if final and fault == "audit":
            raise OSError
        write(path, payload, **kwargs)
        if path == tmp_path / stops.STATE and fault == "crash":
            raise KeyboardInterrupt
        if (path == tmp_path / stops.STATE and fault == "state_sync") or (final and fault == "audit_sync"):
            raise OSError

    monkeypatch.setattr(state_util, "atomic_write_json", inject)
    with pytest.raises(KeyboardInterrupt if fault == "crash" else OSError):
        stops.release(tmp_path, body)
    status = stops.report(tmp_path)
    assert status.kind == "unknown" and not status.releasable
    assert status.actions[0].result == ("started" if fault == "crash" else "uncertain")
    assert json.loads((tmp_path / stops.PENDING).read_text())["id"] == status.actions[0].id
    with pytest.raises(OSError):
        state_util.try_acquire_lock(tmp_path / stops.STATE)
    monkeypatch.setattr(scraper, "_state_path", lambda: tmp_path / stops.STATE)
    assert scraper._acquire_run_lock() == (None, scraper.EXIT_LOCK_ERROR)
    with pytest.raises(detail.StopQuery):
        with detail.DetailProvider(tmp_path):
            pytest.fail("acquired a round before release was confirmed")
    with pytest.raises(stops.Refused, match="unavailable"):
        stops.release(tmp_path, body)
    assert stops.report(tmp_path).actions == status.actions
    send.assert_not_called()


@pytest.mark.parametrize("lock", [stops.STATE, stops.HISTORY])
def test_release_uses_bounded_flock(tmp_path, monkeypatch, round_clock, lock):
    before = management.block(tmp_path)
    body = management.request(tmp_path)
    flock = state_util.fcntl.flock

    def check_mode(fd, flags):
        if flags & state_util.fcntl.LOCK_EX:
            assert flags & state_util.fcntl.LOCK_NB
        return flock(fd, flags)

    with state_util.state_lock(tmp_path / lock):
        monkeypatch.setattr(state_util.fcntl, "flock", check_mode)
        with pytest.raises(stops.Refused, match="busy"):
            stops.release(tmp_path, body)
    assert round_clock.monotonic() == pytest.approx(103)
    assert json.loads((tmp_path / stops.STATE).read_text()) == before


def test_retries_preserve_audit(tmp_path, round_clock):
    management.block(tmp_path)
    body = management.request(tmp_path)
    stops.release(tmp_path, body)
    fd = state_util.try_acquire_lock(tmp_path / stops.STATE)
    try:
        for _ in range(52):
            with pytest.raises(stops.Refused, match="busy"):
                stops.release(tmp_path, body)
    finally:
        os.close(fd)
    actions = stops.report(tmp_path).actions
    assert len(actions) <= 50
    assert actions[0].result == "busy"
    assert actions[-1].result == "released"


def test_lock_wait_budget_is_shared(tmp_path, monkeypatch, round_clock):
    management.block(tmp_path)
    body = management.request(tmp_path)
    acquire = state_util.try_acquire_state_lock

    def delayed_history(path):
        if path == tmp_path / stops.HISTORY and round_clock.monotonic() < 102:
            return None
        return acquire(path)

    monkeypatch.setattr(state_util, "try_acquire_state_lock", delayed_history)
    fd = state_util.try_acquire_lock(tmp_path / stops.STATE)
    try:
        with pytest.raises(stops.Refused, match="busy"):
            stops.release(tmp_path, body)
    finally:
        os.close(fd)
    assert round_clock.monotonic() == pytest.approx(103)
    assert stops.report(tmp_path).actions[0].result == "busy"
