"""Loopback Playwright server and on-demand worker with no third-party I/O."""

from contextlib import nullcontext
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
from backend.store import migrate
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


def main():
    name = UUID(os.environ["WEB_TEST_ID"])
    port = int(sys.argv[1])
    root = Path(gettempdir()) / f"monitor-e2e-{name}-{port}"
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
