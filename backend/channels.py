"""Write-only local notification settings and worker-owned test delivery."""

from datetime import UTC, datetime, timedelta
import json
import os
import re
from pathlib import Path
import stat
from types import SimpleNamespace
from uuid import uuid4

from notification_util import channel_configured, send_notification
from state_util import atomic_write_json, state_lock

MAX_CHANNEL_BYTES = 262144
FIELDS = {
    "line": ("LINE_CHANNEL_ACCESS_TOKEN", "LINE_USER_ID"),
    "telegram": ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"),
    "email": ("GMAIL_USER", "GMAIL_PASSWORD", "TO_EMAIL"),
}
TEST_TEXT = "機票監控測試通知。收到這封訊息表示此管道可以送達。"


class RecipientChanged(Exception):
    """A queued delivery no longer has a matching destination."""


class ChannelTestCooldown(ValueError):
    """A recent test request prevents another delivery."""


class Channels:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir)
        self.path = self.root / "channels.json"

    def _read(self):
        directory = self.root.lstat()
        if (
            not stat.S_ISDIR(directory.st_mode)
            or directory.st_uid != os.geteuid()
            or directory.st_mode & 0o077
        ):
            raise PermissionError("private monitor directory required")
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise PermissionError("private channel file required")
            data = stream.read(MAX_CHANNEL_BYTES + 1)
            if len(data) > MAX_CHANNEL_BYTES:
                raise ValueError("invalid channel file")
            rows = json.loads(data)
            if not isinstance(rows, dict) or rows.keys() - FIELDS.keys():
                raise ValueError("invalid channel file")
            return rows

    def _write(self, rows):
        data = json.dumps(rows, ensure_ascii=False).encode("utf-8")
        if len(data) > MAX_CHANNEL_BYTES:
            raise ValueError("invalid channel file")
        atomic_write_json(self.path, rows)

    @staticmethod
    def _configured(channel, row):
        if not isinstance(row, dict):
            return False
        values = row.get("values")
        revision = row.get("revision")
        return (
            isinstance(revision, str)
            and re.fullmatch(r"[0-9a-f]{32}", revision) is not None
            and isinstance(values, dict)
            and values.keys() == set(FIELDS[channel])
            and all(type(v) is str for v in values.values())
            and channel_configured(SimpleNamespace(**values), channel)
        )

    def summary(self):
        rows = self._read()
        result = []
        for channel in FIELDS:
            row = rows.get(channel, {})
            ready = self._configured(channel, row)
            status = row.get("test") if ready else None
            result.append(
                dict(
                    channel=channel,
                    configured=ready,
                    enabled=ready and row.get("enabled") is True,
                    test=status
                    if status in ("pending", "sending", "sent", "failed")
                    else None,
                )
            )
        return result

    def enabled_revisions(self):
        rows = self._read()
        enabled = {}
        invalid = False
        for channel, row in rows.items():
            if (
                not self._configured(channel, row)
                or type(row.get("enabled")) is not bool
            ):
                invalid = True
                continue
            if row["enabled"]:
                enabled[channel] = row["revision"]
        if invalid and not enabled:
            raise ValueError("invalid channel configuration")
        return enabled

    def enabled(self):
        try:
            return [item["channel"] for item in self.summary() if item["enabled"]]
        except (OSError, ValueError):
            return []

    def update(self, channel, enabled, values=None):
        """Replace a whole channel's secrets, or toggle without round-tripping secrets."""
        if channel not in FIELDS or type(enabled) is not bool:
            raise ValueError("invalid channel")
        with state_lock(self.path):
            rows = self._read()
            if values is not None:
                if (
                    not isinstance(values, dict)
                    or values.keys() != set(FIELDS[channel])
                    or not all(
                        type(v) is str
                        and v.strip()
                        and len(v) <= 2048
                        and v.isprintable()
                        for v in values.values()
                    )
                ):
                    raise ValueError("invalid notification fields")
                old = rows.get(channel)
                rows[channel] = dict(values=values, revision=uuid4().hex)
                if isinstance(old, dict) and "requested" in old:
                    rows[channel]["requested"] = old["requested"]
            row = rows.get(channel)
            if not self._configured(channel, row):
                raise ValueError("channel is not configured")
            if values is None and row.get("enabled") is not enabled:
                # A disabled channel revokes pending deliveries even if re-enabled.
                row["revision"] = uuid4().hex
            row["enabled"] = enabled
            if not enabled:
                row.pop("test", None)
            self._write(rows)

    def queue_test(self, channel):
        if channel not in FIELDS:
            raise ValueError("invalid channel")
        now = datetime.now(UTC)
        with state_lock(self.path):
            rows = self._read()
            row = rows.get(channel)
            if not self._configured(channel, row) or row.get("enabled") is not True:
                raise ValueError("channel disabled")
            if row.get("test") == "pending":
                return
            if "requested" in row:
                value = row["requested"]
                if not isinstance(value, str):
                    raise ValueError("invalid test timestamp")
                requested = datetime.fromisoformat(value)
                if requested.utcoffset() is None:
                    raise ValueError("invalid test timestamp")
                if now - requested < timedelta(minutes=1):
                    raise ChannelTestCooldown("test cooldown")
            row.update(test="pending", requested=now.isoformat())
            self._write(rows)

    def send_bound(self, channel, text, *, revision):
        row = self._read().get(channel)
        if not self._configured(channel, row) or row["revision"] != revision:
            raise RecipientChanged
        return self.send(channel, text, revision=revision)

    def send(self, channel, text, *, revision=None):
        try:
            row = self._read().get(channel)
            if (
                not self._configured(channel, row)
                or row.get("enabled") is not True
                or (revision is not None and row["revision"] != revision)
            ):
                return False
            cfg = SimpleNamespace(**row["values"])
            result = send_notification(
                lambda: cfg,
                text,
                subject="機票監控",
                send_gate=lambda: self._still_enabled(channel, row),
            )
            return getattr(result, channel) == "sent"
        except Exception:
            return False

    def _still_enabled(self, channel, snapshot):
        current = self._read().get(channel)
        return (
            isinstance(current, dict)
            and current.get("enabled") is True
            and current.get("revision") == snapshot.get("revision")
            and current.get("values") == snapshot.get("values")
        )

    def send_tests(self):
        """Claim before I/O. An interrupted test needs a fresh explicit request."""
        for channel in FIELDS:
            try:
                if self._read().get(channel, {}).get("test") != "pending":
                    continue
                with state_lock(self.path):
                    rows = self._read()
                    row = rows.get(channel, {})
                    if (
                        not self._configured(channel, row)
                        or row.get("enabled") is not True
                        or row.get("test") != "pending"
                    ):
                        continue
                    row["test"] = "sending"
                    self._write(rows)
                ok = self.send(channel, TEST_TEXT, revision=row["revision"])
                with state_lock(self.path):
                    rows = self._read()
                    if rows.get(channel) == row:
                        rows[channel]["test"] = "sent" if ok else "failed"
                        self._write(rows)
            except (OSError, ValueError, KeyError, AttributeError, RecursionError):
                continue

    def warn_failure(self, run, now):
        """The single worker sends operational warnings at most once per six hours."""
        if run["status"] not in ("failed", "config_error") or run["error"] == "budget":
            return
        path = self.root / ".worker-alert.json"
        try:
            with path.open(encoding="utf-8") as stream:
                state = json.load(stream)
            previous = datetime.fromisoformat(state["sent"])
            cooldown = (
                timedelta(minutes=5)
                if state.get("failed") is True
                else timedelta(hours=6)
            )
            if now - previous < cooldown:
                return
        except FileNotFoundError:
            pass
        except (OSError, TypeError, ValueError, KeyError):
            return
        text = (
            f"機票監控執行失敗（{run['id']}）。"
            f"已完成 {run['completed']} / {run['planned']}，請檢查執行紀錄及服務存取權限。"
        )
        channels = self.enabled_revisions()
        if channels:
            # Reserve before sending so a failed write or crash cannot flood recipients.
            atomic_write_json(path, {"sent": now.isoformat()})
            delivered = [
                self.send(channel, text, revision=revision)
                for channel, revision in channels.items()
            ]
            if not any(delivered):
                atomic_write_json(path, {"sent": now.isoformat(), "failed": True})
