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
from state_util import _object_pairs_no_duplicates, atomic_write_json, state_lock

MAX_CHANNEL_BYTES = 262144
FIELDS = {
    "line": ("LINE_CHANNEL_ACCESS_TOKEN", "LINE_USER_ID"),
    "telegram": ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"),
    "email": ("GMAIL_USER", "GMAIL_PASSWORD", "TO_EMAIL"),
}
TEST_TEXT = "機票監控測試通知。收到這封訊息表示此管道可以送達。"


class RecipientChanged(Exception):
    """A queued delivery no longer has a matching destination."""


class ConfigUnavailable(Exception):
    """The worker could not verify a recipient before attempting delivery."""


def _revision(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


class ChannelTestCooldown(ValueError):
    """A recent test request prevents another delivery."""


class Channels:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir)
        self.path = self.root / "channels.json"
        self.marker = self.root / "channels.json.configured"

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
                or info.st_nlink != 1
                or info.st_uid != os.geteuid()
                or info.st_mode & 0o077
            ):
                raise PermissionError("private channel file required")
            data = stream.read(MAX_CHANNEL_BYTES + 1)
            if len(data) > MAX_CHANNEL_BYTES:
                raise ValueError("invalid channel file")
            try:
                rows = json.loads(data.decode("utf-8"), object_pairs_hook=_object_pairs_no_duplicates)
            except (ValueError, RecursionError):
                raise ValueError("invalid channel file") from None
            if not isinstance(rows, dict) or rows.keys() - FIELDS.keys():
                raise ValueError("invalid channel file")
            return rows

    def _write(self, rows):
        data = json.dumps(rows, ensure_ascii=False).encode("utf-8")
        if len(data) > MAX_CHANNEL_BYTES:
            raise ValueError("invalid channel file")
        atomic_write_json(self.path, rows)
        self._mark_configured()

    def _mark_configured(self):
        # Distinguish a missing settings file from a fresh installation.
        if not self.marker.exists():
            self.marker.touch(mode=0o600, exist_ok=False)

    def _upgrade(self, rows):
        """Called under state_lock. Never bind an already queued test or delivery."""
        changed = False
        for channel, row in rows.items():
            if (
                isinstance(row, dict)
                and "revision" not in row
                and type(row.get("enabled")) is bool
                and self._valid_values(channel, row.get("values"))
            ):
                row["revision"] = uuid4().hex
                row.pop("test", None)
                changed = True
        if changed:
            self._write(rows)

    @staticmethod
    def _valid_values(channel, values):
        return (
            isinstance(values, dict)
            and values.keys() == set(FIELDS[channel])
            and all(
                type(v) is str and len(v) <= 2048 and v.isprintable()
                for v in values.values()
            )
            and channel_configured(SimpleNamespace(**values), channel)
        )

    def _configured(self, channel, row):
        return (
            isinstance(row, dict)
            and _revision(row.get("revision"))
            and self._valid_values(channel, row.get("values"))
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

    def enabled_revisions(self, *, warnings=False):
        rows = self._read()
        if not rows and self.marker.exists():
            raise ConfigUnavailable
        if rows:
            with state_lock(self.path):
                rows = self._read()
                if not rows:
                    raise ConfigUnavailable
                self._upgrade(rows)
                self._mark_configured()
        enabled = {}
        for channel, row in rows.items():
            if isinstance(row, dict) and row.get("enabled") is False:
                continue
            if warnings and not self._configured(channel, row):
                continue
            if (
                not isinstance(row, dict)
                or row.get("enabled") is not True
                or not _revision(row.get("revision"))
            ):
                if warnings:
                    continue
                raise ConfigUnavailable
            # A temporarily broken channel with a known revision gets its own
            # pending delivery. Healthy destinations need not wait for repairs.
            enabled[channel] = row["revision"]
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
            self._upgrade(rows)
            if values is not None:
                if not self._valid_values(channel, values):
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
            self._upgrade(rows)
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

    def _recipient(self, channel, revision):
        try:
            row = self._read().get(channel)
        except (OSError, ValueError, RecursionError):
            raise ConfigUnavailable from None
        if not isinstance(row, dict):
            raise ConfigUnavailable
        if row.get("enabled") is False or (
            revision is not None
            and _revision(row.get("revision"))
            and row["revision"] != revision
        ):
            raise RecipientChanged
        if row.get("enabled") is not True or not self._configured(channel, row):
            raise ConfigUnavailable
        return row

    def send_bound(self, channel, text, *, revision):
        if not _revision(revision):
            raise RecipientChanged
        self._recipient(channel, revision)
        return self.send(channel, text, revision=revision)

    def send(self, channel, text, *, revision=None):
        blocked = None

        def gate():
            # notification_util intentionally converts gate exceptions to provider
            # failures. Preserve a local pre-send failure for the durable outbox.
            nonlocal blocked
            try:
                current = self._recipient(channel, row["revision"])
                if current["values"] != row["values"]:
                    raise RecipientChanged
            except (ConfigUnavailable, RecipientChanged) as exc:
                blocked = exc
                return False
            return True

        try:
            row = self._recipient(channel, revision)
            cfg = SimpleNamespace(**row["values"])
            result = send_notification(
                lambda: cfg, text, subject="機票監控", send_gate=gate
            )
            if blocked:
                raise blocked
            return getattr(result, channel) == "sent"
        except (ConfigUnavailable, RecipientChanged):
            if revision is not None:
                raise
            return False
        except Exception:
            return False

    def _send_once(self, channel, text, revision):
        try:
            return self.send(channel, text, revision=revision)
        except (ConfigUnavailable, RecipientChanged):
            return False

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
                ok = self._send_once(channel, TEST_TEXT, row["revision"])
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
        channels = self.enabled_revisions(warnings=True)
        if channels:
            # Reserve before sending so a failed write or crash cannot flood recipients.
            atomic_write_json(path, {"sent": now.isoformat()})
            delivered = [
                self._send_once(channel, text, revision)
                for channel, revision in channels.items()
            ]
            if not any(delivered):
                failure = {"sent": now.isoformat(), "failed": True}
                try:
                    atomic_write_json(path, failure)
                except OSError:
                    # One retry. A persistent error leaves the conservative reservation.
                    atomic_write_json(path, failure)
