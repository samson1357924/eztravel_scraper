"""Offline tests for the persistent single-flight probe guard."""
import base64
import json
from types import SimpleNamespace

import pytest

from scripts import daily_flight_state as module


class Store:
    def __init__(self, state=None):
        self.state = {"status": "ready"} if state is None else state
        self.version = 1
        self.read_error = False
        self.write_error = False
        self.malformed = False

    @property
    def sha(self):
        return f"{self.version:040x}"

    def api(self, endpoint, data=None):
        if endpoint == "repos/test/private":
            return {"private": True}
        if data is None:
            if self.read_error:
                raise OSError("unreadable")
            raw = json.dumps(self.state).encode()
            return {"type": "file", "encoding": "base64", "size": len(raw),
                    "content": "!" if self.malformed else base64.b64encode(raw).decode(),
                    "sha": self.sha}
        if self.write_error or data["sha"] != self.sha:
            raise OSError("write failed or conflict")
        self.state = json.loads(base64.b64decode(data["content"]))
        self.version += 1
        return {"content": {"sha": self.sha}}


@pytest.fixture
def env(monkeypatch):
    store = Store()
    now = [1_700_000_000.0]
    monkeypatch.setenv("PROBE_STATE_REPO", "test/private")
    monkeypatch.setenv("GITHUB_REPOSITORY", "test/public")
    monkeypatch.setattr(module.Guard, "_api", lambda self, endpoint, data=None: store.api(endpoint, data))
    monkeypatch.setattr(module.time, "time", lambda: now[0])

    def guard():
        monkeypatch.setenv("PROBE_STATE_TOKEN", "synthetic")
        return module.Guard()

    return store, now, guard


def refusal(status, now, *, until=None, **overrides):
    fields = dict(status_code=status, clock_unavailable=False, retry_after_clamped=False,
                  retry_after_evidence="parsed", retry_after_issued_at=now,
                  retry_after_deadline=until if until is not None else now + 300)
    fields.update(overrides)
    return SimpleNamespace(**fields)


def invoke(guard, error=None):
    """Count synthetic provider POSTs, which happen only after reservation."""
    posts = 0
    try:
        guard.reserve()
        posts += 1
        guard.finish(error)
    except module.StateError:
        pass
    return posts


@pytest.mark.parametrize("status", [401, 403])
def test_denial_blocks_next_invocation(env, status):
    store, now, guard = env
    assert invoke(guard(), refusal(status, now[0])) == 1
    assert store.state["status"] == "blocked"
    assert invoke(guard()) == 0


def test_long_cooldown_blocks_until_expired(env):
    store, now, guard = env
    until = now[0] + 86400
    assert invoke(guard(), refusal(429, now[0], until=until)) == 1
    assert store.state["until"] == until
    assert invoke(guard()) == 0
    now[0] = until
    assert invoke(guard()) == 1
    assert store.state == {"status": "ready"}


@pytest.mark.parametrize("failure", ["read_error", "malformed", "write_error"])
def test_state_failures_do_not_send_posts(env, failure):
    store, _, guard = env
    setattr(store, failure, True)
    assert invoke(guard()) == 0
    assert invoke(guard()) == 0


def test_clock_rollback_leaves_reservation_and_blocks_next(env):
    store, now, guard = env
    first = guard()
    first.reserve()
    now[0] -= 1
    with pytest.raises(module.StateError):
        first.finish(None)
    assert store.state["status"] == "in_flight"
    assert invoke(guard()) == 0


def test_abandoned_reservation_blocks_next_invocation(env):
    store, _, guard = env
    guard().reserve()
    assert store.state["status"] == "in_flight"
    assert invoke(guard()) == 0


def test_concurrent_reservations_conflict(env, monkeypatch):
    store, _, guard = env
    first, second = guard(), guard()
    original = store.api
    raced = False

    def race(endpoint, data=None):
        nonlocal raced
        if data is not None and not raced:
            raced = True
            second.reserve()
        return original(endpoint, data)

    monkeypatch.setattr(store, "api", race)
    with pytest.raises(module.StateError):
        first.reserve()
    assert second.sha == store.sha
    assert invoke(guard()) == 0


def test_finish_write_failure_blocks_next_invocation(env):
    store, _, guard = env
    first = guard()
    first.reserve()
    store.write_error = True
    with pytest.raises(module.StateError):
        first.finish(None)
    store.write_error = False
    assert invoke(guard()) == 0


@pytest.mark.parametrize("status", [401, 403, 429, 503])
def test_actual_probe_respects_previous_restriction(env, monkeypatch, tmp_path, status):
    from unittest.mock import Mock

    import requests
    from scripts import daily_flight_probe as daily

    store, now, _ = env
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    reply = requests.Response()
    reply.status_code = status
    reply.headers["Retry-After"] = "172800"
    reply._content = b"private"
    reply._content_consumed = True
    post = Mock(return_value=reply)
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setenv("PROBE_STATE_TOKEN", "synthetic")
    assert daily.main() == 1
    post.assert_called_once()
    assert store.state["status"] == ("blocked" if status in (401, 403) else "cooldown")
    now[0] += 86400
    post.reset_mock()
    monkeypatch.setenv("PROBE_STATE_TOKEN", "synthetic")
    assert daily.main() == 1
    post.assert_not_called()


@pytest.mark.parametrize("status", [401, 403])
def test_verified_denial_metadata_never_auto_releases(env, status):
    store, now, guard = env
    issued = now[0]
    assert invoke(guard(), refusal(status, issued, until=issued + 172800)) == 1
    assert store.state == {"status": "blocked", "http_status": status, "issued": issued,
                           "until": issued + 172800, "evidence": "parsed"}
    now[0] += 172801
    assert invoke(guard()) == 0


@pytest.mark.parametrize("overrides", [
    {"retry_after_clamped": True}, {"clock_unavailable": True},
    {"retry_after_evidence": "invalid"}, {"retry_after_deadline": None},
])
def test_unverified_denial_has_no_deadline(env, overrides):
    store, now, guard = env
    assert invoke(guard(), refusal(403, now[0], **overrides)) == 1
    assert store.state == {"status": "blocked"}
    assert invoke(guard()) == 0
