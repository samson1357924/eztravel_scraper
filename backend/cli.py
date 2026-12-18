"""Local queue administration; legacy files are parsed, never imported."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from .calendar_import import PublishedDurabilityUnknown
from .contracts import TaskSpec
from .maintenance import legacy_price_minor
from .store import Store, migrate


def legacy_spec(path):
    from settings_loader import extract_config_literals

    values, skipped = extract_config_literals(path)
    relevant = {
        "FROM_CITY",
        "TO_CITY",
        "START_DATE",
        "END_DATE",
        "SCHEDULE_INTERVAL_MINUTES",
        "RESOURCE_TYPES",
        "TARGET_PRICE",
    }
    if relevant.intersection(skipped):
        raise ValueError("legacy fields must be literals")
    target = values.get("TARGET_PRICE")
    if target is not None:
        target = legacy_price_minor(target, 2147483647)
    candidate = dict(
        name="Imported task",
        origin=values.get("FROM_CITY"),
        destination=values.get("TO_CITY"),
        start_date=values.get("START_DATE"),
        end_date=values.get("END_DATE"),
        interval_minutes=values.get("SCHEDULE_INTERVAL_MINUTES", 60),
        sources=values.get("RESOURCE_TYPES", ["Ct", "EzTravel"]),
        target_price_minor=target,
    )
    return TaskSpec.model_validate(candidate)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", required=True, type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    p = sub.add_parser("import-calendar", allow_abbrev=False)
    p.add_argument("--confirm", metavar="SHA256")
    for name in ("enqueue", "cancel"):
        p = sub.add_parser(name)
        p.add_argument("id")
    sub.add_parser("status")
    p = sub.add_parser("events")
    p.add_argument("--task-id")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--offset", type=int, default=0)
    p = sub.add_parser("recover-delivery", allow_abbrev=False)
    p.add_argument("id")
    p.add_argument("--confirm", action="store_true", required=True)
    sub.add_parser("channels")
    p = sub.add_parser("test-channel")
    p.add_argument("channel", choices=("line", "telegram", "email"))
    p = sub.add_parser("add")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--json", type=Path)
    group.add_argument("--legacy", type=Path)
    args = parser.parse_args(argv)
    path = args.data_dir / "monitor.sqlite3"
    try:
        if args.command == "init":
            migrate(path)
            result = {"initialized": True}
        elif args.command == "import-calendar":
            from .calendar_import import import_calendar

            result = import_calendar(args.data_dir, sys.stdin.buffer, args.confirm)
        elif args.command == "recover-delivery":
            from .dto import Delivery
            from .services import MonitorService

            row = MonitorService(args.data_dir).request_recovery(args.id)
            result = Delivery.model_validate(row).model_dump(mode="json")
        elif args.command in ("channels", "test-channel"):
            from .channels import Channels

            channels = Channels(args.data_dir)
            if args.command == "channels":
                result = channels.summary()
            else:
                channels.queue_test(args.channel)
                result = {"ok": True}
        else:
            store = Store(path)
            now = datetime.now(timezone.utc)
            if args.command == "events":
                from .dto import Event

                if not 1 <= args.limit <= 500 or not 0 <= args.offset <= 2**63 - 1:
                    raise ValueError("invalid pagination")
                if args.task_id is not None and not 1 <= len(args.task_id) <= 64:
                    raise ValueError("invalid task id")
                result = [
                    Event.model_validate(row).model_dump(mode="json")
                    for row in store.list_events(
                        args.task_id, args.limit, args.offset, include_deliveries=True
                    )
                ]
            elif args.command == "add":
                spec = (
                    legacy_spec(args.legacy)
                    if args.legacy
                    else TaskSpec.model_validate_json(
                        args.json.read_text(encoding="utf-8")
                    )
                )
                result = store.create_task(spec, now)
            elif args.command == "enqueue":
                result = store.enqueue(args.id, now, "cli")
            elif args.command == "cancel":
                result = store.cancel(args.id, now)
            else:
                result = {
                    "health": store.health(),
                    "tasks": store.list_tasks(),
                    "runs": store.list_runs(),
                }
        print(json.dumps(result, default=str, ensure_ascii=False))
        return 0
    except PublishedDurabilityUnknown:
        print(
            "PublishedDurabilityUnknown: export published but directory sync failed; "
            "inspect storage and re-preview before retrying",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        print(
            f"{type(exc).__name__}: operation failed; check input and permissions",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
