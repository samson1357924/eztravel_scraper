"""Loopback Playwright server and on-demand worker with no third-party I/O."""

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
import os
from pathlib import Path
import shutil
import signal
import sys
from tempfile import gettempdir
from uuid import UUID

import uvicorn

from backend.api import create_app
from backend.auth import set_password
from backend.channels import Channels
from backend.contracts import TaskSpec
from backend.store import Store, migrate
from backend.worker import Worker


class TestPrices:
    def fetch(self, spec, day, source, now):
        amount = 3880 + (day.toordinal() * 17 % 23) * 90
        return dict(
            status="price",
            price_minor=(amount + (250 if source == "Ct" else 0)) * 100,
            complete=True,
            verified=True,
            observed_at=now,
            requests=0,
        )


class TestChannels(Channels):
    def send(self, channel, text, *, revision=None, fresh=None):
        return True


def seed_offers(root):
    """One task with legacy, partial and complete results, without provider I/O."""
    store = Store(root / "monitor.sqlite3")
    now = datetime.now(UTC) - timedelta(minutes=5)
    day = now.date() + timedelta(days=30)
    spec = TaskSpec(
        name="方案比較", origin="TPE", destination="KIX", direct_only=True,
        start_date=day, end_date=day, enabled=False, enrich_conditions=True,
    )
    key = store.create_task(spec, now)["id"]
    flight = dict(
        airline="XA", flight_number="XA121",
        departure=f"{day}T09:00:00", arrival=f"{day}T12:30:00",
    )
    cheap = dict(
        source="Ct", price_minor=420000, flight=flight, overseas=True,
        refundable=False, tax_included=True, ticketing_minutes=1440,
        checked_baggage=False, change_fee_minor=123400, change_currency="TWD",
    )
    flex = dict(
        cheap, price_minor=480000, checked_baggage=True, baggage_kg=20,
        baggage=[dict(segment=1, passenger="adult", check_in="20KG",
                      carry_on="1件", combined_kg=7)],
        penalties=[
            dict(kind="service", usage="全程未使用", service_for="change", fee="TWD500"),
            dict(kind="change", usage="全程未使用", passenger="adult",
                 period="起飛前24小時或之前", allowed=True, fee="TWD1234/人"),
            dict(kind="refund", usage="全程未使用", passenger="adult",
                 period="起飛前", allowed=False, restriction="不可退票及退稅"),
        ],
    )
    other = dict(source="EzTravel", price_minor=450000, flight=flight)
    for kind in ("legacy", "partial", "full"):
        now += timedelta(minutes=1)
        rid = store.enqueue(key, now)["id"]
        assert store.claim(now)["id"] == rid
        store.record_price(
            rid, day, "Ct", now, "price", 420000, flight=flight,
            offers=None if kind == "legacy" else [cheap, flex],
        )
        if kind == "partial":
            store.record_price(rid, day, "EzTravel", now, "error", complete=False)
        else:
            store.record_price(
                rid, day, "EzTravel", now, "price", 450000, flight=flight,
                offers=None if kind == "legacy" else [other],
            )
        store.finish(rid, "partial" if kind == "partial" else "succeeded", now, completed=2)
    return key


def main():
    name = UUID(os.environ["WEB_TEST_ID"])
    port = int(sys.argv[1])
    root = Path(gettempdir()) / f"monitor-e2e-{name}-{port}"
    if sys.argv[2:] == ["offers"]:
        print(seed_offers(root))
        return
    if sys.argv[2:] == ["tick"]:
        Worker(
            root,
            provider_factory=lambda *args, **kwargs: nullcontext(TestPrices()),
            channels=TestChannels(root),
        ).serve(once=True)
        return

    root.mkdir(mode=0o700)
    try:
        migrate(root / "monitor.sqlite3")
        set_password(root, os.environ["WEB_TEST_PASSWORD"])
        app = create_app(root, dist=Path("frontend/dist").resolve())
        # Uvicorn replays SIGTERM after graceful shutdown. Return through
        # finally so a successful browser run leaves no temporary database.
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        uvicorn.run(app, host="127.0.0.1", port=port, access_log=False)
    finally:
        shutil.rmtree(root)


if __name__ == "__main__":
    main()
