"""Write-only local notification settings and worker-owned test delivery."""

from datetime import UTC, datetime, timedelta
import hmac
import json
import os
import re
from pathlib import Path
from secrets import token_hex
import stat
import sys
import time
from types import SimpleNamespace

from notification_util import channel_configured, send_notification
from state_util import (
    _object_pairs_no_duplicates,
    _read_dict_strict,
    atomic_write_json,
    state_lock,
)

from .observations import _bound

MAX_CHANNEL_BYTES = 262144
FIELDS = {
    "line": ("LINE_CHANNEL_ACCESS_TOKEN", "LINE_USER_ID"),
    "telegram": ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"),
    "email": ("GMAIL_USER", "GMAIL_PASSWORD", "TO_EMAIL"),
}
TEST_TEXT = "機票監控測試通知。收到這封訊息表示此管道可以送達。"


class AlertExpired(Exception):
    """The price is no longer current at the final send gate."""


class RecipientChanged(Exception):
    """A queued delivery no longer has a matching destination."""


class ConfigUnavailable(Exception):
    """The worker could not verify a recipient before attempting delivery."""


def _legacy_revision(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def recognized_revision(value):
    """Recognize saved recipient IDs, without authorizing delivery."""
    return _bound(value) or _legacy_revision(value)


def _binding(channel, row):
    # Only the tag leaves the private file. Older revisions were copied into
    # SQLite, so they must never serve as keys for new deliveries.
    data = json.dumps([channel, row["values"]], sort_keys=True, separators=(",", ":"))
    tag = hmac.digest(bytes.fromhex(row["revision"]), data.encode(), "sha256")
    return "v1:" + tag.hex()


def _rotate(channel, row):
    # A 32-byte key cannot be mistaken for an old 16-byte public revision.
    row["revision"] = token_hex(32)
    row["binding"] = _binding(channel, row)
    row.pop("test", None)
    row.pop("test_binding", None)


class ChannelTestCooldown(ValueError):
    """A recent test request prevents another delivery."""


class Channels:
    def __init__(self, data_dir: Path):
        self.root = Path(data_dir)
        self.path = self.root / "channels.json"
        self.marker = self.root / "channels.json.configured"
        self._warning_state_logged = {}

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
                rows = json.loads(
                    data.decode("utf-8"), object_pairs_hook=_object_pairs_no_duplicates
                )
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

    def _legacy(self, channel, row):
        return (
            isinstance(row, dict)
            and "binding" not in row
            and ("revision" not in row or _legacy_revision(row["revision"]))
            and type(row.get("enabled")) is bool
            and self._valid_values(channel, row.get("values"))
        )

    def _upgrade(self, rows):
        """Called under state_lock. Never bind an already queued test or delivery."""
        changed = False
        for channel, row in rows.items():
            if self._legacy(channel, row):
                _rotate(channel, row)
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

    def _current_binding(self, channel, row):
        if (
            isinstance(row, dict)
            and isinstance(row.get("revision"), str)
            and re.fullmatch(r"[0-9a-f]{64}", row["revision"])
            and _bound(row.get("binding"))
            and self._valid_values(channel, row.get("values"))
        ):
            return _binding(channel, row)
        return None

    def _configured(self, channel, row):
        current = self._current_binding(channel, row)
        return current is not None and hmac.compare_digest(row["binding"], current)

    def summary(self):
        rows = self._read()
        result = []
        for channel in FIELDS:
            row = rows.get(channel, {})
            bound = self._configured(channel, row)
            ready = bound or self._legacy(channel, row)
            status = row.get("test") if bound else None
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

    def enabled_revisions(self, *, warnings=False, only=None):
        """Enabled channel bindings, optionally restricted to one channel.

        ``only`` skips row-level eligibility validation for unrelated rows
        during prechecks, so idle polls do not fail with ``ConfigUnavailable``
        due to damage in another row. Whole-file validation (``_read()``) and
        legacy upgrades (``_upgrade()``) still run before filtering, and the
        delivery path still validates every non-disabled row (so due reports can
        still be deferred by damage to another row).
        """
        if only is not None and (type(only) is not str or only not in FIELDS):
            raise ValueError("invalid channel")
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
            if only is not None and channel != only:
                continue
            if isinstance(row, dict) and row.get("enabled") is False:
                continue
            if warnings and not self._configured(channel, row):
                continue
            if (
                not isinstance(row, dict)
                or row.get("enabled") is not True
                or not _bound(row.get("binding"))
            ):
                if warnings:
                    continue
                raise ConfigUnavailable
            # A temporarily broken channel with a known revision gets its own
            # pending delivery. Healthy destinations need not wait for repairs.
            enabled[channel] = row["binding"]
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
                rows[channel] = dict(values=values)
                _rotate(channel, rows[channel])
                if isinstance(old, dict) and "requested" in old:
                    rows[channel]["requested"] = old["requested"]
            row = rows.get(channel)
            if not self._configured(channel, row):
                raise ValueError("channel is not configured")
            if values is None and row.get("enabled") is not enabled:
                # A disabled channel revokes pending deliveries even if re-enabled.
                _rotate(channel, row)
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
            if (
                row.get("test") == "pending"
                and row.get("test_binding") == row["binding"]
            ):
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
            row.update(
                test="pending", test_binding=row["binding"], requested=now.isoformat()
            )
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
            and _bound(row.get("binding"))
            and row["binding"] != revision
        ):
            raise RecipientChanged
        current = self._current_binding(channel, row)
        if row.get("enabled") is not True or current is None:
            raise ConfigUnavailable
        if not hmac.compare_digest(row["binding"], current):
            raise RecipientChanged
        return row

    def check_recipient(self, channel, revision):
        """Preflight a bound delivery without disclosing credentials or sending."""
        if not _bound(revision):
            raise RecipientChanged
        self._recipient(channel, revision)

    def send_bound(self, channel, text, *, revision, fresh=None, rich=None):
        self.check_recipient(channel, revision)
        return self.send(channel, text, revision=revision, fresh=fresh, rich=rich)

    def send(self, channel, text, *, revision=None, fresh=None, rich=None):
        gate_error = None

        def gate():
            # notification_util intentionally converts gate exceptions to provider
            # failures. Preserve a local pre-send failure for the durable outbox.
            nonlocal gate_error
            try:
                self._recipient(channel, row["binding"])
                if fresh:
                    try:
                        ok = fresh()
                    except (ConfigUnavailable, RecipientChanged, AlertExpired):
                        raise
                    except Exception as exc:
                        raise ConfigUnavailable("freshness check failed") from exc
                    if not ok:
                        raise AlertExpired
            except (ConfigUnavailable, RecipientChanged, AlertExpired) as exc:
                gate_error = exc
                return False
            return True

        try:
            row = self._recipient(channel, revision)
            cfg = SimpleNamespace(**row["values"])
            result = send_notification(
                lambda: cfg, text, subject="機票監控", send_gate=gate, rich=rich
            )
            if gate_error is not None:
                raise gate_error
            return getattr(result, channel) == "sent"
        except (ConfigUnavailable, RecipientChanged, AlertExpired):
            if revision is not None:
                raise
            return False
        except Exception:
            if gate_error is not None and revision is not None:
                raise gate_error from None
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
                    self._upgrade(rows)
                    row = rows.get(channel, {})
                    if row.get("test") != "pending":
                        continue
                    binding = row.pop("test_binding", None)
                    if (
                        not self._configured(channel, row)
                        or row.get("enabled") is not True
                        or binding != row["binding"]
                    ):
                        row["test"] = "failed"
                        self._write(rows)
                        continue
                    row["test"] = "sending"
                    self._write(rows)
                ok = self._send_once(channel, TEST_TEXT, binding)
                with state_lock(self.path):
                    rows = self._read()
                    if rows.get(channel) == row:
                        rows[channel]["test"] = "sent" if ok else "failed"
                        self._write(rows)
            except (OSError, ValueError, KeyError, AttributeError, RecursionError):
                continue

    def _warn_unknown(self, now):
        handled, recipient = self.reserve_operational(now, "unknown")
        if recipient:
            self.send_operational("unknown", recipient, now)
        return handled

    def reserve_operational(self, now, kind):
        """Return (handled, recipient to notify after releasing caller locks)."""
        # Missing or damaged evidence can prevent any scheduled run from
        # existing. Keep a separate throttle so it cannot mask a known denial.
        path = self.root / f".stop-telegram.json.{kind}"
        with state_lock(path):
            try:
                previous = _read_dict_strict(path, max_bytes=4096)
                if now - datetime.fromisoformat(previous["sent"]) < timedelta(hours=6):
                    return True, None
            except FileNotFoundError:
                pass
            recipient = self.enabled_revisions(warnings=True).get("telegram")
            if not recipient:
                return False, None
            atomic_write_json(path, {"sent": now.isoformat()}, require_dir_sync=True)
        return True, recipient

    def send_operational(self, kind, recipient, detected=None):
        text = {
            "unknown": "無法驗證共用停查狀態，已暫停連線查價排程。請檢查狀態檔及時鐘。",
            "orphan": "連線查價保護仍在，但查詢程序已未持鎖。已暫停連線查價排程，請人工檢查。",
        }[kind]
        text += f"偵測時間 {(detected or datetime.now(UTC)).isoformat()}。通知可能延遲，目前狀態請以管理頁為準。"
        if not self._send_once("telegram", text, recipient):
            print(json.dumps({"event": "stop_telegram_failed", "kind": kind}), file=sys.stderr)

    @staticmethod
    def _stop_identity(status):
        # Old writers have no incident ID. Never use file metadata, which
        # changes when notification bookkeeping is saved.
        return status.incident_id or "|".join((
            status.reason or "unknown",
            status.issued.isoformat() if status.issued else "",
            status.until.isoformat() if status.until else "",
        ))

    @staticmethod
    def _read_reservation(path):
        state = _read_dict_strict(path, max_bytes=4096)
        # General alerts may predate incident tracking or concern unrelated
        # runs. Never overwrite a present but damaged incident field.
        if path.name.startswith(".stop-") or "incident" in state:
            if not isinstance(state.get("incident"), str) or not state["incident"].strip():
                raise ValueError("invalid stop reservation")
        return state

    def _reserved(self, incident):
        # A general failure/partial alert can take over if both dedicated
        # reservation files fail. Honour its claim even after storage recovers.
        for name in (".stop-telegram.json", ".stop-telegram.json.fallback",
                     ".worker-alert.json", ".worker-partial-alert.json"):
            try:
                previous = self._read_reservation(self.root / name)
            except FileNotFoundError:
                continue
            if previous.get("incident") == incident:
                return True
        return False

    def warn_stop(self, status):
        """Return true only for an incident covered by a notification reservation."""
        from .stops import current

        if status.release_pending:
            return False
        if status.kind == "unknown" or status.incident_unknown:
            return self._warn_unknown(status.now)
        if status.kind not in ("blocked", "cooldown") or not status.revision:
            return False
        path = self.root / ".stop-telegram.json"
        fallback = self.root / ".stop-telegram.json.fallback"
        incident = self._stop_identity(status)
        with state_lock(path):
            if self._reserved(incident):
                return True
            recipient = self.enabled_revisions(warnings=True).get("telegram")
            latest = current(self.root)
            if not recipient or latest.kind != status.kind or self._stop_identity(latest) != incident:
                return False
            for reservation in (path, fallback):
                try:
                    atomic_write_json(reservation, {"incident": incident}, require_dir_sync=True)
                    break
                except OSError:
                    # An fsync error may follow publication. Respect even an
                    # uncertain reservation before trying the alternate file.
                    try:
                        persisted = _read_dict_strict(reservation, max_bytes=4096)
                    except FileNotFoundError:
                        continue
                    except (OSError, ValueError, TypeError):
                        return True
                    if persisted.get("incident") == incident:
                        return True
            else:
                return False
        reason = (status.reason or "原因未記錄").replace("http_", "HTTP ")
        if status.reason == "access_page":
            reason = "網站回傳存取驗證頁"
        text = f"機票監控曾暫停連線查價（{reason}）。"
        if status.issued and status.incident_id:
            text += f"事件時間 {status.issued.isoformat()}。"
        else:
            text += f"偵測時間 {status.now.isoformat()}。"
        if status.source:
            text += f"查詢來源 {status.source}。"
        if status.until and (status.kind == "cooldown" or status.wait_verified):
            text += f"等待期限 {status.until.isoformat()}。"
        text += "通知可能延遲，目前狀態請以管理頁為準。"
        text += "若仍停查，請確認存取許可，等待期滿後再人工處理。" if status.kind == "blocked" else "冷卻期間略過排程。"
        if not self._send_once("telegram", text, recipient):
            print(json.dumps({"event": "stop_telegram_failed"}), file=sys.stderr)
        return True

    def warn_failure(self, run, now, *, stop_covered=False):
        """The single worker sends operational warnings at most once per six hours."""
        if run["status"] not in ("failed", "config_error") or run["error"] == "budget":
            return
        self._warn(run, now, ".worker-alert.json", "執行失敗", stop_covered=stop_covered)

    def warn_partial(self, run, now, threshold, *, stop_covered=False):
        if run["status"] != "partial" or run["error"] in ("budget", "config"):
            return
        self._warn(
            run, now, ".worker-partial-alert.json", f"連續至少 {threshold} 輪部分完成",
            stop_covered=stop_covered,
        )

    def _warn(self, run, now, filename, reason, *, stop_covered=False):
        path = self.root / filename
        cooling = False
        state = {}
        try:
            state = self._read_reservation(path)
            previous = datetime.fromisoformat(state["sent"])
            cooldown = (
                timedelta(minutes=5)
                if state.get("failed") is True
                else timedelta(hours=6)
            )
            cooling = now - previous < cooldown
        except FileNotFoundError:
            self._warning_state_logged.pop(filename, None)
        except (OSError, TypeError, ValueError, KeyError):
            now_mono = time.monotonic()
            last = self._warning_state_logged.get(filename)
            if last is None or now_mono - last >= 300:
                self._warning_state_logged[filename] = now_mono
                kind = "partial" if filename == ".worker-partial-alert.json" else "failure"
                try:
                    print(json.dumps({"time": datetime.now(UTC).isoformat(),
                                      "event": "warning_state_invalid", "kind": kind}),
                          file=sys.stderr, flush=True)
                except (OSError, ValueError):
                    pass
            return
        else:
            self._warning_state_logged.pop(filename, None)
        if cooling:
            return
        text = (
            f"機票監控{reason}（{run['id']}）。"
            f"已完成 {run['completed']} / {run['planned']}，請檢查執行紀錄及服務存取權限。"
        )
        channels = self.enabled_revisions(warnings=True)
        carries_stop = False
        claim = {"sent": now.isoformat()}
        if isinstance(state.get("incident"), str):
            claim["incident"] = state["incident"]
        if run.get("error") == "rate_limited" and "telegram" in channels:
            from .stops import current

            status = current(self.root)
            incident = self._stop_identity(status) if status.kind in ("blocked", "cooldown") else None
            try:
                reserved = stop_covered or status.incident_unknown or (incident and self._reserved(incident))
            except (OSError, ValueError):
                # An unreadable Telegram claim must not suppress other channels.
                reserved = True
            if reserved:
                channels.pop("telegram", None)
            elif incident:
                claim["incident"] = incident
                carries_stop = True
        if channels:
            # Reserve before sending so a failed write or crash cannot flood recipients.
            def reserve(data):
                if "incident" in data:
                    atomic_write_json(path, data, require_dir_sync=True)
                else:
                    atomic_write_json(path, data)

            try:
                reserve(claim)
            except OSError:
                if "incident" not in claim:
                    raise
                # Publication may have succeeded. Leave any visible claim intact.
                print(json.dumps({"event": "stop_reservation_failed"}), file=sys.stderr)
                return
            delivered = {
                channel: self._send_once(channel, text, revision)
                for channel, revision in channels.items()
            }
            if carries_stop and not delivered["telegram"]:
                print(json.dumps({"event": "stop_telegram_failed"}), file=sys.stderr)
            if not any(delivered.values()):
                failure = dict(claim, failed=True)
                try:
                    reserve(failure)
                except OSError:
                    # One retry. A persistent error leaves the conservative reservation.
                    reserve(failure)
