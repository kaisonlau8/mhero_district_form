#!/usr/bin/env python3
"""DMS 数据中台命令行同步与种子导入工具。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))
load_dotenv(PLUGIN_ROOT / ".env")

from dms_hub import (  # noqa: E402
    get_dms_data_dir,
    import_owner_archives_from_files,
    load_catalog,
    seed_from_existing_dirs,
    sync_dataset,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DMS 数据同步控制台 — 数据中台任务执行器")
    parser.add_argument(
        "--dataset",
        choices=(
            "maintenance_reminders",
            "accident_repair_orders",
            "customer_vehicle_relations",
            "owner_vehicle_files",
            "owner_customer_info",
            "owner_customer_vehicles",
            "owner_archives",
            "district_reports",
            "all",
        ),
        default="",
        help="要同步的数据集",
    )
    parser.add_argument("--days", type=int, default=30, help="事故维修工单回溯天数（默认 30）")
    parser.add_argument("--schedule-id", default="", help="时刻表任务 ID（如 accident-morning / owner-archives-weekly）")
    parser.add_argument("--if-stale-minutes", type=float, default=0.0, help="若数据在此分钟数内已更新则跳过重复同步")
    parser.add_argument("--skip-notify", action="store_true", help="区域日报同步时不推送飞书")
    parser.add_argument("--no-notify-groups", action="store_true", help="车主三表同步/导入完成后不触发分群系统清洗")
    parser.add_argument("--import-vehicle-files", default="", help="从本地 Excel 导入「车辆档案」快照")
    parser.add_argument("--import-customer-info", default="", help="从本地 Excel 导入「客户信息」快照")
    parser.add_argument("--import-customer-vehicles", default="", help="从本地 Excel 导入「客户车辆关系」快照")
    parser.add_argument("--seed-from", nargs="*", default=None, help="从现有目录导入最新工作簿作为中台初始快照")
    parser.add_argument("--status", action="store_true", help="仅打印当前中台数据目录状态")
    args = parser.parse_args(argv)

    if any((args.import_vehicle_files, args.import_customer_info, args.import_customer_vehicles)):
        res = import_owner_archives_from_files(
            vehicle_files=args.import_vehicle_files or None,
            customer_info=args.import_customer_info or None,
            customer_vehicles=args.import_customer_vehicles or None,
            plugin_root=PLUGIN_ROOT,
            notify_groups=(False if args.no_notify_groups else True),
            source="dms-cli-import",
        )
        print(json.dumps({"data_dir": str(get_dms_data_dir(PLUGIN_ROOT)), **res}, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.seed_from is not None:
        dirs = list(args.seed_from) or [str(PLUGIN_ROOT / "download")]
        res = seed_from_existing_dirs(dirs, plugin_root=PLUGIN_ROOT)
        print(json.dumps({"data_dir": str(get_dms_data_dir(PLUGIN_ROOT)), **res}, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if args.status or not args.dataset:
        cat = load_catalog(plugin_root=PLUGIN_ROOT)
        print(json.dumps({"data_dir": str(get_dms_data_dir(PLUGIN_ROOT)), **cat}, ensure_ascii=False, indent=2))
        return 0 if args.status else 1

    notify = False if args.skip_notify else None
    notify_groups = False if args.no_notify_groups else None
    res = sync_dataset(
        args.dataset,
        days=args.days,
        notify_feishu=notify,
        notify_groups=notify_groups,
        schedule_id=args.schedule_id or None,
        if_stale_minutes=args.if_stale_minutes,
        plugin_root=PLUGIN_ROOT,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
