"""Local queue administration; legacy files are parsed, never imported."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

from .calendar_import import PublishedDurabilityUnknown
from .contracts import CreateTaskSpec
from .maintenance import legacy_price_minor
from .store import JitterMigrationRequired, PromotionMigrationRequired, Store, migrate


def legacy_spec(path, *, notify_first=False):
    from settings_loader import scan_config_literals

    values, skipped, blocked, opaque_unresolved = scan_config_literals(path)
    relevant = {
        "FROM_CITY",
        "TO_CITY",
        "START_DATE",
        "END_DATE",
        "SCHEDULE_INTERVAL_MINUTES",
        "RESOURCE_TYPES",
        "TARGET_PRICE",
    }
    if opaque_unresolved or (relevant & (set(skipped) | set(blocked))):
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
        notify_first=notify_first,
    )
    return CreateTaskSpec.model_validate(candidate)


def _legacy_preview(spec, now):
    if spec.target_price_minor is None:
        policy = (
            "未設定門檻，只記錄票價；已保存 notify_first=true，目前尚無有效門檻，日後新增門檻時將會套用。"
            if spec.notify_first
            else "未設定門檻，只記錄票價。"
        )
    elif spec.notify_first:
        policy = "各來源、各出發日的首筆有效票價若不高於門檻，即可提醒。"
    else:
        policy = "各來源、各出發日的首筆有效票價只建立基準。加上 --notify-first 可允許首筆達標提醒。"
    expired = spec.expired(now)
    schedule_note = (
        "警告：依 Asia/Taipei 時區判定，所有出發日皆已過期；直接匯入後 next_run_at = null，且更新日期前無法手動執行。明細查價須獲准並在 Worker 設定 EZTRAVEL_ALLOW_LIVE=1。"
        if expired
        else "匯入後排程預設啟用。明細查價須獲准並在 Worker 設定 EZTRAVEL_ALLOW_LIVE=1。"
    )
    return {
        "dry_run": True,
        "spec": spec.model_dump(mode="json"),
        "expired": expired,
        "notes": [
            "僅讀取字面量。請核對航線、來源、頻率、日期、預設時區為 Asia/Taipei 與以分為單位的門檻。",
            "轉入固定出發日期，略過已過日期，不會每天滾動延長。",
            "舊版依同日最低價判斷門檻，V3 各來源分開判斷與去重。",
            policy,
            f"匯入的新任務預設票價提醒有效期為 {spec.alert_ttl_minutes} 分鐘，從觀測時間起算。舊任務缺少此設定時沿用 1440 分鐘。",
            "不轉入通知憑證或歷史基準。請另行設定管道並核對曾送達的通知。",
            schedule_note,
        ],
    }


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
    p = sub.add_parser("add", allow_abbrev=False)
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview --legacy without opening the database",
    )
    p.add_argument(
        "--notify-first",
        action=argparse.BooleanOptionalAction,
        help="Allow first eligible legacy price to trigger the target rule",
    )
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--json", type=Path)
    group.add_argument("--legacy", type=Path)
    args = parser.parse_args(argv)
    path = args.data_dir / "monitor.sqlite3"
    try:
        if args.command == "init":
            migrate(path)
            result = {"initialized": True}
        elif args.command == "add":
            if args.legacy:
                spec = legacy_spec(args.legacy, notify_first=args.notify_first is True)
            else:
                if args.dry_run or args.notify_first is not None:
                    raise ValueError("legacy options require --legacy")
                spec = CreateTaskSpec.model_validate_json(
                    args.json.read_text(encoding="utf-8")
                ).for_creation()
            now = datetime.now(timezone.utc)
            result = (
                _legacy_preview(spec, now)
                if args.dry_run
                else Store(path).create_task(spec, now)
            )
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
    except JitterMigrationRequired:
        print("Custom jitter settings require a database migration to 0018 or later.", file=sys.stderr)
        return 1
    except PromotionMigrationRequired:
        print("Promotion schedules require a database migration to 0017 or later.", file=sys.stderr)
        return 1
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
