#!/usr/bin/env python3
"""DMS 数据中台核心模块（由「DMS 数据同步控制台」统一托管）。

统一负责：
1. 管理所有 DMS 业务数据集的采集、重试恢复、标准化解析与原子发布；
2. 维护数据中台目录（MHERO_DMS_DATA_DIR，默认 <project>/data/dms_hub）及 catalog.json；
3. 为下游系统（VIP 保养提醒、事故车提醒、区域报表、NSS 问卷提醒等）提供标准结构化数据与原始工作簿。
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote
import urllib.error
import urllib.request

import openpyxl

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

from pipeline_fallback import (  # noqa: E402
    format_crawl_error,
    recover_dms_session,
    redact_text,
    resolve_backoff_seconds,
    resolve_max_attempts,
    should_retry_after_recovery,
    will_retry_crawl,
)
from time_utils import beijing_iso, beijing_now, beijing_strftime, beijing_today, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

_CATALOG_THREAD_LOCK = threading.Lock()
_SYNC_THREAD_LOCK = threading.Lock()
_SYNC_THREAD_LOCAL = threading.local()


# ------------------------------------------------------------------ 门店关联（store_groups）实时映射
def _sg_module():
    """延迟加载全平台共享 `mhero_auth.store_groups`，离线或缺失时优雅降级。"""
    try:
        from mhero_auth import store_groups as sg  # type: ignore

        return sg
    except ImportError:
        return None


def _sg_available() -> bool:
    sg = _sg_module()
    if sg is None:
        return False
    try:
        return bool(sg.is_available())
    except Exception:  # noqa: BLE001
        return False


def _resolve_store_via_groups(raw_code: str, raw_name: str) -> dict[str, Any] | None:
    """按最新「门店关联」快照将原始门店编码/名称解析为标准门店编码、标准门店名称与售后区域。"""
    sg = _sg_module()
    if sg is None:
        return None
    try:
        if not sg.is_available():
            return None
    except Exception:  # noqa: BLE001
        return None

    c = str(raw_code or "").strip()
    n = str(raw_name or "").strip()
    c_pending: dict[str, Any] | None = None

    if c:
        res = sg.resolve_store(c)
        if res is None and c.upper() != c:
            res = sg.resolve_store(c.upper())
        if isinstance(res, dict):
            st = str(res.get("status") or "")
            if st == "mapped" and res.get("code") and res.get("name"):
                return {
                    "code": str(res["code"]).strip(),
                    "name": str(res["name"]).strip(),
                    "region": str(res.get("region") or "").strip(),
                    "status": "mapped",
                }
            if st == "non_store":
                return {"code": "", "name": "", "region": "", "status": "non_store"}
            c_pending = {"code": "", "name": "", "region": "", "status": st or "pending"}

    if n:
        res = sg.resolve_store(n)
        if isinstance(res, dict):
            st = str(res.get("status") or "")
            if st == "mapped" and res.get("code") and res.get("name"):
                return {
                    "code": str(res["code"]).strip(),
                    "name": str(res["name"]).strip(),
                    "region": str(res.get("region") or "").strip(),
                    "status": "mapped",
                }
            if st == "non_store":
                return {"code": "", "name": "", "region": "", "status": "non_store"}
            return {"code": "", "name": "", "region": "", "status": st or "pending"}

    return c_pending


def apply_store_groups_to_record(record: dict[str, Any]) -> dict[str, Any]:
    """对单条 DMS 业务记录实时应用「门店关联」映射，保留原始 raw_* 字段以便后续改绑立即生效。"""
    if not isinstance(record, dict) or not _sg_available():
        return record
    raw_code = str(record["raw_store_code"] if "raw_store_code" in record else (record.get("store_code") or "")).strip()
    raw_name = str(record["raw_store_name"] if "raw_store_name" in record else (record.get("store_name") or "")).strip()
    raw_region = str(record["raw_region"] if "raw_region" in record else (record.get("region") or "")).strip()

    out = dict(record)
    out["raw_store_code"] = raw_code
    out["raw_store_name"] = raw_name
    out["raw_region"] = raw_region

    resolved = _resolve_store_via_groups(raw_code, raw_name)
    if resolved is not None:
        st = resolved["status"]
        if st == "mapped":
            out["store_code"] = resolved["code"]
            out["store_name"] = resolved["name"]
            if resolved["region"]:
                out["region"] = resolved["region"]
            elif raw_region:
                out["region"] = raw_region
            out["store_mapping_status"] = "mapped"
            return out
        out["store_code"] = raw_code
        out["store_name"] = raw_name
        out["region"] = raw_region
        out["store_mapping_status"] = st
        return out

    out["store_code"] = raw_code
    out["store_name"] = raw_name
    out["region"] = raw_region
    out.pop("store_mapping_status", None)
    return out


def apply_store_groups_to_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """批量应用最新「门店关联」映射；离线/未配置时原样返回。"""
    if not records or not _sg_available():
        return records
    return [apply_store_groups_to_record(r) for r in records]


def apply_store_groups_to_owner_vehicle_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """对「车辆档案」记录批量应用最新「门店关联」映射（解析交付门店，保留 raw_delivery_store_name）。"""
    if not records or not _sg_available():
        return records
    memo: dict[str, dict[str, Any] | None] = {}
    out_list: list[dict[str, Any]] = []
    for rec in records:
        if not isinstance(rec, dict):
            out_list.append(rec)
            continue
        raw_name = str(
            rec["raw_delivery_store_name"]
            if "raw_delivery_store_name" in rec
            else (rec.get("delivery_store_name") or "")
        ).strip()
        if raw_name not in memo:
            memo[raw_name] = _resolve_store_via_groups("", raw_name) if raw_name else None
        resolved = memo[raw_name]
        item = dict(rec)
        item["raw_delivery_store_name"] = raw_name
        if resolved is not None and resolved["status"] == "mapped":
            item["delivery_store_code"] = resolved["code"]
            item["delivery_store_name"] = resolved["name"]
            item["region"] = resolved["region"]
            item["store_mapping_status"] = "mapped"
        elif resolved is not None:
            item["delivery_store_code"] = ""
            item["delivery_store_name"] = raw_name
            item["region"] = ""
            item["store_mapping_status"] = resolved["status"]
        else:
            item["delivery_store_code"] = ""
            item["delivery_store_name"] = raw_name
            item["region"] = ""
            item.pop("store_mapping_status", None)
        out_list.append(item)
    return out_list


def apply_store_groups_to_owner_cv_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """对「客户车辆关系」记录批量应用最新「门店关联」映射（同步规范化所属门店与交付门店，保留全部 raw_* 字段）。"""
    if not records or not _sg_available():
        return records
    memo: dict[tuple[str, str], dict[str, Any] | None] = {}
    out_list: list[dict[str, Any]] = []

    def _lookup(c: str, n: str) -> dict[str, Any] | None:
        key = (c, n)
        if key not in memo:
            memo[key] = _resolve_store_via_groups(c, n) if (c or n) else None
        return memo[key]

    for rec in records:
        if not isinstance(rec, dict):
            out_list.append(rec)
            continue
        raw_sc = str(rec["raw_store_code"] if "raw_store_code" in rec else (rec.get("store_code") or "")).strip()
        raw_sn = str(rec["raw_store_name"] if "raw_store_name" in rec else (rec.get("store_name") or "")).strip()
        raw_dc = str(
            rec["raw_delivery_store_code"]
            if "raw_delivery_store_code" in rec
            else (rec.get("delivery_store_code") or "")
        ).strip()
        raw_dn = str(
            rec["raw_delivery_store_name"]
            if "raw_delivery_store_name" in rec
            else (rec.get("delivery_store_name") or "")
        ).strip()

        item = dict(rec)
        item["raw_store_code"] = raw_sc
        item["raw_store_name"] = raw_sn
        item["raw_delivery_store_code"] = raw_dc
        item["raw_delivery_store_name"] = raw_dn

        res_own = _lookup(raw_sc, raw_sn)
        res_del = _lookup(raw_dc, raw_dn)

        if res_own is not None and res_own["status"] == "mapped":
            item["store_code"] = res_own["code"]
            item["store_name"] = res_own["name"]
            item["region"] = res_own["region"]
            item["store_mapping_status"] = "mapped"
        elif res_own is not None:
            item["store_code"] = raw_sc
            item["store_name"] = raw_sn
            item["region"] = ""
            item["store_mapping_status"] = res_own["status"]
        else:
            item["store_code"] = raw_sc
            item["store_name"] = raw_sn
            item["region"] = ""
            item.pop("store_mapping_status", None)

        if res_del is not None and res_del["status"] == "mapped":
            item["delivery_store_code"] = res_del["code"]
            item["delivery_store_name"] = res_del["name"]
            if not item.get("region") and res_del["region"]:
                item["region"] = res_del["region"]
            if not item.get("store_mapping_status"):
                item["store_mapping_status"] = "mapped"
        else:
            item["delivery_store_code"] = raw_dc
            item["delivery_store_name"] = raw_dn

        out_list.append(item)
    return out_list


def _collect_store_groups_regions() -> dict[str, str]:
    """从实时「门店关联」提取标准门店编码与已关联旧店编码 -> 售后区域映射。"""
    sg = _sg_module()
    if sg is None:
        return {}
    try:
        if not sg.is_available():
            return {}
        out: dict[str, str] = {}
        store_reg: dict[str, str] = {}
        for item in sg.list_stores():
            code = str(item.get("code") or "").strip().upper()
            reg = str(item.get("region") or "").strip()
            if code and reg:
                out[code] = reg
                store_reg[code] = reg
        for rec in sg.get_store_mappings().values():
            if not isinstance(rec, dict) or rec.get("status") != "mapped":
                continue
            raw_code = str(rec.get("raw_code") or "").strip().upper()
            target_code = str(rec.get("target_code") or "").strip().upper()
            reg = store_reg.get(target_code) or str(rec.get("region") or "").strip()
            if raw_code and reg and raw_code not in out:
                out[raw_code] = reg
        return out
    except Exception:  # noqa: BLE001
        return {}

# 业务数据集规范定义（对外展示仅使用自然中文业务名称）
DATASET_SPECS: dict[str, dict[str, Any]] = {
    "maintenance_reminders": {
        "id": "maintenance_reminders",
        "label": "保养提醒任务",
        "json_file": "maintenance_reminders.json",
        "xlsx_file": "maintenance_reminders_latest.xlsx",
        "download_prefixes": ("保养提醒任务列表",),
        "syncable": True,
        "has_records": True,
    },
    "accident_repair_orders": {
        "id": "accident_repair_orders",
        "label": "事故维修工单",
        "json_file": "accident_repair_orders.json",
        "xlsx_file": "accident_repair_orders_latest.xlsx",
        "download_prefixes": ("maintenance_orders_",),
        "syncable": True,
        "has_records": True,
    },
    "customer_vehicle_relations": {
        "id": "customer_vehicle_relations",
        "label": "客户车辆关系",
        "json_file": "owner_customer_vehicles.json",
        "xlsx_file": "customer_vehicle_relations_latest.xlsx",
        "download_prefixes": ("客户车辆关系", "customer_vehicles"),
        "syncable": True,
        "has_records": True,
        "cadence": "weekly",
        "schedule_hint": "每周一 03:30",
        "restricted": True,
    },
    "owner_vehicle_files": {
        "id": "owner_vehicle_files",
        "label": "车辆档案",
        "json_file": "owner_vehicle_files.json",
        "xlsx_file": "owner_vehicle_files_latest.xlsx",
        "download_prefixes": ("车辆档案",),
        "syncable": True,
        "has_records": True,
        "cadence": "weekly",
        "schedule_hint": "每周一 03:30",
        "restricted": True,
    },
    "owner_customer_info": {
        "id": "owner_customer_info",
        "label": "客户信息",
        "json_file": "owner_customer_info.json",
        "xlsx_file": "owner_customer_info_latest.xlsx",
        "download_prefixes": ("客户信息",),
        "syncable": True,
        "has_records": True,
        "cadence": "weekly",
        "schedule_hint": "每周一 03:30",
        "restricted": True,
    },
    "owner_customer_vehicles": {
        "id": "owner_customer_vehicles",
        "label": "客户车辆关系",
        "json_file": "owner_customer_vehicles.json",
        "xlsx_file": "owner_customer_vehicles_latest.xlsx",
        "download_prefixes": ("客户车辆关系", "customer_vehicles"),
        "syncable": True,
        "has_records": True,
        "cadence": "weekly",
        "schedule_hint": "每周一 03:30",
        "restricted": True,
    },
    "spare_parts_stock": {
        "id": "spare_parts_stock",
        "label": "门店备件库存",
        "json_file": "",
        "xlsx_file": "spare_parts_stock_latest.xlsx",
        "download_prefixes": ("门店备件库存导出",),
        "syncable": False,
        "has_records": False,
    },
    "first_maintenance": {
        "id": "first_maintenance",
        "label": "首保实施率明细",
        "json_file": "",
        "xlsx_file": "first_maintenance_latest.xlsx",
        "download_prefixes": ("首保实施率",),
        "syncable": False,
        "has_records": False,
    },
    "second_maintenance": {
        "id": "second_maintenance",
        "label": "二保实施率明细",
        "json_file": "",
        "xlsx_file": "second_maintenance_latest.xlsx",
        "download_prefixes": ("二保实施率",),
        "syncable": False,
        "has_records": False,
    },
    "new_insurance": {
        "id": "new_insurance",
        "label": "新保投保率明细",
        "json_file": "",
        "xlsx_file": "new_insurance_latest.xlsx",
        "download_prefixes": ("新保投保率",),
        "syncable": False,
        "has_records": False,
    },
    "uninsured_last_year": {
        "id": "uninsured_last_year",
        "label": "去年同期未新保明细",
        "json_file": "",
        "xlsx_file": "uninsured_last_year_latest.xlsx",
        "download_prefixes": ("去年同期交付未新保车辆",),
        "syncable": False,
        "has_records": False,
    },
    "renewal_insurance": {
        "id": "renewal_insurance",
        "label": "续保投保率明细",
        "json_file": "",
        "xlsx_file": "renewal_insurance_latest.xlsx",
        "download_prefixes": ("续保投保率",),
        "syncable": False,
        "has_records": False,
    },
    "store_regions": {
        "id": "store_regions",
        "label": "门店区域归属",
        "json_file": "store_regions.json",
        "xlsx_file": "",
        "download_prefixes": (),
        "syncable": False,
        "has_records": True,
    },
}

OWNER_ARCHIVE_DATASETS: tuple[str, ...] = (
    "owner_vehicle_files",
    "owner_customer_info",
    "owner_customer_vehicles",
)

DASHBOARD_DATASET_ORDER = (
    "maintenance_reminders",
    "accident_repair_orders",
    "owner_vehicle_files",
    "owner_customer_info",
    "owner_customer_vehicles",
    "spare_parts_stock",
    "first_maintenance",
    "second_maintenance",
    "new_insurance",
    "uninsured_last_year",
    "renewal_insurance",
)


def get_dms_data_dir(plugin_root: Path | None = None) -> Path:
    raw = (os.getenv("MHERO_DMS_DATA_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser().resolve()
    root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
    return (root / "data" / "dms_hub").resolve()


def _tmp_path(target: Path) -> Path:
    return target.parent / f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp"


def _atomic_write_bytes(target: Path, content: bytes, *, mode: int | None = None) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_path(target)
    try:
        tmp.write_bytes(content)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _atomic_write_json(target: Path, payload: Any, *, mode: int | None = None, compact: bool = False) -> None:
    if compact:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2, default=str) + "\n"
    _atomic_write_bytes(target, text.encode("utf-8"), mode=mode)


def _atomic_copy(src: Path, dst: Path, *, mode: int | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_path(dst)
    try:
        shutil.copy2(src, tmp)
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, dst)
    finally:
        if tmp.exists():
            tmp.unlink(missing_ok=True)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@contextmanager
def _catalog_lock(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_file = data_dir / ".catalog.lock"
    with _CATALOG_THREAD_LOCK:
        with lock_file.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def acquire_hub_sync_lock(data_dir: Path, timeout_seconds: float = 600.0):
    data_dir = Path(data_dir).resolve()
    held_dirs: dict[str, int] = getattr(_SYNC_THREAD_LOCAL, "held_dirs", None) or {}
    key = str(data_dir)
    if held_dirs.get(key, 0) > 0:
        held_dirs[key] += 1
        _SYNC_THREAD_LOCAL.held_dirs = held_dirs
        try:
            yield
        finally:
            held_dirs[key] -= 1
        return

    data_dir.mkdir(parents=True, exist_ok=True)
    lock_file = data_dir / ".sync.lock"
    deadline = time.monotonic() + max(float(timeout_seconds), 0.0)
    acquired_thread = _SYNC_THREAD_LOCK.acquire(timeout=max(float(timeout_seconds), 0.01))
    if not acquired_thread:
        raise TimeoutError("已有数据同步任务在执行，等待超时")
    try:
        with lock_file.open("a+", encoding="utf-8") as fh:
            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError("已有数据同步任务在执行，等待超时") from exc
                    time.sleep(0.25)
            held_dirs[key] = 1
            _SYNC_THREAD_LOCAL.held_dirs = held_dirs
            try:
                yield
            finally:
                held_dirs.pop(key, None)
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    finally:
        _SYNC_THREAD_LOCK.release()


def _raw_catalog_path(data_dir: Path) -> Path:
    return data_dir / "catalog.json"


def _read_raw_catalog(data_dir: Path) -> dict[str, Any]:
    path = _raw_catalog_path(data_dir)
    if not path.is_file():
        return {"updated_at": "", "datasets": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("datasets"), dict):
            return data
    except Exception:
        pass
    return {"updated_at": "", "datasets": {}}


def update_catalog_entry(
    dataset_id: str,
    entry_updates: dict[str, Any],
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    spec = DATASET_SPECS[dataset_id]
    with _catalog_lock(target_dir):
        cat = _read_raw_catalog(target_dir)
        datasets = cat.setdefault("datasets", {})
        cur = dict(datasets.get(dataset_id) or {})
        cur.update(
            {
                "id": dataset_id,
                "label": spec["label"],
                **entry_updates,
            }
        )
        datasets[dataset_id] = cur
        cat["updated_at"] = beijing_strftime("%Y-%m-%d %H:%M:%S")
        _atomic_write_json(_raw_catalog_path(target_dir), cat)
        return cur


def load_catalog(
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    dashboard_only: bool = False,
) -> dict[str, Any]:
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    raw = _read_raw_catalog(target_dir)
    stored = raw.get("datasets") or {}
    ids = DASHBOARD_DATASET_ORDER if dashboard_only else tuple(DATASET_SPECS.keys())
    items: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}

    for ds_id in ids:
        spec = DATASET_SPECS[ds_id]
        meta = dict(stored.get(ds_id) or {})
        json_path = (target_dir / spec["json_file"]) if spec["json_file"] else None
        xlsx_path = (target_dir / spec["xlsx_file"]) if spec["xlsx_file"] else None
        has_json = bool(json_path and json_path.is_file())
        has_xlsx = bool(xlsx_path and xlsx_path.is_file())
        ready = has_json or has_xlsx
        size_bytes = 0
        if has_xlsx and xlsx_path is not None:
            try:
                size_bytes = xlsx_path.stat().st_size
            except OSError:
                size_bytes = 0
        elif has_json and json_path is not None:
            try:
                size_bytes = json_path.stat().st_size
            except OSError:
                size_bytes = 0

        synced_at = str(meta.get("synced_at") or "")
        if not synced_at and ready:
            ref = xlsx_path if (has_xlsx and xlsx_path is not None) else json_path
            if ref is not None:
                try:
                    synced_at = datetime.fromtimestamp(ref.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                except OSError:
                    synced_at = ""

        item = {
            "id": ds_id,
            "label": spec["label"],
            "ready": ready,
            "status": str(meta.get("status") or ("ok" if ready else "empty")),
            "synced_at": synced_at,
            "snapshot_date": str(meta.get("snapshot_date") or (synced_at[:10] if synced_at else "")),
            "record_count": meta.get("record_count"),
            "size_bytes": int(meta.get("size_bytes") or size_bytes),
            "has_json": has_json,
            "has_xlsx": has_xlsx,
            "syncable": bool(spec["syncable"]),
            "cadence": str(spec.get("cadence") or "daily"),
            "schedule_hint": str(spec.get("schedule_hint") or "每日"),
            "last_error": redact_text(str(meta.get("last_error") or "")),
        }
        items.append(item)
        by_id[ds_id] = item

    return {
        "updated_at": str(raw.get("updated_at") or ""),
        "datasets": by_id,
        "items": items,
    }


# ------------------------------------------------------------------ 标准化解析器
_REMINDER_SHEET_NAME = "客户回访任务中心"
_REMINDER_REQUIRED_COLUMNS = ("VIN", "任务编码", "任务类型", "创建日期")
_REMINDER_OPTIONAL_COLUMNS: dict[str, str] = {
    "区域": "region",
    "门店编码": "store_code",
    "门店名称": "store_name",
    "任务状态": "task_status",
    "售后车系": "aftersales_series",
    "用车人名称": "driver_name",
    "用车人电话": "driver_phone",
    "车主名称": "owner_name",
    "车主电话": "owner_phone",
    "下次预约时间": "next_appointment_at",
    "预约单号": "appointment_no",
    "到期日期": "due_at",
    "首次回访日期": "first_followup_at",
    "首次回访人": "first_followup_by",
    "状态": "dms_valid_status",
    "关闭时间": "closed_at",
}


def _cell_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _cell_datetime_str(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    return _cell_str(value)


def parse_maintenance_reminders_xlsx(xlsx_path: str | Path) -> list[dict[str, Any]]:
    """解析 DMS 保养提醒任务 Excel，输出与 VIP 系统一致的标准化记录列表。"""
    path = Path(xlsx_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"保养提醒文件不存在: {path}")

    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        ws = wb[_REMINDER_SHEET_NAME] if _REMINDER_SHEET_NAME in wb.sheetnames else wb[wb.sheetnames[0]]
        header_row = [ws.cell(1, c).value for c in range(1, ws.max_column + 1)]
        headers = [_cell_str(h) for h in header_row]
        index = {name: i for i, name in enumerate(headers) if name}
        missing = [c for c in _REMINDER_REQUIRED_COLUMNS if c not in index]
        if missing:
            raise ValueError(f"保养提醒工作簿缺少必要列: {missing}")

        tasks: list[dict[str, Any]] = []
        for r in range(2, ws.max_row + 1):
            row = [ws.cell(r, c).value for c in range(1, ws.max_column + 1)]
            if not row:
                continue
            vin = _cell_str(row[index["VIN"]]).upper()
            task_code = _cell_str(row[index["任务编码"]])
            if not vin or not task_code:
                continue
            task: dict[str, Any] = {
                "vin": vin,
                "task_code": task_code,
                "task_type": _cell_str(row[index["任务类型"]]),
                "created_at": _cell_datetime_str(row[index["创建日期"]]),
            }
            for col_name, key in _REMINDER_OPTIONAL_COLUMNS.items():
                if col_name not in index:
                    task[key] = ""
                    continue
                raw = row[index[col_name]]
                if col_name in ("下次预约时间", "到期日期", "首次回访日期", "关闭时间"):
                    task[key] = _cell_datetime_str(raw)
                else:
                    task[key] = _cell_str(raw)
            tasks.append(_sanitize_maintenance_record(apply_store_groups_to_record(task)))
        return tasks
    finally:
        wb.close()


_ACCIDENT_IN_PROGRESS = frozenset({"待派工", "接车", "维修中"})
_ACCIDENT_CANCELLED = frozenset({"已作废"})
_ACCIDENT_REQUIRED_COLUMNS = ("派工单号", "维修状态")


def _parse_date_only(val: Any) -> str | None:
    if val is None:
        return None
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    text = _cell_str(val).replace("/", "-")
    return text[:10] if len(text) >= 10 else (text or None)


def _days_between(d1_str: str | None, d2_str: str) -> int:
    if not d1_str:
        return -1
    try:
        d1 = datetime.strptime(d1_str[:10], "%Y-%m-%d").date()
        d2 = datetime.strptime(d2_str[:10], "%Y-%m-%d").date()
        return (d2 - d1).days
    except (ValueError, TypeError):
        return -1


def parse_accident_orders_xlsx(
    xlsx_path: str | Path,
    *,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    """解析 DMS 维修工单（事故维修）Excel，输出与事故车提醒系统一致的标准化快照。"""
    path = Path(xlsx_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"维修工单文件不存在: {path}")

    wb = openpyxl.load_workbook(path, data_only=True)
    try:
        ws = wb["维修工单"] if "维修工单" in wb.sheetnames else wb[wb.sheetnames[0]]
        headers = [_cell_str(cell.value) for cell in ws[1]]
        col_idx = {h: i for i, h in enumerate(headers) if h}
        missing = [c for c in _ACCIDENT_REQUIRED_COLUMNS if c not in col_idx]
        if missing:
            raise ValueError(f"维修工单工作簿缺少必要列: {missing}")

        today = (as_of_date or beijing_today().strftime("%Y-%m-%d"))[:10]
        records: list[dict[str, Any]] = []

        for row in ws.iter_rows(min_row=2, values_only=True):
            row_dict = {h: (row[i] if i < len(row) else None) for h, i in col_idx.items()}
            work_order_no = _cell_str(row_dict.get("派工单号"))
            if not work_order_no:
                continue
            status = _cell_str(row_dict.get("维修状态"))
            if status in _ACCIDENT_CANCELLED:
                continue
            entry_date = _parse_date_only(row_dict.get("到店时间"))
            days_in_shop = _days_between(entry_date, today) if entry_date else -1
            in_prog = status in _ACCIDENT_IN_PROGRESS
            current_stage = status if in_prog else "维修完成"

            records.append(
                {
                    "repair_order_no": work_order_no,
                    "store_code": _cell_str(row_dict.get("门店编码")),
                    "store_name": _cell_str(row_dict.get("门店名称")),
                    "region": _cell_str(row_dict.get("大区")),
                    "status": status,
                    "current_stage": current_stage,
                    "service_advisor": _cell_str(row_dict.get("服务管家")),
                    "entry_date": entry_date,
                    "est_delivery_date": _parse_date_only(row_dict.get("预计交车时间")),
                    "qc_date": _parse_date_only(row_dict.get("质检时间")),
                    "settlement_date": _parse_date_only(row_dict.get("结算时间")),
                    "payment_date": _parse_date_only(row_dict.get("收款时间")),
                    "departure_date": _parse_date_only(row_dict.get("离店时间")),
                    "plate_no": _cell_str(row_dict.get("车牌号")),
                    "vin": _cell_str(row_dict.get("VIN码")),
                    "vehicle_model": _cell_str(row_dict.get("车系名称")),
                    "days_in_shop": days_in_shop,
                    "is_qc_completed": not in_prog,
                    "sender_name": _cell_str(row_dict.get("送修人")),
                    "sender_phone": _mask_phone_val(_cell_str(row_dict.get("送修人电话"))),
                }
            )
        records = [_sanitize_accident_record(r) for r in apply_store_groups_to_records(records)]
    finally:
        wb.close()

    entry_dates = [r["entry_date"] for r in records if r.get("entry_date")]
    if entry_dates:
        actual_start = min(entry_dates)
        actual_end = max(entry_dates)
    else:
        base_d = datetime.strptime(today, "%Y-%m-%d").date()
        actual_start = (base_d - timedelta(days=30)).strftime("%Y-%m-%d")
        actual_end = today

    synced_at = beijing_strftime("%Y-%m-%d %H:%M:%S")
    return {
        "dataset": "accident_repair_orders",
        "label": DATASET_SPECS["accident_repair_orders"]["label"],
        "synced_at": synced_at,
        "snapshot_date": today,
        "snapshot_start": actual_start,
        "snapshot_end": actual_end,
        "source": "dms_hub",
        "source_file": path.name,
        "generated_at": beijing_iso(),
        "record_count": len(records),
        "total_records": len(records),
        "accident_records": len(records),
        "skipped_non_accident": 0,
        "records": records,
    }


def _count_workbook_rows(xlsx_path: Path) -> int:
    wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        if hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        count = 0
        for row in ws.iter_rows(min_row=2, max_col=5, values_only=True):
            if row and any(cell is not None and str(cell).strip() != "" for cell in row):
                count += 1
        return count
    finally:
        wb.close()


# ------------------------------------------------------------------ 发布器
def publish_maintenance_reminders_xlsx(
    xlsx_path: str | Path,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    src = Path(xlsx_path).expanduser().resolve()
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    spec = DATASET_SPECS["maintenance_reminders"]
    records = parse_maintenance_reminders_xlsx(src)
    stamp = synced_at or beijing_strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "dataset": "maintenance_reminders",
        "label": spec["label"],
        "synced_at": stamp,
        "snapshot_date": stamp[:10],
        "source_file": src.name,
        "record_count": len(records),
        "records": records,
    }
    dst_xlsx = target_dir / spec["xlsx_file"]
    dst_json = target_dir / spec["json_file"]
    _atomic_copy(src, dst_xlsx)
    _atomic_write_json(dst_json, payload)
    meta = update_catalog_entry(
        "maintenance_reminders",
        {
            "status": "ok",
            "synced_at": stamp,
            "snapshot_date": stamp[:10],
            "record_count": len(records),
            "size_bytes": dst_xlsx.stat().st_size,
            "sha256": _sha256_file(dst_xlsx),
            "source_file": src.name,
            "last_error": "",
        },
        data_dir=target_dir,
    )
    return {**meta, "xlsx_path": str(dst_xlsx), "json_path": str(dst_json)}


def publish_accident_orders_xlsx(
    xlsx_path: str | Path,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    synced_at: str | None = None,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    src = Path(xlsx_path).expanduser().resolve()
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    spec = DATASET_SPECS["accident_repair_orders"]
    snap_date = as_of_date or (synced_at[:10] if synced_at and len(synced_at) >= 10 else None)
    payload = parse_accident_orders_xlsx(src, as_of_date=snap_date)
    stamp = synced_at or payload["synced_at"]
    payload["synced_at"] = stamp
    dst_xlsx = target_dir / spec["xlsx_file"]
    dst_json = target_dir / spec["json_file"]
    _atomic_copy(src, dst_xlsx)
    _atomic_write_json(dst_json, payload)
    meta = update_catalog_entry(
        "accident_repair_orders",
        {
            "status": "ok",
            "synced_at": stamp,
            "snapshot_date": payload["snapshot_date"],
            "snapshot_start": payload["snapshot_start"],
            "snapshot_end": payload["snapshot_end"],
            "record_count": payload["record_count"],
            "size_bytes": dst_xlsx.stat().st_size,
            "sha256": _sha256_file(dst_xlsx),
            "source_file": src.name,
            "last_error": "",
        },
        data_dir=target_dir,
    )
    return {**meta, "xlsx_path": str(dst_xlsx), "json_path": str(dst_json)}


_OWNER_VF_REQUIRED = ("VIN", "车系", "售后车系", "车型", "基础车型名称", "交付门店")
_OWNER_CI_REQUIRED = ("客户编号", "客户姓名", "联系电话", "客户类型")
_OWNER_CV_REQUIRED = ("VIN", "所属门店编码", "交付门店编码", "车主电话", "数据类型")


def _normalize_plain_mobile(value: Any) -> str:
    """提取完整 11 位大陆手机号（若已含 * 脱敏或非 11 位手机号则返回空串）。"""
    raw = _cell_str(value)
    if not raw or "*" in raw:
        return ""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    if len(digits) == 11 and digits[0] == "1" and digits[1] in "3456789":
        return digits
    return ""


def _mobile_sha256(value: Any) -> str:
    digits = _normalize_plain_mobile(value)
    return hashlib.sha256(digits.encode("utf-8")).hexdigest() if digits else ""


def _mask_phone_val(value: Any) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    try:
        from mhero_auth.privacy import mask_phone as _mp

        return _mp(s)
    except ImportError:
        return redact_text(s)


def _mask_text_val(value: Any) -> str:
    if value is None:
        return ""
    s = str(value)
    if not s:
        return ""
    try:
        from mhero_auth.privacy import mask_sensitive_text as _mst

        return _mst(s)
    except ImportError:
        return redact_text(s)


def _sanitize_maintenance_record(record: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(record, dict):
        return record
    item = dict(record)
    for k in ("driver_phone", "owner_phone", "user_phone"):
        if k in item and item[k]:
            item[k] = _mask_phone_val(item[k])
    for k, val in list(item.items()):
        if isinstance(val, str) and val and k not in ("driver_phone", "owner_phone", "user_phone"):
            item[k] = _mask_text_val(val)
    return item


def _sanitize_accident_record(record: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(record, dict):
        return record
    item = dict(record)
    if item.get("sender_phone"):
        item["sender_phone"] = _mask_phone_val(item["sender_phone"])
    for k, val in list(item.items()):
        if isinstance(val, str) and val and k != "sender_phone":
            item[k] = _mask_text_val(val)
    return item


def _sanitize_owner_vf_record(record: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(record, dict):
        return record
    item = dict(record)
    for k, val in list(item.items()):
        if isinstance(val, str) and val:
            item[k] = _mask_text_val(val)
    return item


def _sanitize_owner_cv_record_phones(record: dict[str, Any]) -> dict[str, Any]:
    """确保客户车辆关系 JSON 记录绝不落盘或返回 11 位明文手机号或 18 位明文身份证号（仅保留不可逆 SHA-256 哈希）。"""
    if not isinstance(record, dict):
        return record
    item = dict(record)
    raw_owner_phone = item.pop("owner_phone", None)
    if raw_owner_phone is not None:
        h = _mobile_sha256(raw_owner_phone)
        if h and not item.get("owner_phone_sha256"):
            item["owner_phone_sha256"] = h
    item.setdefault("owner_phone_sha256", "")

    raw_driver_phone = item.get("driver_phone")
    if raw_driver_phone is not None and _normalize_plain_mobile(raw_driver_phone):
        item["driver_phone_sha256"] = _mobile_sha256(raw_driver_phone)
        item["driver_phone"] = ""
    elif isinstance(raw_driver_phone, str) and raw_driver_phone:
        item["driver_phone"] = _mask_phone_val(raw_driver_phone)
    for k, val in list(item.items()):
        if isinstance(val, str) and val and not k.endswith("_sha256"):
            item[k] = _mask_text_val(val)
    return item


def _sanitize_owner_ci_record_phones(record: dict[str, Any]) -> dict[str, Any]:
    """确保客户信息 JSON 记录绝不落盘或返回 11 位明文手机号或 18 位明文身份证号。"""
    if not isinstance(record, dict):
        return record
    item = dict(record)
    raw_phone = item.get("phone")
    if raw_phone is not None and _normalize_plain_mobile(raw_phone):
        item["phone_sha256"] = _mobile_sha256(raw_phone)
        item["phone"] = ""
    elif isinstance(raw_phone, str) and raw_phone:
        item["phone"] = _mask_phone_val(raw_phone)
    for k, val in list(item.items()):
        if isinstance(val, str) and val and not k.endswith("_sha256"):
            item[k] = _mask_text_val(val)
    return item


def _clean_date_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(value, date):
        return value.strftime("%Y-%m-%d")
    text = _cell_str(value)
    if text.endswith(".0") and len(text) == 21 and text[4] == "-" and text[7] == "-":
        text = text[:-2]
    return text


def parse_owner_vehicle_files_xlsx(xlsx_path: str | Path) -> list[dict[str, Any]]:
    """解析 DMS「车辆档案」Excel（12 列），输出标准化记录列表并实时应用门店关联。"""
    path = Path(xlsx_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"车辆档案文件不存在: {path}")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        if hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows_iter)
        except StopIteration:
            raise ValueError(f"车辆档案工作簿缺少必要列: {list(_OWNER_VF_REQUIRED)}")
        headers = [_cell_str(h) for h in header_raw]
        idx = {name: i for i, name in enumerate(headers) if name}
        missing = [c for c in _OWNER_VF_REQUIRED if c not in idx]
        if missing:
            raise ValueError(f"车辆档案工作簿缺少必要列: {missing}")

        def _get(row: tuple, col: str) -> Any:
            pos = idx.get(col)
            return row[pos] if (pos is not None and pos < len(row)) else None

        records: list[dict[str, Any]] = []
        for row in rows_iter:
            if not row:
                continue
            vin = _cell_str(_get(row, "VIN")).upper()
            if not vin:
                continue
            records.append(
                {
                    "vin": vin,
                    "series": _cell_str(_get(row, "车系")),
                    "aftersales_series": _cell_str(_get(row, "售后车系")),
                    "model": _cell_str(_get(row, "车型")),
                    "base_model_name": _cell_str(_get(row, "基础车型名称")),
                    "plate_no": _cell_str(_get(row, "车牌号")),
                    "color": _cell_str(_get(row, "车身颜色")),
                    "delivery_date": _clean_date_str(_get(row, "交付日期")),
                    "production_date": _clean_date_str(_get(row, "生产日期")),
                    "vip_attr": _cell_str(_get(row, "VIP属性")),
                    "vip_level": _cell_str(_get(row, "VIP等级")),
                    "delivery_store_name": _cell_str(_get(row, "交付门店")),
                }
            )
        return apply_store_groups_to_owner_vehicle_records(records)
    finally:
        wb.close()


def parse_owner_customer_info_xlsx(xlsx_path: str | Path) -> list[dict[str, Any]]:
    """解析 DMS「客户信息」Excel（8 列），输出标准化记录列表。"""
    path = Path(xlsx_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"客户信息文件不存在: {path}")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        if hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows_iter)
        except StopIteration:
            raise ValueError(f"客户信息工作簿缺少必要列: {list(_OWNER_CI_REQUIRED)}")
        headers = [_cell_str(h) for h in header_raw]
        idx = {name: i for i, name in enumerate(headers) if name}
        missing = [c for c in _OWNER_CI_REQUIRED if c not in idx]
        if missing:
            raise ValueError(f"客户信息工作簿缺少必要列: {missing}")

        def _get(row: tuple, col: str) -> Any:
            pos = idx.get(col)
            return row[pos] if (pos is not None and pos < len(row)) else None

        records: list[dict[str, Any]] = []
        for row in rows_iter:
            if not row:
                continue
            cid = _cell_str(_get(row, "客户编号"))
            if not cid:
                continue
            records.append(
                _sanitize_owner_ci_record_phones(
                    {
                        "customer_id": cid,
                        "customer_name": _cell_str(_get(row, "客户姓名")),
                        "phone": _cell_str(_get(row, "联系电话")),
                        "customer_type": _cell_str(_get(row, "客户类型")),
                        "gender": _cell_str(_get(row, "性别")),
                        "customer_attr": _cell_str(_get(row, "客户属性")),
                        "id_type": _cell_str(_get(row, "证件类型")),
                        "address": _cell_str(_get(row, "客户地址")),
                    }
                )
            )
        return records
    finally:
        wb.close()


def parse_owner_customer_vehicles_xlsx(xlsx_path: str | Path) -> list[dict[str, Any]]:
    """解析 DMS「客户车辆关系」Excel（22 列），输出标准化记录列表并实时应用门店关联。"""
    path = Path(xlsx_path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"客户车辆关系文件不存在: {path}")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        if hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows_iter)
        except StopIteration:
            raise ValueError(f"客户车辆关系工作簿缺少必要列: {list(_OWNER_CV_REQUIRED)}")
        headers = [_cell_str(h) for h in header_raw]
        idx = {name: i for i, name in enumerate(headers) if name}
        missing = [c for c in _OWNER_CV_REQUIRED if c not in idx]
        if missing:
            raise ValueError(f"客户车辆关系工作簿缺少必要列: {missing}")

        def _get(row: tuple, col: str) -> Any:
            pos = idx.get(col)
            return row[pos] if (pos is not None and pos < len(row)) else None

        records: list[dict[str, Any]] = []
        for row in rows_iter:
            if not row:
                continue
            vin = _cell_str(_get(row, "VIN")).upper()
            if not vin:
                continue
            records.append(
                _sanitize_owner_cv_record_phones(
                    {
                        "vin": vin,
                        "brand": _cell_str(_get(row, "车辆品牌")),
                        "aftersales_series": _cell_str(_get(row, "售后车系")),
                        "series_name": _cell_str(_get(row, "车系名称")),
                        "model_name": _cell_str(_get(row, "车型名称")),
                        "sales_model": _cell_str(_get(row, "销售车型")),
                        "plate_no": _cell_str(_get(row, "车牌号")),
                        "driver_id": _cell_str(_get(row, "用车人ID")),
                        "driver_name": _cell_str(_get(row, "用车人姓名")),
                        "driver_phone": _cell_str(_get(row, "用车人电话")),
                        "store_code": _cell_str(_get(row, "所属门店编码")),
                        "store_name": _cell_str(_get(row, "所属门店名称")),
                        "delivery_store_code": _cell_str(_get(row, "交付门店编码")),
                        "delivery_store_name": _cell_str(_get(row, "交付门店名称")),
                        "owner_name": _cell_str(_get(row, "车主姓名/企业名称")),
                        "owner_phone_sha256": _mobile_sha256(_get(row, "车主电话")),
                        "owner_id": _cell_str(_get(row, "车主ID")),
                        "data_type": _cell_str(_get(row, "数据类型")),
                        "vip_attr": _cell_str(_get(row, "VIP属性")),
                        "vip_level": _cell_str(_get(row, "VIP等级")),
                        "abnormal_tag": _cell_str(_get(row, "异常车辆标签")),
                        "created_at": _clean_date_str(_get(row, "创建时间")),
                    }
                )
            )
        return apply_store_groups_to_owner_cv_records(records)
    finally:
        wb.close()


def publish_owner_vehicle_files_xlsx(
    xlsx_path: str | Path,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    src = Path(xlsx_path).expanduser().resolve()
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    spec = DATASET_SPECS["owner_vehicle_files"]
    records = parse_owner_vehicle_files_xlsx(src)
    stamp = synced_at or beijing_strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "dataset": "owner_vehicle_files",
        "label": spec["label"],
        "synced_at": stamp,
        "snapshot_date": stamp[:10],
        "source_file": src.name,
        "record_count": len(records),
        "records": records,
    }
    dst_xlsx = target_dir / spec["xlsx_file"]
    dst_json = target_dir / spec["json_file"]
    _atomic_copy(src, dst_xlsx, mode=0o600)
    _atomic_write_json(dst_json, payload, mode=0o600, compact=True)
    meta = update_catalog_entry(
        "owner_vehicle_files",
        {
            "status": "ok",
            "synced_at": stamp,
            "snapshot_date": stamp[:10],
            "record_count": len(records),
            "size_bytes": dst_xlsx.stat().st_size,
            "sha256": _sha256_file(dst_xlsx),
            "source_file": src.name,
            "last_error": "",
        },
        data_dir=target_dir,
    )
    return {**meta, "xlsx_path": str(dst_xlsx), "json_path": str(dst_json)}


def publish_owner_customer_info_xlsx(
    xlsx_path: str | Path,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    src = Path(xlsx_path).expanduser().resolve()
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    spec = DATASET_SPECS["owner_customer_info"]
    records = parse_owner_customer_info_xlsx(src)
    stamp = synced_at or beijing_strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "dataset": "owner_customer_info",
        "label": spec["label"],
        "synced_at": stamp,
        "snapshot_date": stamp[:10],
        "source_file": src.name,
        "record_count": len(records),
        "records": records,
    }
    dst_xlsx = target_dir / spec["xlsx_file"]
    dst_json = target_dir / spec["json_file"]
    _atomic_copy(src, dst_xlsx, mode=0o600)
    _atomic_write_json(dst_json, payload, mode=0o600, compact=True)
    meta = update_catalog_entry(
        "owner_customer_info",
        {
            "status": "ok",
            "synced_at": stamp,
            "snapshot_date": stamp[:10],
            "record_count": len(records),
            "size_bytes": dst_xlsx.stat().st_size,
            "sha256": _sha256_file(dst_xlsx),
            "source_file": src.name,
            "last_error": "",
        },
        data_dir=target_dir,
    )
    return {**meta, "xlsx_path": str(dst_xlsx), "json_path": str(dst_json)}


def publish_owner_customer_vehicles_xlsx(
    xlsx_path: str | Path,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    src = Path(xlsx_path).expanduser().resolve()
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    spec = DATASET_SPECS["owner_customer_vehicles"]
    legacy_spec = DATASET_SPECS["customer_vehicle_relations"]
    records = parse_owner_customer_vehicles_xlsx(src)
    stamp = synced_at or beijing_strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "dataset": "owner_customer_vehicles",
        "label": spec["label"],
        "synced_at": stamp,
        "snapshot_date": stamp[:10],
        "source_file": src.name,
        "record_count": len(records),
        "records": records,
    }
    dst_xlsx = target_dir / spec["xlsx_file"]
    dst_json = target_dir / spec["json_file"]
    legacy_xlsx = target_dir / legacy_spec["xlsx_file"]
    _atomic_copy(src, dst_xlsx, mode=0o600)
    _atomic_copy(src, legacy_xlsx, mode=0o600)
    _atomic_write_json(dst_json, payload, mode=0o600, compact=True)
    sha = _sha256_file(dst_xlsx)
    size_b = dst_xlsx.stat().st_size
    entry = {
        "status": "ok",
        "synced_at": stamp,
        "snapshot_date": stamp[:10],
        "record_count": len(records),
        "size_bytes": size_b,
        "sha256": sha,
        "source_file": src.name,
        "last_error": "",
    }
    meta = update_catalog_entry("owner_customer_vehicles", entry, data_dir=target_dir)
    update_catalog_entry("customer_vehicle_relations", entry, data_dir=target_dir)
    return {**meta, "xlsx_path": str(dst_xlsx), "json_path": str(dst_json)}


def publish_customer_vehicles_xlsx(
    xlsx_path: str | Path,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    """向后兼容入口：同步发布 customer_vehicle_relations 与 owner_customer_vehicles。"""
    meta = publish_owner_customer_vehicles_xlsx(
        xlsx_path, data_dir=data_dir, plugin_root=plugin_root, synced_at=synced_at
    )
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    return {**meta, "id": "customer_vehicle_relations", "xlsx_path": str(target_dir / DATASET_SPECS["customer_vehicle_relations"]["xlsx_file"])}


def _should_notify_groups(notify_groups: bool | None, notify_groups_fn: Callable[..., dict[str, Any]] | None) -> bool:
    if notify_groups is False:
        return False
    if os.getenv("MHERO_GROUPS_NOTIFY_DISABLE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return False
    if notify_groups is True or notify_groups_fn is not None:
        return True
    if os.getenv("PYTEST_CURRENT_TEST") and not os.getenv("MHERO_GROUPS_URL", "").strip():
        return False
    return True


def notify_groups_owners_sync(
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    source: str = "dms-weekly",
    reset: bool = True,
    timeout_seconds: float = 180.0,
) -> dict[str, Any]:
    """通知分群系统（m-hero-groups）从最新 DMS 三表执行车主档案全量重置清洗；失败仅记告警，不阻断落盘。"""
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    files: dict[str, str] = {}
    for field_name, ds_id in (
        ("vehicle_files", "owner_vehicle_files"),
        ("customer_info", "owner_customer_info"),
        ("customer_vehicles", "owner_customer_vehicles"),
    ):
        p = target_dir / DATASET_SPECS[ds_id]["xlsx_file"]
        if p.is_file():
            files[field_name] = str(p)

    base = (os.getenv("MHERO_GROUPS_URL") or "http://127.0.0.1:9016").strip().rstrip("/")
    if "/api/v1/" in base:
        base = base.split("/api/v1/", 1)[0].rstrip("/")
    endpoint = f"{base}/api/v1/owners/sync-from-dms"
    token = (os.getenv("MHERO_GROUPS_TOKEN") or "").strip()

    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-MHero-Token"] = token

    body = json.dumps(
        {
            "source": str(source or "dms-weekly"),
            "reset": bool(reset),
            "files": files,
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=float(timeout_seconds)) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw[:300]}
            ok = bool(parsed.get("ok", True)) if isinstance(parsed, dict) else True
            return {"ok": ok, "status": resp.status, "endpoint": endpoint, "response": parsed}
    except urllib.error.HTTPError as exc:
        detail = redact_text(exc.read().decode("utf-8", errors="replace"))[:300]
        print(f"[WARN] notify m-hero-groups owners sync failed (HTTP {exc.code}): {detail}")
        return {"ok": False, "status": exc.code, "endpoint": endpoint, "error": f"HTTP {exc.code}: {detail}"}
    except Exception as exc:  # noqa: BLE001
        err = redact_text(str(exc))[:300]
        print(f"[WARN] notify m-hero-groups owners sync failed: {err}")
        return {"ok": False, "endpoint": endpoint, "error": err}


def import_owner_archives_from_files(
    *,
    vehicle_files: str | Path | None = None,
    customer_info: str | Path | None = None,
    customer_vehicles: str | Path | None = None,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    notify_groups: bool | None = None,
    notify_groups_fn: Callable[..., dict[str, Any]] | None = None,
    source: str = "dms-import",
) -> dict[str, Any]:
    """从本地/上传的 Excel 导入车主与车辆三表至中台快照（0600 权限），并按需自动通知分群系统。"""
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    published: dict[str, Any] = {}
    errors: dict[str, str] = {}

    mapping = (
        ("owner_vehicle_files", vehicle_files, publish_owner_vehicle_files_xlsx),
        ("owner_customer_info", customer_info, publish_owner_customer_info_xlsx),
        ("owner_customer_vehicles", customer_vehicles, publish_owner_customer_vehicles_xlsx),
    )
    provided = [(ds_id, p, fn) for ds_id, p, fn in mapping if p is not None and str(p).strip()]
    if not provided:
        raise ValueError("请至少提供一份有效的数据表格（车辆档案 / 客户信息 / 客户车辆关系）")

    for ds_id, path_val, pub_fn in provided:
        try:
            published[ds_id] = pub_fn(path_val, data_dir=target_dir, plugin_root=plugin_root)
        except Exception as exc:  # noqa: BLE001
            errors[ds_id] = str(exc)

    groups_notify: dict[str, Any] | None = None
    if published and not errors and _should_notify_groups(notify_groups, notify_groups_fn):
        fn = notify_groups_fn or notify_groups_owners_sync
        groups_notify = fn(data_dir=target_dir, plugin_root=plugin_root, source=source, reset=True)

    return {
        "ok": not errors,
        "published": published,
        "errors": errors,
        "groups_notify": groups_notify,
    }


def publish_workbook_dataset(
    dataset_id: str,
    xlsx_path: str | Path,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    synced_at: str | None = None,
) -> dict[str, Any]:
    if dataset_id == "maintenance_reminders":
        return publish_maintenance_reminders_xlsx(
            xlsx_path, data_dir=data_dir, plugin_root=plugin_root, synced_at=synced_at
        )
    if dataset_id == "accident_repair_orders":
        return publish_accident_orders_xlsx(
            xlsx_path, data_dir=data_dir, plugin_root=plugin_root, synced_at=synced_at
        )
    if dataset_id == "owner_vehicle_files":
        return publish_owner_vehicle_files_xlsx(
            xlsx_path, data_dir=data_dir, plugin_root=plugin_root, synced_at=synced_at
        )
    if dataset_id == "owner_customer_info":
        return publish_owner_customer_info_xlsx(
            xlsx_path, data_dir=data_dir, plugin_root=plugin_root, synced_at=synced_at
        )
    if dataset_id == "owner_customer_vehicles":
        return publish_owner_customer_vehicles_xlsx(
            xlsx_path, data_dir=data_dir, plugin_root=plugin_root, synced_at=synced_at
        )
    if dataset_id == "customer_vehicle_relations":
        return publish_customer_vehicles_xlsx(
            xlsx_path, data_dir=data_dir, plugin_root=plugin_root, synced_at=synced_at
        )
    spec = DATASET_SPECS[dataset_id]
    src = Path(xlsx_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"工作簿不存在: {src}")
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    row_count = _count_workbook_rows(src)
    stamp = synced_at or beijing_strftime("%Y-%m-%d %H:%M:%S")
    dst_xlsx = target_dir / spec["xlsx_file"]
    _atomic_copy(src, dst_xlsx)
    meta = update_catalog_entry(
        dataset_id,
        {
            "status": "ok",
            "synced_at": stamp,
            "snapshot_date": stamp[:10],
            "record_count": row_count,
            "size_bytes": dst_xlsx.stat().st_size,
            "sha256": _sha256_file(dst_xlsx),
            "source_file": src.name,
            "last_error": "",
        },
        data_dir=target_dir,
    )
    return {**meta, "xlsx_path": str(dst_xlsx)}


def export_store_regions(
    *,
    reportdb_path: str | Path | None = None,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """从 reportdb 导出门店编码 → 区域映射至数据中台 store_regions.json。"""
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    if reportdb_path is not None:
        db_file = Path(reportdb_path).expanduser()
    else:
        try:
            from reportdb import config as rdb_config

            db_file = rdb_config.db_path()
        except Exception:
            root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
            db_file = root / "data" / "reportdb" / "reportdb.sqlite3"

    regions: dict[str, str] = {}
    if db_file.is_file():
        try:
            conn = sqlite3.connect("file:" + quote(str(db_file.resolve())) + "?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT code, region FROM stores ORDER BY active DESC, code ASC"
                ).fetchall()
            finally:
                conn.close()
            for code, region in rows:
                k = str(code or "").strip().upper()
                v = str(region or "").strip()
                if k and v and k not in regions:
                    regions[k] = v
        except sqlite3.Error:
            regions = {}

    sg_regions = _collect_store_groups_regions()
    if sg_regions:
        # 门店关联标准映射优先，保留仅存在于 reportdb 的门店条目
        merged = dict(regions)
        merged.update(sg_regions)
        regions = merged

    if not regions:
        return {"ok": False, "record_count": 0}

    stamp = beijing_strftime("%Y-%m-%d %H:%M:%S")
    spec = DATASET_SPECS["store_regions"]
    payload = {
        "dataset": "store_regions",
        "label": spec["label"],
        "synced_at": stamp,
        "snapshot_date": stamp[:10],
        "record_count": len(regions),
        "regions": regions,
    }
    dst_json = target_dir / spec["json_file"]
    _atomic_write_json(dst_json, payload)
    meta = update_catalog_entry(
        "store_regions",
        {
            "status": "ok",
            "synced_at": stamp,
            "snapshot_date": stamp[:10],
            "record_count": len(regions),
            "size_bytes": dst_json.stat().st_size,
            "last_error": "",
        },
        data_dir=target_dir,
    )
    return {"ok": True, **meta, "json_path": str(dst_json)}


def publish_from_district_download(
    download_dir: str | Path,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """将区域报表 download/ 目录下的 7 份 DMS 原始工作簿发布到数据中台。"""
    src_dir = Path(download_dir).expanduser().resolve()
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    published: dict[str, Any] = {}
    errors: dict[str, str] = {}

    if src_dir.is_dir():
        candidates = sorted(
            [
                p
                for p in src_dir.glob("*.xlsx")
                if p.is_file() and not p.name.startswith("~$") and not p.name.startswith(".")
            ],
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
        for ds_id, spec in DATASET_SPECS.items():
            prefixes = spec.get("download_prefixes") or ()
            if not prefixes or ds_id in {
                "accident_repair_orders",
                "customer_vehicle_relations",
                "owner_vehicle_files",
                "owner_customer_info",
                "owner_customer_vehicles",
            }:
                continue
            matched = next(
                (p for p in candidates if any(p.name.startswith(pfx) for pfx in prefixes)),
                None,
            )
            if matched is None:
                continue
            mtime_str = datetime.fromtimestamp(matched.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            try:
                published[ds_id] = publish_workbook_dataset(
                    ds_id,
                    matched,
                    data_dir=target_dir,
                    plugin_root=plugin_root,
                    synced_at=mtime_str,
                )
            except Exception as exc:  # noqa: BLE001
                errors[ds_id] = str(exc)

    try:
        sr = export_store_regions(data_dir=target_dir, plugin_root=plugin_root)
        if sr.get("ok"):
            published["store_regions"] = sr
    except Exception as exc:  # noqa: BLE001
        errors["store_regions"] = str(exc)

    return {"ok": not errors, "published": published, "errors": errors}


def seed_from_existing_dirs(
    dirs: list[str | Path],
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    """从现有下载目录迁移最新一份 DMS 工作簿到数据中台（仅在目标尚未更新或源文件更新时导入）。"""
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    seeded: dict[str, Any] = {}
    errors: dict[str, str] = {}

    all_xlsx: list[Path] = []
    for raw_d in dirs:
        d = Path(raw_d).expanduser()
        if not d.is_dir():
            continue
        for p in d.glob("*.xlsx"):
            if p.is_file() and not p.name.startswith("~$") and not p.name.startswith("."):
                all_xlsx.append(p)
    all_xlsx.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    for ds_id, spec in DATASET_SPECS.items():
        prefixes = spec.get("download_prefixes") or ()
        if not prefixes:
            continue
        matched = next(
            (p for p in all_xlsx if any(p.name.startswith(pfx) for pfx in prefixes)),
            None,
        )
        if matched is None:
            continue
        mtime_str = datetime.fromtimestamp(matched.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        try:
            seeded[ds_id] = publish_workbook_dataset(
                ds_id,
                matched,
                data_dir=target_dir,
                plugin_root=plugin_root,
                synced_at=mtime_str,
            )
        except Exception as exc:  # noqa: BLE001
            errors[ds_id] = str(exc)

    try:
        sr = export_store_regions(data_dir=target_dir, plugin_root=plugin_root)
        if sr.get("ok"):
            seeded["store_regions"] = sr
    except Exception as exc:  # noqa: BLE001
        errors["store_regions"] = str(exc)

    return {"ok": not errors, "seeded": seeded, "errors": errors}


# ------------------------------------------------------------------ 数据读取
def read_dataset_json(
    dataset_id: str,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any] | None:
    if dataset_id not in DATASET_SPECS:
        return None
    spec = DATASET_SPECS[dataset_id]
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    if spec["json_file"]:
        path = target_dir / spec["json_file"]
        if not path.is_file():
            if dataset_id == "store_regions":
                sg_regions = _collect_store_groups_regions()
                if sg_regions:
                    stamp = beijing_strftime("%Y-%m-%d %H:%M:%S")
                    return {
                        "dataset": "store_regions",
                        "label": spec["label"],
                        "synced_at": stamp,
                        "snapshot_date": stamp[:10],
                        "record_count": len(sg_regions),
                        "regions": sg_regions,
                    }
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            if dataset_id == "maintenance_reminders" and isinstance(payload.get("records"), list):
                payload = dict(payload)
                recs = apply_store_groups_to_records(payload["records"]) if _sg_available() else list(payload["records"])
                payload["records"] = [_sanitize_maintenance_record(r) for r in recs]
            elif dataset_id == "accident_repair_orders" and isinstance(payload.get("records"), list):
                payload = dict(payload)
                recs = apply_store_groups_to_records(payload["records"]) if _sg_available() else list(payload["records"])
                payload["records"] = [_sanitize_accident_record(r) for r in recs]
            elif dataset_id == "owner_vehicle_files" and isinstance(payload.get("records"), list):
                payload = dict(payload)
                recs = apply_store_groups_to_owner_vehicle_records(payload["records"]) if _sg_available() else list(payload["records"])
                payload["records"] = [_sanitize_owner_vf_record(r) for r in recs]
            elif dataset_id == "owner_customer_info" and isinstance(payload.get("records"), list):
                payload = dict(payload)
                payload["records"] = [_sanitize_owner_ci_record_phones(r) for r in payload["records"]]
            elif dataset_id in {"owner_customer_vehicles", "customer_vehicle_relations"} and isinstance(payload.get("records"), list):
                payload = dict(payload)
                recs = [_sanitize_owner_cv_record_phones(r) for r in payload["records"]]
                if _sg_available():
                    recs = apply_store_groups_to_owner_cv_records(recs)
                payload["records"] = recs
            elif dataset_id == "store_regions":
                sg_regions = _collect_store_groups_regions()
                if sg_regions:
                    merged = dict(payload.get("regions") or {})
                    merged.update(sg_regions)
                    payload = dict(payload)
                    payload["regions"] = merged
                    payload["record_count"] = len(merged)
        return payload
    cat = load_catalog(data_dir=target_dir)
    meta = cat["datasets"].get(dataset_id)
    return meta if (meta and meta.get("ready")) else None


def get_dataset_xlsx_path(
    dataset_id: str,
    *,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
) -> Path | None:
    if dataset_id not in DATASET_SPECS:
        return None
    spec = DATASET_SPECS[dataset_id]
    if not spec["xlsx_file"]:
        return None
    target_dir = data_dir or get_dms_data_dir(plugin_root)
    path = target_dir / spec["xlsx_file"]
    return path if path.is_file() else None


def _is_fresh_within(synced_at: str, max_age_minutes: float) -> bool:
    if not synced_at or max_age_minutes <= 0:
        return False
    try:
        dt = datetime.strptime(synced_at[:19], "%Y-%m-%d %H:%M:%S")
        age_sec = (beijing_now().replace(tzinfo=None) - dt).total_seconds()
        return 0 <= age_sec <= max_age_minutes * 60.0
    except ValueError:
        return False


# ------------------------------------------------------------------ 统一同步执行器（带重试恢复与互斥）
def _run_with_retry(
    crawl_fn: Callable[[], dict[str, Any]],
    *,
    plugin_root: Path,
    max_attempts: int | None = None,
    retry_backoff_seconds: float | None = None,
    recover: Callable[[Path], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    attempts = resolve_max_attempts(max_attempts)
    backoff = resolve_backoff_seconds(retry_backoff_seconds)
    recover_fn = recover if recover is not None else recover_dms_session
    last_res: dict[str, Any] = {}

    for attempt in range(1, attempts + 1):
        try:
            res = crawl_fn()
        except Exception as exc:
            res = {"status": "fatal_error", "error": format_crawl_error(exc)}
        if not isinstance(res, dict):
            res = {"status": "fatal_error", "error": "empty crawl result"}
        res["attempt"] = attempt
        last_res = res
        status = str(res.get("status") or "")
        if status in {"ok", "retried_ok", "partial", "dry_run"}:
            return res

        if not will_retry_crawl(attempt=attempt, max_attempts=attempts, crawl=res):
            return res

        try:
            rec = recover_fn(plugin_root)
        except Exception as exc:
            rec = {"ok": False, "action": "recover", "status": "error", "detail": format_crawl_error(exc)}
        res["recovery"] = rec
        if not should_retry_after_recovery(
            crawl=res, recovery=rec, attempt=attempt, max_attempts=attempts
        ):
            return res
        if backoff > 0:
            time.sleep(backoff)

    return last_res


def sync_dataset(
    dataset: str,
    *,
    days: int = 30,
    year: int | None = None,
    quarter: int | None = None,
    notify_feishu: bool | None = None,
    notify_groups: bool | None = None,
    schedule_id: str | None = None,
    if_stale_minutes: float = 0.0,
    lock_timeout_seconds: float = 600.0,
    data_dir: Path | None = None,
    plugin_root: Path | None = None,
    max_attempts: int | None = None,
    retry_backoff_seconds: float | None = None,
    recover: Callable[[Path], dict[str, Any]] | None = None,
    crawl_reminders_fn: Callable[..., dict[str, Any]] | None = None,
    crawl_accident_fn: Callable[..., dict[str, Any]] | None = None,
    crawl_customer_vehicles_fn: Callable[..., dict[str, Any]] | None = None,
    crawl_owner_fn: Callable[..., dict[str, Any]] | None = None,
    notify_groups_fn: Callable[..., dict[str, Any]] | None = None,
    run_district_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """统一执行指定数据集（或全量）DMS 同步并发布到中台目录。"""
    valid = {
        "maintenance_reminders",
        "accident_repair_orders",
        "customer_vehicle_relations",
        "owner_vehicle_files",
        "owner_customer_info",
        "owner_customer_vehicles",
        "owner_archives",
        "district_reports",
        "all",
    }
    if dataset not in valid:
        raise ValueError(f"不支持的数据同步类型: {dataset}")

    root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
    target_dir = data_dir or get_dms_data_dir(root)

    with acquire_hub_sync_lock(target_dir, timeout_seconds=lock_timeout_seconds):
        # 拿到互斥锁后二次检查新鲜度，避免并发等待后重复访问 DMS
        if if_stale_minutes > 0 and dataset in DATASET_SPECS:
            cat = load_catalog(data_dir=target_dir, plugin_root=root)
            cur = cat["datasets"].get(dataset) or {}
            if cur.get("ready") and _is_fresh_within(str(cur.get("synced_at") or ""), if_stale_minutes):
                return {
                    "ok": True,
                    "dataset": dataset,
                    "reused_fresh": True,
                    "meta": cur,
                }

        if dataset == "maintenance_reminders":
            if crawl_reminders_fn is None:
                from crawl_maintenance_reminder import crawl as _crawl_rem

                crawl_reminders_fn = _crawl_rem

            out_dir = root / "download" / "reminders"
            out_dir.mkdir(parents=True, exist_ok=True)
            res = _run_with_retry(
                lambda: crawl_reminders_fn(
                    output_dir=out_dir, schedule_id=schedule_id, plugin_root=root
                ),
                plugin_root=root,
                max_attempts=max_attempts,
                retry_backoff_seconds=retry_backoff_seconds,
                recover=recover,
            )
            file_str = str(res.get("file") or "")
            if res.get("status") in {"ok", "retried_ok"} and file_str and Path(file_str).is_file():
                # 同步回写一份到 download/ 供同日区域报表按需重算复用
                dl_dir = root / "download"
                dl_dir.mkdir(parents=True, exist_ok=True)
                _atomic_copy(Path(file_str), dl_dir / Path(file_str).name)
                meta = publish_maintenance_reminders_xlsx(
                    file_str, data_dir=target_dir, plugin_root=root
                )
                return {"ok": True, "dataset": dataset, "crawl": res, "meta": meta}

            err = redact_text(str(res.get("error") or res.get("status") or "保养提醒同步失败"))[:300]
            update_catalog_entry(
                "maintenance_reminders",
                {"last_error": err, "last_attempt_at": beijing_strftime("%Y-%m-%d %H:%M:%S")},
                data_dir=target_dir,
            )
            return {"ok": False, "dataset": dataset, "error": err, "crawl": res}

        if dataset == "accident_repair_orders":
            if crawl_accident_fn is None:
                from crawl_accident_orders import crawl as _crawl_acc

                crawl_accident_fn = _crawl_acc

            out_dir = root / "download" / "accident_orders"
            out_dir.mkdir(parents=True, exist_ok=True)
            res = _run_with_retry(
                lambda: crawl_accident_fn(
                    days=days, output_dir=out_dir, schedule_id=schedule_id, plugin_root=root
                ),
                plugin_root=root,
                max_attempts=max_attempts,
                retry_backoff_seconds=retry_backoff_seconds,
                recover=recover,
            )
            file_str = str(res.get("file") or "")
            if res.get("status") in {"ok", "retried_ok"} and file_str and Path(file_str).is_file():
                meta = publish_accident_orders_xlsx(
                    file_str, data_dir=target_dir, plugin_root=root
                )
                return {"ok": True, "dataset": dataset, "crawl": res, "meta": meta}

            err = redact_text(str(res.get("error") or res.get("status") or "事故维修工单同步失败"))[:300]
            update_catalog_entry(
                "accident_repair_orders",
                {"last_error": err, "last_attempt_at": beijing_strftime("%Y-%m-%d %H:%M:%S")},
                data_dir=target_dir,
            )
            return {"ok": False, "dataset": dataset, "error": err, "crawl": res}

        if dataset in OWNER_ARCHIVE_DATASETS:
            if crawl_owner_fn is None:
                from crawl_owner_archives import crawl_dataset as _crawl_owner_ds

                crawl_owner_fn = _crawl_owner_ds

            out_dir = root / "download" / dataset
            out_dir.mkdir(parents=True, exist_ok=True)
            res = _run_with_retry(
                lambda: crawl_owner_fn(
                    dataset, output_dir=out_dir, schedule_id=schedule_id, plugin_root=root
                ),
                plugin_root=root,
                max_attempts=max_attempts,
                retry_backoff_seconds=retry_backoff_seconds,
                recover=recover,
            )
            file_str = str(res.get("file") or "")
            if res.get("status") in {"ok", "retried_ok"} and file_str and Path(file_str).is_file():
                meta = publish_workbook_dataset(
                    dataset, file_str, data_dir=target_dir, plugin_root=root
                )
                groups_notify = None
                if _should_notify_groups(notify_groups, notify_groups_fn):
                    all_three_ready = all(
                        (target_dir / DATASET_SPECS[d]["xlsx_file"]).is_file()
                        for d in OWNER_ARCHIVE_DATASETS
                    )
                    if all_three_ready:
                        fn = notify_groups_fn or notify_groups_owners_sync
                        groups_notify = fn(
                            data_dir=target_dir,
                            plugin_root=root,
                            source=f"dms-{dataset}",
                            reset=True,
                        )
                return {
                    "ok": True,
                    "dataset": dataset,
                    "crawl": res,
                    "meta": meta,
                    "groups_notify": groups_notify,
                }

            label = DATASET_SPECS[dataset]["label"]
            err = redact_text(str(res.get("error") or res.get("status") or f"{label}同步失败"))[:300]
            update_catalog_entry(
                dataset,
                {"last_error": err, "last_attempt_at": beijing_strftime("%Y-%m-%d %H:%M:%S")},
                data_dir=target_dir,
            )
            return {"ok": False, "dataset": dataset, "error": err, "crawl": res}

        if dataset == "owner_archives":
            if crawl_owner_fn is None:
                from crawl_owner_archives import crawl_dataset as _crawl_owner_ds

                crawl_owner_fn = _crawl_owner_ds

            results_map: dict[str, Any] = {}
            errors_list: list[str] = []
            for ds_id in OWNER_ARCHIVE_DATASETS:
                out_dir = root / "download" / ds_id
                out_dir.mkdir(parents=True, exist_ok=True)
                ds_res = _run_with_retry(
                    lambda d=ds_id, od=out_dir: crawl_owner_fn(
                        d, output_dir=od, schedule_id=schedule_id or "owner-archives-weekly", plugin_root=root
                    ),
                    plugin_root=root,
                    max_attempts=max_attempts,
                    retry_backoff_seconds=retry_backoff_seconds,
                    recover=recover,
                )
                file_str = str(ds_res.get("file") or "")
                if ds_res.get("status") in {"ok", "retried_ok"} and file_str and Path(file_str).is_file():
                    meta = publish_workbook_dataset(
                        ds_id, file_str, data_dir=target_dir, plugin_root=root
                    )
                    results_map[ds_id] = {"ok": True, "crawl": ds_res, "meta": meta}
                else:
                    label = DATASET_SPECS[ds_id]["label"]
                    err = redact_text(str(ds_res.get("error") or ds_res.get("status") or f"{label}同步失败"))[:300]
                    update_catalog_entry(
                        ds_id,
                        {"last_error": err, "last_attempt_at": beijing_strftime("%Y-%m-%d %H:%M:%S")},
                        data_dir=target_dir,
                    )
                    results_map[ds_id] = {"ok": False, "crawl": ds_res, "error": err}
                    errors_list.append(f"{label}：{err}")

            all_ok = len(errors_list) == 0
            groups_notify = None
            if all_ok and _should_notify_groups(notify_groups, notify_groups_fn):
                fn = notify_groups_fn or notify_groups_owners_sync
                groups_notify = fn(
                    data_dir=target_dir,
                    plugin_root=root,
                    source="dms-weekly" if schedule_id else "dms-manual",
                    reset=True,
                )

            total_rows = sum(
                int((results_map.get(d, {}).get("meta") or {}).get("record_count") or 0)
                for d in OWNER_ARCHIVE_DATASETS
            )
            return {
                "ok": all_ok,
                "dataset": "owner_archives",
                "datasets": results_map,
                "meta": {"record_count": total_rows},
                "groups_notify": groups_notify,
                "error": "；".join(errors_list),
            }

        if dataset == "customer_vehicle_relations":
            if crawl_customer_vehicles_fn is None:
                from crawl_customer_vehicles import crawl as _crawl_cv

                crawl_customer_vehicles_fn = _crawl_cv

            out_dir = root / "download" / "customer_vehicles"
            out_dir.mkdir(parents=True, exist_ok=True)
            res = _run_with_retry(
                lambda: crawl_customer_vehicles_fn(
                    output_dir=out_dir, schedule_id=schedule_id, plugin_root=root
                ),
                plugin_root=root,
                max_attempts=max_attempts,
                retry_backoff_seconds=retry_backoff_seconds,
                recover=recover,
            )
            file_str = str(res.get("file") or "")
            if res.get("status") in {"ok", "retried_ok"} and file_str and Path(file_str).is_file():
                meta = publish_customer_vehicles_xlsx(
                    file_str, data_dir=target_dir, plugin_root=root
                )
                return {"ok": True, "dataset": dataset, "crawl": res, "meta": meta}

            err = redact_text(str(res.get("error") or res.get("status") or "客户车辆关系同步失败"))[:300]
            update_catalog_entry(
                "customer_vehicle_relations",
                {"last_error": err, "last_attempt_at": beijing_strftime("%Y-%m-%d %H:%M:%S")},
                data_dir=target_dir,
            )
            return {"ok": False, "dataset": dataset, "error": err, "crawl": res}

        if dataset == "district_reports":
            if run_district_fn is None:
                from run_pipeline import run_pipeline as _run_dist

                run_district_fn = _run_dist

            skip_notify = None if notify_feishu is None else (not bool(notify_feishu))
            res = run_district_fn(
                year=year,
                quarter=quarter,
                skip_crawl=False,
                skip_notify=skip_notify,
                max_attempts=max_attempts,
                retry_backoff_seconds=retry_backoff_seconds,
                recover=recover,
            )
            ok = res.get("status") == "ok"
            pub = publish_from_district_download(
                root / "download", data_dir=target_dir, plugin_root=root
            )
            return {
                "ok": ok,
                "dataset": dataset,
                "pipeline": res,
                "published": pub,
                "error": "" if ok else str(res.get("error") or res.get("status") or ""),
            }

        # dataset == "all"
        r1 = sync_dataset(
            "district_reports",
            year=year,
            quarter=quarter,
            notify_feishu=notify_feishu,
            data_dir=target_dir,
            plugin_root=root,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
            recover=recover,
            run_district_fn=run_district_fn,
        ) if False else None  # Avoid re-entering lock; execute inline below

        if run_district_fn is None:
            from run_pipeline import run_pipeline as _run_dist

            run_district_fn = _run_dist
        if crawl_accident_fn is None:
            from crawl_accident_orders import crawl as _crawl_acc

            crawl_accident_fn = _crawl_acc

        skip_notify = None if notify_feishu is None else (not bool(notify_feishu))
        dist_res = run_district_fn(
            year=year,
            quarter=quarter,
            skip_crawl=False,
            skip_notify=skip_notify,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
            recover=recover,
        )
        pub_dist = publish_from_district_download(
            root / "download", data_dir=target_dir, plugin_root=root
        )

        acc_out = root / "download" / "accident_orders"
        acc_crawl = _run_with_retry(
            lambda: crawl_accident_fn(
                days=days, output_dir=acc_out, schedule_id=schedule_id, plugin_root=root
            ),
            plugin_root=root,
            max_attempts=max_attempts,
            retry_backoff_seconds=retry_backoff_seconds,
            recover=recover,
        )
        acc_file = str(acc_crawl.get("file") or "")
        acc_ok = False
        acc_meta: dict[str, Any] = {}
        if acc_crawl.get("status") in {"ok", "retried_ok"} and acc_file and Path(acc_file).is_file():
            acc_meta = publish_accident_orders_xlsx(
                acc_file, data_dir=target_dir, plugin_root=root
            )
            acc_ok = True
        else:
            acc_err = redact_text(str(acc_crawl.get("error") or acc_crawl.get("status") or "事故维修工单同步失败"))[:300]
            update_catalog_entry(
                "accident_repair_orders",
                {"last_error": acc_err, "last_attempt_at": beijing_strftime("%Y-%m-%d %H:%M:%S")},
                data_dir=target_dir,
            )

        all_ok = (dist_res.get("status") == "ok") and acc_ok
        errors = [
            e
            for e in (
                "" if dist_res.get("status") == "ok" else str(dist_res.get("error") or dist_res.get("status") or ""),
                "" if acc_ok else str(acc_crawl.get("error") or acc_crawl.get("status") or ""),
            )
            if e
        ]
        return {
            "ok": all_ok,
            "dataset": "all",
            "district_reports": dist_res,
            "published": pub_dist,
            "accident_repair_orders": {"ok": acc_ok, "crawl": acc_crawl, "meta": acc_meta},
            "error": "；".join(errors),
        }
