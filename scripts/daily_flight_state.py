"""Durable single-flight reservation in a dedicated private GitHub repository."""
import base64
import json
import math
import os
import re
import secrets
import subprocess
import time

from cli_policy import RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS, RATE_LIMIT_MAX_COOLDOWN_SECONDS


class StateError(Exception):
    """No permission to probe, or unable to confirm the durable state."""


def _epoch(value):
    return type(value) in (int, float) and 0 < value < 253402300800 and math.isfinite(value)


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise StateError()
    return fields


class Guard:
    def __init__(self):
        self.token = os.environ.pop("PROBE_STATE_TOKEN", "")
        repo = os.environ.get("PROBE_STATE_REPO", "")
        if (not self.token or not re.fullmatch(r"[a-zA-Z0-9-]+/[a-zA-Z0-9_][a-zA-Z0-9._-]*", repo)
                or repo.lower() == os.environ.get("GITHUB_REPOSITORY", "").lower()):
            raise StateError()
        self.repo = "repos/" + repo
        self.path = self.repo + "/contents/probe.json"
        self.sha = None

    def _api(self, endpoint, data=None):
        args = ["gh", "api", "--hostname", "github.com", endpoint]
        if data is not None:
            args.extend(["--method", "PUT", "--input", "-"])
        result = subprocess.run(
            args, input=json.dumps(data).encode() if data is not None else None,
            env=dict(os.environ, GH_TOKEN=self.token), capture_output=True, check=True, timeout=12,
        )
        return json.loads(result.stdout)

    def _save(self, state, sha):
        if not isinstance(sha, str) or not re.fullmatch("[a-f0-9]{40}", sha):
            raise StateError()
        content = base64.b64encode(json.dumps(state, sort_keys=True).encode()).decode()
        result = self._api(self.path, {
            "message": "Update daily probe guard", "content": content, "sha": sha, "branch": "main",
        })
        new_sha = result["content"]["sha"]
        if not isinstance(new_sha, str) or not re.fullmatch("[a-f0-9]{40}", new_sha) or new_sha == sha:
            raise StateError()
        return new_sha

    def reserve(self):
        try:
            if self.sha or self._api(self.repo)["private"] is not True:
                raise StateError()
            file = self._api(self.path + "?ref=main")
            if file["type"] != "file" or file["encoding"] != "base64" or not 0 < file["size"] <= 2048:
                raise StateError()
            raw = base64.b64decode(file["content"].replace("\n", ""), validate=True)
            state = json.loads(raw, object_pairs_hook=_unique_fields)
            now = time.time()
            if not _epoch(now) or len(raw) != file["size"]:
                raise StateError()
            if state != {"status": "ready"}:
                if (set(state) != {"status", "issued", "until"} or state["status"] != "cooldown"
                        or not _epoch(state["issued"]) or not _epoch(state["until"])
                        or not state["issued"] + RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS <= state["until"] <= now
                        or state["until"] > state["issued"] + RATE_LIMIT_MAX_COOLDOWN_SECONDS):
                    raise StateError()
            self.started = now
            self.sha = self._save({"status": "in_flight", "id": secrets.token_hex(16)}, file["sha"])
        except Exception:
            raise StateError() from None

    def finish(self, error):
        try:
            now = time.time()
            if not self.sha or not _epoch(now) or now < self.started:
                raise StateError()
            state = {"status": "ready"}
            if error is not None:
                state = {"status": "blocked"}
                issued, until = error.retry_after_issued_at, error.retry_after_deadline
                verified = (error.clock_unavailable is False
                            and error.retry_after_clamped is False
                            and error.retry_after_evidence in ("absent", "parsed")
                            and _epoch(issued) and _epoch(until) and self.started <= issued <= now
                            and issued <= until <= issued + RATE_LIMIT_MAX_COOLDOWN_SECONDS)
                if verified and error.status_code in (401, 403):
                    state = {"status": "blocked", "http_status": error.status_code,
                             "issued": issued, "until": until,
                             "evidence": error.retry_after_evidence}
                elif verified and error.status_code in (429, 503):
                    state = {"status": "cooldown", "issued": issued,
                             "until": max(until, issued + RATE_LIMIT_DEFAULT_COOLDOWN_SECONDS)}
            self._save(state, self.sha)
            self.sha = None
        except Exception:
            raise StateError() from None
