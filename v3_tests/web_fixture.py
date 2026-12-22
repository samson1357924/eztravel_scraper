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
    def send(self, channel, text, *, revision=None, fresh=None, rich=None):
        return True


def seed_offers(root, *, manual=False, conflict=False):
    """One task with legacy, partial and complete results, without provider I/O."""
    store = Store(root / "monitor.sqlite3")
    now = datetime.now(UTC) - timedelta(minutes=5)
    day = now.date() + timedelta(days=30)
    spec = TaskSpec(
        name="方案比較", origin="TPE", destination="KIX", direct_only=True,
        start_date=day, end_date=day, enabled=False, enrich_conditions=not manual,
        enrichment="manual" if manual else None,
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
    if conflict:
        from backend.conditions import merge_conditions

        cheap.pop("checked_baggage")
        cheap = merge_conditions(cheap, {
            "baggageTag": "無免費託運行李",
            "baggageFormats": [
                dict(segmentNo=1, passengerType="成人", checkIn={"text": "20KG"}, carryOn={"text": "7KG"}),
                dict(segmentNo=1, passengerType="兒童", checkIn={"text": "10KG"}),
            ],
        }, None, penalties_status="unavailable")
        assert cheap["baggage_evidence"] == "conflict"
    for kind in (("full",) if conflict else ("legacy", "partial", "full")):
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


def seed_scopes(root, *, mixed=False, incomplete=False, source="Ct"):
    """Include the same connection in two rankings and optionally switch scope."""
    store = Store(root / "monitor.sqlite3")
    now = datetime.now(UTC) - timedelta(minutes=5)
    day = now.date() + timedelta(days=30)
    tomorrow = day + timedelta(days=1)
    spec = TaskSpec(
        name="航程範圍", origin="BKI", destination="TPE", start_date=day, end_date=day,
        enabled=False, direct_only=True, retain_connecting=True, sources=(source,),
    )
    key = store.create_task(spec, now)["id"]
    rid = store.enqueue(key, now)["id"]
    assert store.claim(now)["id"] == rid

    def leg(origin, dest, flight, departure, arrival, **extra):
        return dict(
            departure_city=origin, departure_airport=origin, arrival_city=dest, arrival_airport=dest,
            airline="XA", flight_number=flight, departure=departure, arrival=arrival, stop_count=0, **extra,
        )

    def fare(amount, kind, *legs):
        return dict(price_minor=amount, source=source, itinerary=dict(kind=kind, legs=list(legs)))

    direct = fare(408200, "direct", leg("BKI", "TPE", "XA101", f"{day}T12:00:00", f"{day}T15:00:00"))
    connecting = fare(
        383400, "connecting",
        leg("BKI", "KUL", "XA201", f"{day}T20:00:00", f"{day}T23:00:00"),
        leg("KUL", "TPE", "XA202", f"{tomorrow}T01:30:00", f"{tomorrow}T06:00:00", transfer_minutes=150),
    )

    def projection(first, *rest):
        return dict(status="price", price_minor=first["price_minor"], complete=True, offers=[first, *rest])

    if incomplete:
        direct["itinerary"]["legs"][0]["arrival_airport"] = "TSA"
        good = dict(routes=1, offers=1, affected_routes=0, affected_offers=0, issues={})
        bad = dict(routes=1, offers=2, affected_routes=1, affected_offers=1, issues={"currency": 1})
        evidence = dict(direct=bad, connecting=good, all=dict(bad, routes=2, offers=3))
        store.record_price(
            rid, day, source, now, **dict(projection(direct), complete=False),
            diagnostic=dict(cached=False, http_status=200, reason="invalid_response", coverage=evidence),
            other_scopes={
                "all": dict(projection(connecting, direct), complete=False),
                "connecting": projection(connecting),
            },
        )
        store.finish(rid, "partial", now, completed=1, requests=1)
        store.evaluation_complete(rid)
        return key

    store.record_price(
        rid, day, source, now, **projection(direct), diagnostic=dict(cached=False),
        other_scopes={"all": projection(connecting, direct), "connecting": projection(connecting)},
    )
    store.finish(rid, "succeeded", now, completed=1, requests=1)
    store.evaluation_complete(rid)
    if mixed:
        later = now + timedelta(minutes=1)
        store.update_task(key, spec.model_copy(update={"direct_only": False}), 1, later)
        rid = store.enqueue(key, later)["id"]
        assert store.claim(later)["id"] == rid
        store.record_price(
            rid, day, source, later, **projection(connecting, direct), diagnostic=dict(cached=False),
            other_scopes={"direct": projection(direct), "connecting": projection(connecting)},
        )
        store.finish(rid, "succeeded", later, completed=1, requests=1)
        store.evaluation_complete(rid)
    return key


def seed_diagnostics(root):
    """Keep global stops separate from source failures and shared cache hits."""
    store = Store(root / "monitor.sqlite3")
    now = datetime.now(UTC) - timedelta(minutes=21)
    day = now.date() + timedelta(days=30)
    key = store.create_task(TaskSpec(
        name="來源診斷", retry_timeouts=True, origin="TPE", destination="KIX", enabled=False,
        start_date=day, end_date=day, sources=("EzTravel", "Ct"),
    ), now)["id"]

    def begin(at):
        rid = store.enqueue(key, at)["id"]
        assert store.claim(at)["id"] == rid
        return rid

    store.finish(begin(now), "failed", now, error="rate_limited", completed=0, requests=1)
    for attempts in (1, 0):
        now += timedelta(seconds=10)
        store.finish(
            begin(now), "failed", now, error="rate_limited", completed=0, requests=attempts,
            stop_origin="response" if attempts else "local_guard",
            stop_detail="http_403", stop_source="EzTravel" if attempts else None,
        )
    now += timedelta(minutes=1)
    rid = begin(now)
    store.record_price(rid, day, "EzTravel", now, "sold_out")
    store.record_price(rid, day, "Ct", now, "error", complete=False)
    store.finish(rid, "partial", now, completed=2, requests=2)

    now += timedelta(minutes=16)
    rid = begin(now)
    # EzTravel timed out first. Its only retry returned HTTP 502, reused on the next run.
    http = dict(reason="http_error", retry_count=1, http_status=502, duration_ms=215,
                cache_expires_at=(now + timedelta(minutes=15)).isoformat())
    store.record_price(rid, day, "EzTravel", now, "error", complete=False,
                       diagnostic=dict(http, cached=False))
    store.record_price(
        rid, day, "Ct", now, "error", complete=False,
        diagnostic=dict(cached=False, reason="read_timeout", duration_ms=30000,
                        cache_expires_at=(now + timedelta(seconds=60)).isoformat()),
    )
    store.finish(rid, "failed", now, completed=2, requests=3)

    later = now + timedelta(minutes=1)
    rid = begin(later)
    store.record_price(rid, day, "EzTravel", now, "error", complete=False,
                       diagnostic=dict(http, cached=True))
    store.record_price(
        rid, day, "Ct", later, "price", 512300,
        diagnostic=dict(cached=False, http_status=200, duration_ms=820, retry_count=1),
    )
    store.finish(rid, "partial", later, completed=2, requests=2)
    return key


def seed_explorer(root, *, summary_only=False):
    """Large deterministic TPE/KIX catalog for the offline fare explorer."""
    store = Store(root / "monitor.sqlite3")
    now = datetime.now(UTC) - timedelta(minutes=5)
    day = now.date() + timedelta(days=30)
    spec = TaskSpec(
        name="航班探索器", origin="TPE", destination="KIX", direct_only=True,
        start_date=day, end_date=day, enabled=False, sources=("Ct", "EzTravel"),
    )
    key = store.create_task(spec, now)["id"]
    rid = store.enqueue(key, now)["id"]
    assert store.claim(now)["id"] == rid
    offers = {"Ct": [], "EzTravel": []}
    for i in range(52):
        origin = "TSA" if i % 3 == 0 else "TPE"
        flight = dict(
            departure_city="TPE", departure_airport=origin,
            arrival_city="KIX", arrival_airport="KIX", airline="XA",
            flight_number=f"XA{i + 101}",
            departure=f"{day}T{6 + i % 12:02}:00:00",
            arrival=f"{day}T{9 + i % 12:02}:30:00", stop_count=0,
        )
        itinerary = dict(kind="direct", legs=[flight])
        # Two source fares for each journey, plus a second price from Ct.
        baggage = (True, False, None)[i % 3]
        common = dict(itinerary=itinerary, checked_baggage=baggage)
        base = 720000 + i * 11300
        offers["Ct"].append(dict(source="Ct", price_minor=base, **common))
        offers["Ct"].append(dict(source="Ct", price_minor=base + 4500, **common))
        offers["EzTravel"].append(dict(source="EzTravel", price_minor=base + 2500, **common))
    for source in ("Ct", "EzTravel"):
        items = offers[source]
        store.record_price(
            rid, day, source, now, "price", min(item["price_minor"] for item in items),
            complete=True, offers=items[:3],
            catalog=None if summary_only and source == "EzTravel" else dict(offers=items, truncated=False),
        )
    store.finish(rid, "succeeded", now, completed=2, requests=0)
    store.evaluation_complete(rid)
    return key


def main():
    name = UUID(os.environ["WEB_TEST_ID"])
    port = int(sys.argv[1])
    root = Path(gettempdir()) / f"monitor-e2e-{name}-{port}"
    if sys.argv[2:] == ["stop-fixture"]:
        from state_util import atomic_write_json

        now = datetime.now(UTC).timestamp()
        atomic_write_json(root / ".scraper_state.json", {
            "request_blocked": "http_403", "rate_limit_issued_at": now - 350,
            "rate_limit_until": now - 50, "rate_limit_extended": False,
            "detail_stop": {"issued": now - 350, "reason": "http_403", "source": "Ct",
                            "id": "a"*32, "until": now - 50, "retry_after_evidence": "parsed", "clamped": False, "clock_unavailable": False},
        })
        return
    if sys.argv[2:] == ["report-due"]:
        now = datetime.now(UTC) - timedelta(minutes=5)
        day = now.date() + timedelta(days=30)
        spec = TaskSpec(
            name="等待結束報表", origin="BKI", destination="TPE", start_date=day, end_date=day,
            enabled=False, best_fare=True, history_low=True, notify_first=True,
            observe=True, observe_until=now + timedelta(minutes=4), direct_only=True,
        )
        print(Store(root / "monitor.sqlite3").create_task(spec, now)["id"])
        return
    if sys.argv[2:] == ["calendar-scopes"]:
        print(seed_scopes(root, source="EzTravel"))
        return
    if sys.argv[2:] in (["scopes"], ["mixed"], ["candidate"]):
        print(seed_scopes(root, mixed=sys.argv[2] == "mixed", incomplete=sys.argv[2] == "candidate"))
        return
    if sys.argv[2:] == ["diagnostics"]:
        print(seed_diagnostics(root))
        return
    if sys.argv[2:] in (["explorer"], ["explorer-summary"]):
        print(seed_explorer(root, summary_only=sys.argv[2] == "explorer-summary"))
        return
    if sys.argv[2:] == ["manual"]:
        print(seed_offers(root, manual=True))
        return
    if sys.argv[2:] == ["conflict"]:
        print(seed_offers(root, conflict=True))
        return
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
