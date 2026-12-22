"""Exercise the installed calendar implementation with networking disabled."""

from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests

from backend.calendar import Criteria
from backend.database import migrate
from scripts.live_calendar import capture


def main():
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(dict(status=200, data=dict(
        fromCity=dict(code="SPK"), toCity=dict(code="TPE"),
        lowPriceList=[dict(outboundDate="2027-03-24", inboundDate=None, price=6314)],
    ))).encode()
    response._content_consumed = True
    with TemporaryDirectory() as tmp, patch.object(requests.Session, "request", return_value=response) as send:
        root = Path(tmp)
        migrate(root / "monitor.sqlite3")
        spec = Criteria(origin="SPK", destination="TPE", direct_only=True)
        result, count = capture(root, spec, date(2027, 3, 1))
        assert count == send.call_count == 1
        assert send.call_args.kwargs["json"]["direct"] is True
        assert result.criteria == spec and not result.verified
        assert len(result.days) == 61 and result.days[23].price_minor == 631400
        assert result.days[0].status == "blank"


if __name__ == "__main__":
    main()
