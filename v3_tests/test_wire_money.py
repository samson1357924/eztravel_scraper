"""SQLite integer amounts must survive JSON decoding in JavaScript."""

import json

from backend.auth import set_password
from backend.cli import main
from backend.database import migrate
from v3_tests.test_api import API, DAY, NOW, PASSWORD, browser, login


def test_precise_money_for_history_calendar_and_events(tmp_path, capsys):
    migrate(tmp_path / "monitor.sqlite3")
    set_password(tmp_path, PASSWORD)
    with browser(tmp_path) as client:
        login(client)
        store = client.app.state.monitor
        for value, expected in (
            (2**53 - 1, 2**53 - 1),
            (2**53, "9007199254740992"),
            (2**63 - 1, "9223372036854775807"),
        ):
            spec = dict(
                name="precision",
                origin="TPE",
                destination="KIX",
                start_date=DAY,
                end_date=DAY,
            )
            task_id = client.post(API + "/tasks", json=spec).json()["id"]
            path = f"{API}/tasks/{task_id}"
            rid = store.enqueue(task_id, NOW)["id"]
            store.claim(NOW)
            row = store.record_price(rid, NOW.date(), "Ct", NOW, "price", value)
            store.record_price(rid, NOW.date(), "EzTravel", NOW, "sold_out")
            store.finish(rid, "succeeded", NOW, completed=2)
            store.queue_event(
                row["id"], ["history_low"], ["line"], NOW, baseline_minor=value
            )
            assert store.list_prices(task_id, source="Ct")[0]["price_minor"] == value

            priced, sold_out = client.get(
                path + f"/calendar?start={DAY}&end={DAY}"
            ).json()
            assert priced["price_minor"] == priced["low_minor"] == expected
            assert "comparison_eligible" not in priced and "run_status" not in priced
            assert sold_out["price_minor"] is sold_out["low_minor"] is None
            (history,) = client.get(path + "/prices?source=Ct").json()
            assert history["price_minor"] == expected
            assert (
                history["run_status"] == "succeeded" and history["comparison_eligible"]
            )
            (empty,) = client.get(path + "/prices?source=EzTravel").json()
            assert empty["price_minor"] is None
            (point,) = client.get(path + f"/price-trend?departure_date={DAY}").json()
            assert point == history
            (event,) = client.get(API + f"/events?task_id={task_id}").json()
            payload = event["payload"]
            assert payload["price_minor"] == payload["baseline_minor"] == expected
            capsys.readouterr()
            assert (
                main(["--data-dir", str(tmp_path), "events", "--task-id", task_id]) == 0
            )
            assert json.loads(capsys.readouterr().out)[0]["payload"] == payload
