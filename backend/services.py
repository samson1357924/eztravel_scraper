"""Application queries shared by local adapters. No scheduler or provider imports."""

from datetime import UTC, datetime
from pathlib import Path
import stat

import cli_policy
import request_ledger
import state_util

from .channels import Channels, ChannelTestCooldown, ConfigUnavailable
from .history import calendar_rows
from .store import Conflict, NotFound, Store

__all__ = ["ChannelTestCooldown", "Conflict", "MonitorService", "NotFound"]


def _request_status(data_dir: Path, now: datetime):
    try:
        used = request_ledger.read_used(data_dir / request_ledger.LEDGER_FILENAME)
    except (OSError, request_ledger.UnverifiableClockRollbackError):
        used = None
    blocked = used is None or used >= request_ledger.DAILY_REQUEST_BUDGET
    in_flight = False
    until = None
    state_path = data_dir / ".scraper_state.json"
    try:
        if not stat.S_ISREG(state_path.lstat().st_mode):
            raise ValueError("invalid state file")
        state = state_util._read_dict_strict(state_path)
        in_flight = state.get("request_blocked") == "detail_in_flight"
        blocked |= "request_blocked" in state
        blocked |= cli_policy._active_cooldown_state_unverifiable(state, now.timestamp())
        for key in ("rate_limit_issued_at", "rate_limit_until"):
            value = state.get(key, 0)
            if type(value) not in (float, int):
                raise ValueError("invalid cooldown")
            if value > now.timestamp():
                blocked = True
                if key == "rate_limit_until":
                    until = datetime.fromtimestamp(value, UTC)
    except FileNotFoundError:
        pass
    except (ValueError, OSError, OverflowError):
        blocked = True
    return {
        "daily_limit": request_ledger.DAILY_REQUEST_BUDGET,
        "daily_used": used,
        "blocked": blocked,
        "detail_in_flight": in_flight,
        "cooldown_until": until,
    }


class MonitorService(Store):
    """Extend the existing queue service with read models for the operator."""

    def __init__(self, data_dir: Path):
        super().__init__(data_dir / "monitor.sqlite3")
        self.channels = Channels(data_dir)

    def health(self):
        return super().health() | _request_status(self.path.parent, datetime.now(UTC))

    def channel_summary(self):
        return self.channels.summary()

    def configure_channel(self, channel, enabled, values):
        self.channels.update(channel, enabled, values)

    def queue_channel_test(self, channel):
        self.channels.queue_test(channel)

    def request_recovery(self, delivery_id):
        try:
            revisions = self.channels.enabled_revisions(warnings=True)
        except (ConfigUnavailable, OSError, ValueError, RecursionError):
            raise Conflict("cannot verify recipients") from None
        return self.recover_delivery(delivery_id, datetime.now(UTC), revisions)

    def calendar(self, task_id, start, end, *, version=None):
        self.get_task(task_id, version=version)
        rows = calendar_rows(self, task_id, start, end)
        if version is not None:
            self.get_task(task_id, version=version)
        return rows

    def prices(self, task_id, start, end, source, limit, offset, *, version=None):
        spec = self.get_task(task_id, version=version)["spec"]
        rows = self.list_prices(
            task_id,
            start,
            end,
            origin=spec["origin"],
            destination=spec["destination"],
            mode=spec["mode"],
            allowed_sources=spec["sources"],
            source=source,
            limit=limit,
            offset=offset,
        )
        if version is not None:
            self.get_task(task_id, version=version)
        return rows
