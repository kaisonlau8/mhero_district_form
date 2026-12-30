"""同步「猛士联络人」特约店目录（兼容旧多维表格），并读写本系统全国收件人。"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from feishu_im import BASE_URL, cached_open_id, get_tenant_token, resolve_phone_to_open_id
from time_utils import beijing_strftime

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PLUGIN_ROOT / ".env")

DIRECTORY_PATH = PLUGIN_ROOT / "data" / "store_directory.json"
NATIONAL_PATH = PLUGIN_ROOT / "config" / "national_recipients.json"
SYNC_STATE_PATH = PLUGIN_ROOT / ".runtime" / "directory-sync-state.json"


def _contacts_config() -> tuple[str, str, str]:
    url = os.getenv("MHERO_CONTACTS_URL", "").strip().rstrip("/")
    token = os.getenv("MHERO_CONTACTS_TOKEN", "").strip()
    export_file = os.getenv("MHERO_CONTACTS_EXPORT_PATH", "").strip()
    return url, token, export_file


def contacts_configured() -> bool:
    url, _, export_file = _contacts_config()
    return bool(url or export_file)


def _directory_config() -> tuple[str, str, str]:
    app_token = os.getenv("DIRECTORY_BITABLE_APP_TOKEN", "").strip()
    table_id = os.getenv("DIRECTORY_TABLE_ID", "").strip()
    view_id = os.getenv("DIRECTORY_VIEW_ID", "").strip()
    if not app_token or not table_id:
        raise RuntimeError("缺少 MHERO_CONTACTS_URL / MHERO_CONTACTS_EXPORT_PATH（或旧 DIRECTORY_BITABLE_* 配置）")
    return app_token, table_id, view_id


def _field_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        return "".join(part for part in (_field_text(item) for item in value) if part).strip()
    if isinstance(value, dict):
        for key in ("text", "name", "en_name"):
            if value.get(key):
                return str(value.get(key)).strip()
    return str(value).strip()


_HUAZHONG_ALIASES = frozenset({
    "华中1区", "华中2区", "华中一区", "华中二区",
    "华中1", "华中2", "华中一", "华中二",
})


def normalize_region(value: Any) -> str:
    """目录区域：去空白后精确匹配合并别名，统一写成「华中区」；其它区域原样保留。"""
    raw = _field_text(value)
    if re.sub(r"\s+", "", raw) in _HUAZHONG_ALIASES:
        return "华中区"
    return raw


def _normalize_phone(value: Any) -> str:
    phone = _field_text(value).replace("+86-", "").replace("+86", "").replace(" ", "").replace("-", "")
    if phone.endswith(".0") and phone[:-2].isdigit():
        phone = phone[:-2]
    return phone


def _parse_user(value: Any) -> tuple[str, str]:
    items = value if isinstance(value, list) else ([value] if isinstance(value, dict) else [])
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("en_name") or "").strip()
        open_id = str(item.get("id") or item.get("open_id") or "").strip()
        if name or open_id:
            return name, open_id
    return "", ""


_MANAGER_NAME_FIELD = re.compile(r"^门店售后业务负责人([1-4])?$")
_MANAGER_PHONE_FIELD = re.compile(r"^售后业务负责人手机号([1-4])?$")


def _manager_slots(fields: dict[str, Any]) -> list[dict[str, str]]:
    """解析 1..4 号售后业务负责人（兼容无编号旧字段，视为 1 号），按槽位顺序去重。

    字段名忽略空白（「门店售后业务负责人 1」=「门店售后业务负责人1」），同名别名取非空值。
    1 号槽位：编号字段（人或手机号任一非空）整体优先；编号字段全空时才整体使用旧字段，
    不把两个人的姓名/open_id/手机号拼在一起。
    去重键：有 open_id 用 open_id，否则用姓名；重复时把缺的手机号/open_id 补到先出现的那条上。
    """
    users: dict[tuple[int, bool], tuple[str, str]] = {}
    phones: dict[tuple[int, bool], str] = {}
    for raw_key, value in (fields or {}).items():
        key = re.sub(r"\s+", "", str(raw_key or ""))
        m = _MANAGER_NAME_FIELD.match(key)
        if m:
            slot_key = (int(m.group(1) or 1), bool(m.group(1)))
            name, open_id = _parse_user(value)
            if (name or open_id) and slot_key not in users:
                users[slot_key] = (name, open_id)
            continue
        m = _MANAGER_PHONE_FIELD.match(key)
        if m:
            slot_key = (int(m.group(1) or 1), bool(m.group(1)))
            phone = _normalize_phone(value)
            if phone and slot_key not in phones:
                phones[slot_key] = phone
    managers: list[dict[str, str]] = []
    index: dict[str, dict[str, str]] = {}
    for slot in range(1, 5):
        numbered = (slot, True)
        use = numbered
        if slot == 1 and numbered not in users and numbered not in phones:
            use = (1, False)
        name, open_id = users.get(use, ("", ""))
        phone = phones.get(use, "")
        if not name and not open_id and not phone:
            continue
        dedupe_key = open_id or name
        if dedupe_key and dedupe_key in index:
            kept = index[dedupe_key]
            kept["phone"] = kept["phone"] or phone
            kept["open_id"] = kept["open_id"] or open_id
            kept["name"] = kept["name"] or name
            continue
        person = {"name": name, "phone": phone, "open_id": open_id}
        if dedupe_key:
            index[dedupe_key] = person
        managers.append(person)
    return managers


def _fetch_records() -> list[dict]:
    app_token, table_id, view_id = _directory_config()
    records: list[dict] = []
    page_token = ""
    while True:
        params = {"page_size": "500", "user_id_type": "open_id"}
        if view_id:
            params["view_id"] = view_id
        if page_token:
            params["page_token"] = page_token
        query = urllib.parse.urlencode(params)
        req = urllib.request.Request(
            f"{BASE_URL}/bitable/v1/apps/{app_token}/tables/{table_id}/records?{query}",
            headers={"Authorization": f"Bearer {get_tenant_token()}"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        if int(payload.get("code") or 0) != 0:
            raise RuntimeError(f"拉取门店联系人失败: {payload.get('msg') or payload}")
        data = payload.get("data") or {}
        for item in data.get("items") or []:
            records.append(item.get("fields") or {})
        if not data.get("has_more"):
            break
        page_token = data.get("page_token") or ""
        if not page_token:
            break
    return records


def load_directory() -> dict:
    if not DIRECTORY_PATH.exists():
        return {"stores": [], "regions": []}
    try:
        data = json.loads(DIRECTORY_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {"stores": [], "regions": []}
    return data if isinstance(data, dict) else {"stores": [], "regions": []}


def load_sync_state() -> dict:
    if not SYNC_STATE_PATH.exists():
        return {}
    try:
        data = json.loads(SYNC_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _fetch_contacts_payload() -> dict[str, Any]:
    url, token, export_file = _contacts_config()
    http_err: Exception | None = None
    if url:
        headers = {"X-MHero-Token": token} if token else {}
        endpoint = url if url.endswith("/api/v1/directory") else f"{url}/api/v1/directory"
        try:
            req = urllib.request.Request(endpoint, headers=headers)
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("stores"), list):
                return payload
            raise RuntimeError("猛士联络人接口返回格式异常")
        except Exception as exc:  # noqa: BLE001
            http_err = exc
    if export_file:
        path = Path(export_file)
        if path.exists():
            payload = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(payload, dict) and isinstance(payload.get("stores"), list):
                return payload
            raise RuntimeError(f"猛士联络人导出文件格式异常: {path}")
        if http_err is None:
            raise RuntimeError(f"猛士联络人导出文件不存在: {path}")
    if http_err is not None:
        raise RuntimeError(f"从猛士联络人拉取联系人失败: {http_err}") from http_err
    raise RuntimeError("未配置 MHERO_CONTACTS_URL 或 MHERO_CONTACTS_EXPORT_PATH")


def _load_groups_snapshot() -> dict[str, Any]:
    """可选读取「门店与用户分群（m-hero-groups）」快照，为门店目录补充统一分群与旧店别名。

    优先经由全平台共享 `mhero_auth.store_groups.load_snapshot()`（支持按文件 mtime/size 零延迟热重载与 HTTP 15s TTL 回退）；
    离线或共享模块缺失时回退到本地环境变量读取。
    """
    try:
        from mhero_auth import store_groups as _sg  # type: ignore

        snap = _sg.load_snapshot()
        if isinstance(snap, dict) and isinstance(snap.get("stores"), list):
            return snap
        return {}
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        pass
    export_file = os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip()
    if export_file:
        path = Path(export_file).expanduser()
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("stores"), list):
                    return data
            except Exception:  # noqa: BLE001
                pass
    url = os.getenv("MHERO_GROUPS_URL", "").strip().rstrip("/")
    if url:
        endpoint = url if url.endswith("/api/v1/export") else f"{url}/api/v1/export"
        token = os.getenv("MHERO_GROUPS_TOKEN", "").strip()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            req = urllib.request.Request(endpoint, headers=headers)
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if isinstance(data, dict) and isinstance(data.get("stores"), list):
                return data
        except Exception:  # noqa: BLE001
            pass
    return {}


def fetch_contacts_stores() -> tuple[list[dict], list[str]]:
    payload = _fetch_contacts_payload()
    groups_snap = _load_groups_snapshot()
    groups_by_code = {
        _field_text(s.get("code")): s
        for s in (groups_snap.get("stores") or [])
        if isinstance(s, dict) and _field_text(s.get("code"))
    }
    stores: list[dict] = []
    missing: list[str] = []
    for raw in payload.get("stores") or []:
        if not isinstance(raw, dict):
            continue
        if str(raw.get("status") or "active").strip().lower() == "retired":
            continue
        code = _field_text(raw.get("code"))
        if not code:
            continue
        name = _field_text(raw.get("name"))
        sup_raw = raw.get("supervisor") if isinstance(raw.get("supervisor"), dict) else {}
        sup = {
            "name": _field_text(sup_raw.get("name")),
            "phone": _normalize_phone(sup_raw.get("phone")),
            "open_id": _field_text(sup_raw.get("open_id")),
        }
        raw_mgrs = raw.get("service_managers")
        if not isinstance(raw_mgrs, list):
            single = raw.get("service_manager")
            raw_mgrs = [single] if isinstance(single, dict) else []
        managers = []
        for item in raw_mgrs:
            if not isinstance(item, dict):
                continue
            person = {
                "name": _field_text(item.get("name")),
                "phone": _normalize_phone(item.get("phone")),
                "open_id": _field_text(item.get("open_id")),
            }
            if person["name"] or person["phone"] or person["open_id"]:
                managers.append(person)
        if not managers:
            missing.append(f"{code} {name}".strip())
        g_meta = groups_by_code.get(code) or {}
        stores.append(
            {
                "code": code,
                "name": name,
                "region": normalize_region(raw.get("region")),
                "province": _field_text(raw.get("province")),
                "city": _field_text(raw.get("city")),
                "district": _field_text(raw.get("district")),
                "aliases": list(g_meta.get("aliases") or []),
                "segments": list(g_meta.get("segments") or []),
                "supervisor": sup,
                "service_manager": dict(managers[0]) if managers else {"name": "", "phone": "", "open_id": ""},
                "service_managers": managers,
            }
        )
    return stores, missing


def sync_directory() -> dict:
    if contacts_configured():
        stores, missing = fetch_contacts_stores()
        record_count = len(stores)
        source = "m-hero-contacts"
    else:
        records = _fetch_records()
        stores = []
        missing = []
        for fields in records:
            code = _field_text(fields.get("店代码") or fields.get("门店编码"))
            if not code:
                continue
            sup_name, sup_open_id = _parse_user(fields.get("督导"))
            managers = _manager_slots(fields)
            name = _field_text(fields.get("店名称") or fields.get("门店名称"))
            if not managers:
                missing.append(f"{code} {name}".strip())
            stores.append(
                {
                    "code": code,
                    "name": name,
                    "region": normalize_region(fields.get("区域")),
                    "province": _field_text(fields.get("门店省")),
                    "city": _field_text(fields.get("门店市")),
                    "district": _field_text(fields.get("门店区")),
                    "supervisor": {
                        "name": sup_name,
                        "phone": _normalize_phone(fields.get("督导手机号")),
                        "open_id": sup_open_id,
                    },
                    "service_manager": dict(managers[0]) if managers else {"name": "", "phone": "", "open_id": ""},
                    "service_managers": managers,
                }
            )
        record_count = len(records)
        source = "bitable"
    if not stores:
        raise RuntimeError("猛士联络人未返回有效门店")
    regions = sorted({item["region"] for item in stores if item.get("region")})
    groups_snap = _load_groups_snapshot()
    synced_at = beijing_strftime("%Y-%m-%d %H:%M:%S")
    DIRECTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    dir_payload: dict[str, Any] = {
        "synced_at": synced_at,
        "source": source,
        "stores": stores,
        "regions": regions,
    }
    if groups_snap:
        dir_payload["segments"] = groups_snap.get("segments") or []
    DIRECTORY_PATH.write_text(
        json.dumps(dir_payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    for label in missing:
        print(f"[directory-sync] 无售后负责人: {label}")
    result = {
        "ok": True,
        "source": source,
        "synced_at": synced_at,
        "record_count": record_count,
        "store_count": len(stores),
        "region_count": len(regions),
        "missing_manager_count": len(missing),
    }
    SYNC_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    SYNC_STATE_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[directory-sync] 来源={source} 门店 {result['store_count']} 家，区域 {result['region_count']} 个")
    return result


def load_national_recipients(*, include_disabled: bool = False) -> list[dict]:
    from reportdb.recipients import (
        load_active_national_recipients,
        load_national_recipients_all,
    )

    if include_disabled:
        return load_national_recipients_all(path=NATIONAL_PATH)
    return load_active_national_recipients(path=NATIONAL_PATH)


def save_national_recipients(items: list[dict], *, resolve: bool = True) -> list[dict]:
    from reportdb.recipients import _stable_id, beijing_now_str

    cleaned = []
    now_str = beijing_now_str()
    for idx, item in enumerate(items):
        name = str(item.get("name") or "").strip()
        phone = str(item.get("phone") or "").replace("+86-", "").replace("+86", "").replace(" ", "").replace("-", "")
        open_id = str(item.get("open_id") or "").strip()
        if resolve and not open_id and phone:
            try:
                open_id = resolve_phone_to_open_id(phone)
            except Exception as exc:
                print(f"[national] 解析 {name or '收件人'} 失败: {exc}")
                open_id = ""
        if not name and not phone and not open_id:
            continue
        rid = str(item.get("id") or "").strip() or _stable_id(open_id or phone or f"{name}:{idx}")
        cleaned.append({
            "id": rid,
            "name": name,
            "phone": phone,
            "open_id": open_id,
            "note": str(item.get("note") or "").strip(),
            "enabled": bool(item.get("enabled", True)),
            "updated_at": str(item.get("updated_at") or now_str),
            "updated_by": str(item.get("updated_by") or "管理员"),
        })
    NATIONAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    NATIONAL_PATH.write_text(
        json.dumps({"recipients": cleaned}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return cleaned


def national_rows_for_page() -> list[dict]:
    from reportdb.recipients import national_recipients_for_ui

    return national_recipients_for_ui(path=NATIONAL_PATH)
