"""共享人员姓名解析与「全国收件人」CRUD 存储（区域报表 `/report/` 与 DMS 控制台 `/dms/` 共用）。

硬约束：
- 前端视图与 JSON 列表仅返回用户姓名（name）与飞书匹配状态，严禁向界面或表格暴露明文手机号。
- 手机号仅在新增/编辑外部联系人弹窗内按需提交，由服务端写入持久化存储并匹配飞书 open_id。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime, timedelta, timezone
from html import escape
from pathlib import Path
from typing import Any, Callable

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_NATIONAL_PATH = PLUGIN_ROOT / "config" / "national_recipients.json"
DEFAULT_DIRECTORY_PATH = PLUGIN_ROOT / "data" / "store_directory.json"
DEFAULT_PROD_CONTACTS_EXPORT = Path("/home/ubuntu/m-hero-run/data/contacts/store_directory.json")
DEFAULT_CASDOOR_DB = Path("/home/ubuntu/m-hero-run/data/casdoor/casdoor.db")

BEIJING_TZ = timezone(timedelta(hours=8))
_PHONE_IN_TEXT_RE = re.compile(r"(?<!\d)(?:\+?86[- ]?)?(1[3-9]\d{9})(?!\d)")
_GENERIC_NAMES = frozenset({
    "",
    "指定接收人",
    "原待办接收人",
    "测试接收人",
    "控制台测试接收人",
    "全国收件人",
    "管理员",
    "用户",
    "督导",
})
_TAIL_NAME_RE = re.compile(r"^尾号\d{4}$")


def beijing_now_str() -> str:
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")


def normalize_phone(raw: Any) -> str:
    s = str(raw or "").strip()
    if s.endswith(".0") and s[:-2].isdigit():
        s = s[:-2]
    digits = "".join(ch for ch in s if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


def is_mobile_phone(raw: Any) -> bool:
    d = normalize_phone(raw)
    return len(d) == 11 and d.startswith("1") and d[1] in "3456789"


def _is_generic_or_phone(raw: Any) -> bool:
    txt = str(raw or "").strip()
    if not txt or txt in _GENERIC_NAMES or txt.startswith("ou_"):
        return True
    if _TAIL_NAME_RE.match(txt):
        return True
    if is_mobile_phone(txt):
        return True
    if re.fullmatch(r"1\d{2}\*{4}\d{4}", txt):
        return True
    return False


def _stable_id(seed: str) -> str:
    h = hashlib.sha256(seed.encode("utf-8")).hexdigest()[:10]
    return f"nr_{h}"


def _dir_key_for_phone(phone: str) -> str:
    return f"dir_{hashlib.sha256(phone.encode('utf-8')).hexdigest()[:12]}"


def national_recipients_path(path: Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env_p = (os.getenv("MHERO_NATIONAL_RECIPIENTS_PATH") or "").strip()
    if env_p:
        return Path(env_p).expanduser()
    return DEFAULT_NATIONAL_PATH


def _candidate_directory_paths() -> list[Path]:
    out: list[Path] = []
    env_p = (os.getenv("MHERO_CONTACTS_EXPORT_PATH") or "").strip()
    if env_p:
        out.append(Path(env_p).expanduser())
    if DEFAULT_PROD_CONTACTS_EXPORT not in out:
        out.append(DEFAULT_PROD_CONTACTS_EXPORT)
    if DEFAULT_DIRECTORY_PATH not in out:
        out.append(DEFAULT_DIRECTORY_PATH)
    return out


def load_store_directory_stores() -> list[dict[str, Any]]:
    """读取在网门店及联系人目录（优先 MHERO_CONTACTS_EXPORT_PATH，回退本地 store_directory.json）。"""
    for p in _candidate_directory_paths():
        if not p.is_file():
            continue
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        stores = payload.get("stores") if isinstance(payload, dict) else None
        if isinstance(stores, list) and stores:
            return [s for s in stores if isinstance(s, dict) and str(s.get("status") or "active").lower() != "retired"]
    return []


def store_contacts_for_ui() -> list[dict[str, Any]]:
    """供 `/dms/contacts` 门店联系人只读名录展示（绝不含手机号）。"""
    rows: list[dict[str, Any]] = []
    for s in load_store_directory_stores():
        sup = s.get("supervisor") if isinstance(s.get("supervisor"), dict) else {}
        sup_name = str(sup.get("name") or "").strip()
        sup_matched = bool(str(sup.get("open_id") or "").strip())
        raw_mgrs = s.get("service_managers")
        if not isinstance(raw_mgrs, list):
            single = s.get("service_manager")
            raw_mgrs = [single] if isinstance(single, dict) else []
        mgr_names: list[str] = []
        mgr_matched = False
        for m in raw_mgrs:
            if not isinstance(m, dict):
                continue
            mn = str(m.get("name") or "").strip()
            if mn and not is_mobile_phone(mn) and mn not in mgr_names:
                mgr_names.append(mn)
            if str(m.get("open_id") or "").strip():
                mgr_matched = True
        rows.append({
            "code": str(s.get("code") or "").strip(),
            "name": str(s.get("name") or "").strip(),
            "region": str(s.get("region") or "").strip(),
            "supervisor_name": sup_name if not is_mobile_phone(sup_name) else "",
            "supervisor_matched": sup_matched,
            "manager_names": "、".join(mgr_names),
            "manager_matched": mgr_matched,
        })
    rows.sort(key=lambda x: (x["region"], x["name"]))
    return rows


def _load_casdoor_people() -> list[dict[str, str]]:
    db_path = Path((os.getenv("CASDOOR_DB_PATH") or str(DEFAULT_CASDOOR_DB)).strip()).expanduser()
    if not db_path.is_file():
        return []
    out: list[dict[str, str]] = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
        try:
            for row in conn.execute("SELECT name, display_name, phone FROM user"):
                uname = str(row[0] or "").strip()
                dname = str(row[1] or "").strip()
                ph = normalize_phone(row[2] or (uname if is_mobile_phone(uname) else ""))
                real_name = dname if (dname and not is_mobile_phone(dname)) else (uname if not is_mobile_phone(uname) else "")
                if real_name:
                    out.append({
                        "username": uname,
                        "name": real_name,
                        "phone": ph if is_mobile_phone(ph) else "",
                        "open_id": "",
                        "role_label": "系统账号",
                        "region": "",
                        "store_name": "",
                    })
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return []
    return out


def _build_internal_staff_index(
    conn: sqlite3.Connection | None = None,
    national_path: Path | None = None,
    *,
    include_national: bool = True,
) -> list[dict[str, str]]:
    """构建服务端人员目录索引（含 phone / open_id / real_name；绝不直接把 phone 暴露给前端）。"""
    records: list[dict[str, str]] = []
    by_key: dict[str, dict[str, str]] = {}

    def _merge(
        *,
        name: str,
        phone: str = "",
        open_id: str = "",
        username: str = "",
        role_label: str = "",
        region: str = "",
        store_name: str = "",
        priority: int = 5,
    ) -> None:
        clean_name = str(name or "").strip()
        if _is_generic_or_phone(clean_name):
            clean_name = ""
        ph = normalize_phone(phone) if is_mobile_phone(phone) else ""
        oid = str(open_id or "").strip()
        uname = str(username or "").strip()
        if not clean_name and not ph and not oid:
            return

        # 尽量按 open_id 或 phone 合并到同一条人员记录
        existing = None
        if oid and f"oid:{oid}" in by_key:
            existing = by_key[f"oid:{oid}"]
        elif ph and f"ph:{ph}" in by_key:
            existing = by_key[f"ph:{ph}"]
        elif clean_name and f"nm:{clean_name}" in by_key:
            cand = by_key[f"nm:{clean_name}"]
            if (not oid or not cand["open_id"] or cand["open_id"] == oid) and (not ph or not cand["phone"] or cand["phone"] == ph):
                existing = cand

        if existing is not None:
            if clean_name and (not existing["name"] or priority < int(existing["_prio"])):
                existing["name"] = clean_name
            if ph and not existing["phone"]:
                existing["phone"] = ph
            if oid and not existing["open_id"]:
                existing["open_id"] = oid
            if uname and not existing["username"]:
                existing["username"] = uname
            if role_label and priority < int(existing["_prio"]):
                existing["role_label"] = role_label
                existing["_prio"] = str(priority)
            if region and not existing["region"]:
                existing["region"] = region
            if store_name and not existing["store_name"]:
                existing["store_name"] = store_name
            rec = existing
        else:
            rec = {
                "name": clean_name,
                "phone": ph,
                "open_id": oid,
                "username": uname,
                "role_label": role_label,
                "region": region,
                "store_name": store_name,
                "_prio": str(priority),
            }
            records.append(rec)

        if rec["open_id"]:
            by_key[f"oid:{rec['open_id']}"] = rec
        if rec["phone"]:
            by_key[f"ph:{rec['phone']}"] = rec
        if rec["name"]:
            by_key.setdefault(f"nm:{rec['name']}", rec)

    # 1) 已配置的全国收件人（优先级最高，保留清晰姓名与 open_id）
    if include_national:
        nat_file = national_recipients_path(national_path)
        if nat_file.is_file():
            try:
                raw_nat = json.loads(nat_file.read_text(encoding="utf-8"))
                items = raw_nat.get("recipients") if isinstance(raw_nat, dict) else raw_nat
                if isinstance(items, list):
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        _merge(
                            name=str(item.get("name") or ""),
                            phone=str(item.get("phone") or ""),
                            open_id=str(item.get("open_id") or ""),
                            role_label="全国收件人",
                            priority=1,
                        )
            except Exception:  # noqa: BLE001
                pass

    # 2) 猛士联络人目录（督导 + 门店售后负责人）
    for st in load_store_directory_stores():
        region = str(st.get("region") or "").strip()
        sname = str(st.get("name") or "").strip()
        sup = st.get("supervisor") if isinstance(st.get("supervisor"), dict) else {}
        if sup:
            _merge(
                name=str(sup.get("name") or ""),
                phone=str(sup.get("phone") or ""),
                open_id=str(sup.get("open_id") or ""),
                role_label="区域督导",
                region=region,
                priority=2,
            )
        raw_mgrs = st.get("service_managers")
        if not isinstance(raw_mgrs, list):
            single = st.get("service_manager")
            raw_mgrs = [single] if isinstance(single, dict) else []
        for m in raw_mgrs:
            if isinstance(m, dict):
                _merge(
                    name=str(m.get("name") or ""),
                    phone=str(m.get("phone") or ""),
                    open_id=str(m.get("open_id") or ""),
                    role_label="门店售后负责人",
                    region=region,
                    store_name=sname,
                    priority=4,
                )

    # 3) reportdb SQLite users + stores
    if conn is not None:
        role_cn = {"admin": "管理员", "readonly_admin": "只读管理员", "supervisor": "区域督导", "viewer": "用户"}
        try:
            for r in conn.execute("SELECT username, display_name, supervisor_name, role FROM users"):
                uname = str(r["username"] or "").strip()
                dname = str(r["display_name"] or "").strip()
                sname = str(r["supervisor_name"] or "").strip()
                ph = normalize_phone(uname) if is_mobile_phone(uname) else ""
                best_name = dname if not _is_generic_or_phone(dname) else (sname if not _is_generic_or_phone(sname) else "")
                _merge(
                    name=best_name,
                    phone=ph,
                    username=uname,
                    role_label=role_cn.get(str(r["role"] or ""), "系统账号"),
                    priority=2 if r["role"] == "admin" else 3,
                )
        except Exception:  # noqa: BLE001
            pass
        try:
            for r in conn.execute("SELECT name, region, supervisor, supervisor_phone FROM stores WHERE active=1"):
                _merge(
                    name=str(r["supervisor"] or ""),
                    phone=str(r["supervisor_phone"] or ""),
                    role_label="区域督导",
                    region=str(r["region"] or ""),
                    store_name=str(r["name"] or ""),
                    priority=3,
                )
        except Exception:  # noqa: BLE001
            pass

    # 4) 只读 Casdoor user 表兜底
    for c_row in _load_casdoor_people():
        _merge(
            name=c_row["name"],
            phone=c_row["phone"],
            username=c_row["username"],
            role_label=c_row["role_label"],
            priority=5,
        )

    return records


def build_name_lookup(
    conn: sqlite3.Connection | None = None,
    national_path: Path | None = None,
) -> dict[str, str]:
    """构建 phone / open_id / username -> 真实姓名 的映射字典。"""
    lookup: dict[str, str] = {}
    for rec in _build_internal_staff_index(conn=conn, national_path=national_path):
        nm = rec.get("name") or ""
        if not nm:
            continue
        if rec.get("phone"):
            lookup.setdefault(rec["phone"], nm)
        if rec.get("open_id"):
            lookup.setdefault(rec["open_id"], nm)
        if rec.get("username"):
            lookup.setdefault(rec["username"], nm)
    return lookup


def resolve_person_name(
    raw: Any,
    *,
    username: str = "",
    open_id: str = "",
    phone: str = "",
    fallback: str = "",
    name_map: dict[str, str] | None = None,
    conn: sqlite3.Connection | None = None,
    national_path: Path | None = None,
) -> str:
    """将任意用户名、手机号或 open_id 统一解析为真实用户姓名；前端绝不直接露出 11 位手机号。"""
    if name_map is None:
        name_map = build_name_lookup(conn=conn, national_path=national_path)

    raw_s = str(raw or "").strip()
    uname_s = str(username or "").strip()
    oid_s = str(open_id or "").strip()
    ph_s = normalize_phone(phone) if is_mobile_phone(phone) else ""

    # 先检查明确的非手机号真实姓名
    if raw_s and not _is_generic_or_phone(raw_s):
        mapped = name_map.get(raw_s)
        if mapped and not _is_generic_or_phone(mapped):
            return mapped
        return raw_s

    # 按 open_id -> phone -> username 依次反查
    for key in (
        oid_s,
        ph_s,
        normalize_phone(raw_s) if is_mobile_phone(raw_s) else "",
        normalize_phone(uname_s) if is_mobile_phone(uname_s) else "",
        uname_s,
        raw_s,
    ):
        if key and key in name_map and not _is_generic_or_phone(name_map[key]):
            return name_map[key]

    if uname_s and not is_mobile_phone(uname_s) and not uname_s.startswith("ou_"):
        return uname_s
    fb = str(fallback or "").strip()
    if fb and not is_mobile_phone(fb):
        return fb
    if raw_s and not is_mobile_phone(raw_s) and not raw_s.startswith("ou_"):
        return raw_s
    return "账号用户"


def sanitize_phones_in_text(text: Any, name_map: dict[str, str] | None = None) -> str:
    """将审计详情等文本中残留的 11 位手机号替换为姓名（未知时替换为「用户」）。"""
    s = str(text or "")
    if not s:
        return ""
    nm = name_map or {}

    def _repl(m: re.Match[str]) -> str:
        ph = m.group(1)
        return nm.get(ph) or "用户"

    return _PHONE_IN_TEXT_RE.sub(_repl, s)


def staff_options_for_ui(
    conn: sqlite3.Connection | None = None,
    national_path: Path | None = None,
) -> list[dict[str, str]]:
    """供按姓名搜索人员选择器使用（严禁含手机号）。"""
    records = _build_internal_staff_index(conn=conn, national_path=national_path)
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for rec in records:
        name = rec.get("name") or ""
        oid = rec.get("open_id") or ""
        ph = rec.get("phone") or ""
        if not name or (not oid and not ph):
            continue
        key = oid or _dir_key_for_phone(ph)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "key": key,
            "name": name,
            "open_id": oid,
            "dir_key": "" if oid else key,
            "role_label": rec.get("role_label") or "人员",
            "region": rec.get("region") or "",
            "store_name": rec.get("store_name") or "",
            "feishu_matched": "1" if oid else "0",
        })
    prio_order = {"全国收件人": 0, "管理员": 1, "区域督导": 2, "门店售后负责人": 3, "系统账号": 4}
    out.sort(key=lambda x: (prio_order.get(x["role_label"], 9), x["region"], x["name"]))
    return out


def _lookup_directory_record(
    *,
    open_id: str = "",
    dir_key: str = "",
    phone: str = "",
    name: str = "",
    conn: sqlite3.Connection | None = None,
    national_path: Path | None = None,
) -> dict[str, str] | None:
    records = _build_internal_staff_index(conn=conn, national_path=national_path)
    oid = str(open_id or "").strip()
    dkey = str(dir_key or "").strip()
    ph = normalize_phone(phone) if is_mobile_phone(phone) else ""
    nm = str(name or "").strip()
    for rec in records:
        if oid and rec.get("open_id") == oid:
            return rec
        if dkey and rec.get("phone") and _dir_key_for_phone(rec["phone"]) == dkey:
            return rec
        if ph and rec.get("phone") == ph:
            return rec
    if nm:
        matches = [r for r in records if r.get("name") == nm and (r.get("open_id") or r.get("phone"))]
        if len(matches) == 1:
            return matches[0]
    return None


def _write_national_file(items: list[dict[str, Any]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"recipients": items}, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".nat_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def load_national_recipients_all(
    path: Path | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """读取全部全国收件人（含停用项），兼容旧版 {name, phone, open_id} 并补齐 id/enabled/姓名。"""
    target = national_recipients_path(path)
    if not target.is_file():
        return []
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    raw = data.get("recipients") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []

    dir_records = _build_internal_staff_index(conn=conn, include_national=False)
    by_oid = {r["open_id"]: r for r in dir_records if r.get("open_id")}
    by_ph = {r["phone"]: r for r in dir_records if r.get("phone")}

    out: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        oid = str(item.get("open_id") or "").strip()
        ph = normalize_phone(item.get("phone") or "")
        name = str(item.get("name") or "").strip()
        matched = by_oid.get(oid) or (by_ph.get(ph) if is_mobile_phone(ph) else None)
        if matched:
            if _is_generic_or_phone(name) and matched.get("name"):
                name = matched["name"]
            if not oid and matched.get("open_id"):
                oid = matched["open_id"]
            if not ph and matched.get("phone"):
                ph = matched["phone"]
        if not name and not ph and not oid:
            continue
        rid = str(item.get("id") or "").strip() or _stable_id(oid or ph or f"{name}:{idx}")
        while rid in seen_ids:
            rid = _stable_id(f"{rid}:{idx}")
        seen_ids.add(rid)
        out.append({
            "id": rid,
            "name": name if not is_mobile_phone(name) else "账号用户",
            "phone": ph if is_mobile_phone(ph) else "",
            "open_id": oid,
            "note": str(item.get("note") or "").strip(),
            "enabled": bool(item.get("enabled", True)),
            "updated_at": str(item.get("updated_at") or "").strip(),
            "updated_by": str(item.get("updated_by") or "").strip(),
        })
    return out


def load_active_national_recipients(
    path: Path | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """仅返回启用的全国收件人（用于通知与待办投递）。"""
    return [r for r in load_national_recipients_all(path=path, conn=conn) if r.get("enabled", True)]


def _to_ui_row(item: dict[str, Any], name_map: dict[str, str] | None = None) -> dict[str, Any]:
    upd_by = str(item.get("updated_by") or "").strip()
    if upd_by and is_mobile_phone(upd_by):
        upd_by = (name_map or {}).get(normalize_phone(upd_by), "管理员")
    return {
        "id": str(item.get("id") or ""),
        "name": str(item.get("name") or "账号用户"),
        "note": str(item.get("note") or ""),
        "enabled": bool(item.get("enabled", True)),
        "feishu_matched": bool(str(item.get("open_id") or "").strip()),
        "updated_at": str(item.get("updated_at") or ""),
        "updated_by": upd_by,
    }


def national_recipients_for_ui(
    path: Path | None = None,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[dict[str, Any]]:
    """返回前端展示安全的全国收件人列表（绝不含明文手机号）。"""
    nm = build_name_lookup(conn=conn, national_path=path)
    return [_to_ui_row(r, nm) for r in load_national_recipients_all(path=path, conn=conn)]


def _default_resolve_phone_to_open_id(phone: str) -> str:
    if not is_mobile_phone(phone):
        return ""
    try:
        from mhero_auth.heroclaw import HeroClawClient, is_heroclaw_enabled

        if is_heroclaw_enabled():
            oid = HeroClawClient("district").resolve_phones([phone]).get(phone, "")
            if oid:
                return oid
    except Exception:  # noqa: BLE001
        pass
    try:
        from feishu_im import cached_open_id, resolve_phone_to_open_id

        oid = cached_open_id(phone)
        if oid:
            return oid
        return resolve_phone_to_open_id(phone)
    except Exception:  # noqa: BLE001
        return ""


def upsert_national_recipient(
    payload: dict[str, Any],
    *,
    actor: str = "管理员",
    path: Path | None = None,
    conn: sqlite3.Connection | None = None,
    resolve_phone_fn: Callable[[str], str] | None = None,
) -> tuple[int, dict[str, Any]]:
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "请求数据格式无效"}

    target = national_recipients_path(path)
    items = load_national_recipients_all(path=target, conn=conn)

    rid = str(payload.get("id") or "").strip()
    in_name = str(payload.get("name") or "").strip()
    in_phone = normalize_phone(payload.get("phone") or "")
    in_oid = str(payload.get("open_id") or "").strip()
    in_dkey = str(payload.get("dir_key") or "").strip()
    in_note = str(payload.get("note") or "").strip()[:120]
    in_enabled = payload.get("enabled")

    existing = next((x for x in items if x["id"] == rid), None) if rid else None

    # 从目录补齐人员信息（按 open_id / dir_key / phone）
    dir_rec = _lookup_directory_record(
        open_id=in_oid,
        dir_key=in_dkey,
        phone=in_phone,
        name="" if existing else in_name,
        conn=conn,
        national_path=target,
    )

    name = in_name or (dir_rec["name"] if dir_rec else "") or (existing["name"] if existing else "")
    phone = in_phone or (dir_rec["phone"] if dir_rec else "") or (existing["phone"] if existing else "")
    open_id = in_oid or (dir_rec["open_id"] if dir_rec else "") or (existing["open_id"] if existing else "")

    if not name or is_mobile_phone(name):
        return 400, {"ok": False, "error": "请填写有效的用户姓名"}
    if in_phone and not is_mobile_phone(in_phone):
        return 400, {"ok": False, "error": "请填写有效的 11 位手机号"}
    if not open_id and not is_mobile_phone(phone):
        return 400, {"ok": False, "error": "请从人员目录中选择人员，或填写有效的 11 位手机号"}

    if not open_id and is_mobile_phone(phone):
        resolver = resolve_phone_fn or _default_resolve_phone_to_open_id
        try:
            open_id = str(resolver(phone) or "").strip()
        except Exception:  # noqa: BLE001
            open_id = ""

    nm = build_name_lookup(conn=conn, national_path=target)
    clean_actor = resolve_person_name(actor, fallback="管理员", name_map=nm)
    now_str = beijing_now_str()

    # 若新增时命中已有同 open_id 或同 phone 记录，自动合并更新避免重复
    if existing is None:
        for cand in items:
            if (open_id and cand.get("open_id") == open_id) or (phone and cand.get("phone") == phone):
                existing = cand
                break

    if existing is not None:
        existing["name"] = name
        existing["phone"] = phone if is_mobile_phone(phone) else existing.get("phone", "")
        existing["open_id"] = open_id or existing.get("open_id", "")
        existing["note"] = in_note
        if in_enabled is not None:
            existing["enabled"] = bool(in_enabled)
        existing["updated_at"] = now_str
        existing["updated_by"] = clean_actor
        saved = existing
    else:
        new_id = _stable_id(f"{open_id or phone or name}:{now_str}")
        while any(x["id"] == new_id for x in items):
            new_id = _stable_id(f"{new_id}:{len(items)}")
        saved = {
            "id": new_id,
            "name": name,
            "phone": phone if is_mobile_phone(phone) else "",
            "open_id": open_id,
            "note": in_note,
            "enabled": True if in_enabled is None else bool(in_enabled),
            "updated_at": now_str,
            "updated_by": clean_actor,
        }
        items.append(saved)

    _write_national_file(items, target)
    ui_items = [_to_ui_row(x, nm) for x in items]
    return 200, {"ok": True, "item": _to_ui_row(saved, nm), "items": ui_items}


def toggle_national_recipient(
    rid: str,
    *,
    enabled: bool | None = None,
    actor: str = "管理员",
    path: Path | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[int, dict[str, Any]]:
    target = national_recipients_path(path)
    items = load_national_recipients_all(path=target, conn=conn)
    found = next((x for x in items if x["id"] == rid), None)
    if found is None:
        return 404, {"ok": False, "error": "未找到该全国收件人"}
    nm = build_name_lookup(conn=conn, national_path=target)
    found["enabled"] = (not bool(found.get("enabled", True))) if enabled is None else bool(enabled)
    found["updated_at"] = beijing_now_str()
    found["updated_by"] = resolve_person_name(actor, fallback="管理员", name_map=nm)
    _write_national_file(items, target)
    return 200, {"ok": True, "item": _to_ui_row(found, nm), "items": [_to_ui_row(x, nm) for x in items]}


def delete_national_recipient(
    rid: str,
    *,
    path: Path | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[int, dict[str, Any]]:
    target = national_recipients_path(path)
    items = load_national_recipients_all(path=target, conn=conn)
    kept = [x for x in items if x["id"] != rid]
    if len(kept) == len(items):
        return 404, {"ok": False, "error": "未找到该全国收件人"}
    _write_national_file(kept, target)
    nm = build_name_lookup(conn=conn, national_path=target)
    return 200, {"ok": True, "items": [_to_ui_row(x, nm) for x in kept]}


# --------------------------------------------------------------------------- 统一「全国收件人」BoardUI 管理组件 + 弹窗
def render_national_recipients_widget(
    *,
    can_edit: bool,
    items: list[dict[str, Any]],
    staff_options: list[dict[str, str]],
) -> str:
    """渲染可嵌入 `/report/notifications` 与 `/dms/notifications` 顶部的「全国收件人」管理区与 24px 弹窗。"""
    boot = json.dumps(
        {"can_edit": bool(can_edit), "items": items, "staff_options": staff_options},
        ensure_ascii=False,
    ).replace("/", "\\/")

    pills_html = []
    for it in items:
        if not it.get("enabled", True):
            continue
        pills_html.append(f'<span class="nr-pill">{escape(str(it.get("name") or ""))}</span>')
    if not pills_html:
        pills_html.append('<span class="muted">暂无启用的全国收件人</span>')

    manage_btn = (
        '<button type="button" class="ant-btn ant-btn-sm" id="nr-open-btn">'
        '<svg class="ai" aria-hidden="true"><use href="#i-team"/></svg>管理全国收件人</button>'
        if can_edit
        else ""
    )

    return f"""
<style>
.nr-bar {{
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: var(--radius-2xl, 16px);
  padding: 14px 18px;
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap;
}}
.nr-bar-left {{ display: flex; align-items: center; gap: 10px; flex-wrap: wrap; min-width: 0; flex: 1 1 280px; }}
.nr-bar-title {{ font-size: 14px; font-weight: 600; color: var(--color-text-primary, #0a0a0a); white-space: nowrap; }}
.nr-pills {{ display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
.nr-pill {{
  display: inline-flex; align-items: center; height: 26px; padding: 0 10px;
  border-radius: 999px; font-size: 12.5px; font-weight: 500;
  background: var(--color-pill-tab-blue-selected-background, #eff6ff);
  color: var(--color-button-ghost-foreground, #1447e6);
}}
.nr-modal-mask {{
  position: fixed; inset: 0; z-index: 1260;
  background: var(--color-overlay, rgba(15, 23, 42, .45));
  display: none; align-items: center; justify-content: center; padding: 16px;
}}
.nr-modal-mask.is-open {{ display: flex; }}
.nr-modal-dialog {{
  width: min(680px, 100%); max-height: 88vh;
  background: var(--ant-color-bg-container, #fff);
  border: 1px solid var(--ant-color-split, #ebebeb);
  border-radius: 18px; box-shadow: 0 24px 60px rgba(15, 23, 42, .18);
  display: flex; flex-direction: column; overflow: hidden;
}}
.nr-modal-dialog.is-sm {{ width: min(440px, 100%); }}
.nr-modal-head {{
  padding: 18px 24px; border-bottom: 1px solid var(--ant-color-split, #ebebeb);
  display: flex; align-items: center; justify-content: space-between; gap: 12px; flex: none;
}}
.nr-modal-head h3 {{ margin: 0; font-size: 17px; font-weight: 600; color: var(--color-text-primary, #0a0a0a); }}
.nr-modal-form {{ display: flex; flex-direction: column; flex: 1 1 auto; min-height: 0; overflow: hidden; }}
.nr-modal-body {{
  padding: 24px; flex: 1 1 auto; min-height: 0;
  overflow-y: auto; overscroll-behavior: contain;
  display: flex; flex-direction: column; gap: 16px;
}}
.nr-modal-foot {{
  padding: 16px 24px; border-top: 1px solid var(--ant-color-split, #ebebeb);
  background: var(--color-background-secondary-default, #fafafa);
  display: flex; align-items: center; justify-content: flex-end; gap: 10px; flex-shrink: 0;
}}
.nr-picker {{ border: 1px solid var(--ant-color-split, #ebebeb); border-radius: 12px; padding: 14px; display: flex; flex-direction: column; gap: 10px; background: var(--color-background-secondary-default, #fafafa); }}
.nr-staff-list {{ max-height: 176px; overflow-y: auto; overscroll-behavior: contain; display: flex; flex-direction: column; gap: 4px; }}
.nr-staff-opt {{
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 7px 10px; border-radius: 8px; border: 1px solid transparent;
  background: var(--ant-color-bg-container, #fff); cursor: pointer; text-align: left; font: inherit; font-size: 13px;
}}
@media (hover: hover) {{
  .nr-staff-opt:hover {{ border-color: var(--color-button-ghost-foreground, #1447e6); background: #eff6ff; }}
}}
.nr-staff-meta {{ font-size: 12px; color: var(--color-text-secondary, #737373); }}
.nr-list {{ display: flex; flex-direction: column; gap: 8px; }}
.nr-row {{
  display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap;
  padding: 10px 12px; border: 1px solid var(--ant-color-split, #ebebeb); border-radius: 10px;
  background: var(--ant-color-bg-container, #fff);
}}
.nr-row.is-off {{ opacity: .62; background: var(--color-background-secondary-default, #fafafa); }}
.nr-row-main {{ display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0; }}
.nr-row-acts {{ display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }}
.nr-ext-box {{ border: 1px solid var(--ant-color-split, #ebebeb); border-radius: 12px; padding: 12px 14px; background: var(--ant-color-bg-container, #fff); }}
.nr-ext-box > summary {{ cursor: pointer; font-size: 13px; font-weight: 600; color: var(--color-button-ghost-foreground, #1447e6); list-style: none; display: flex; align-items: center; gap: 6px; }}
.nr-ext-box > summary::-webkit-details-marker {{ display: none; }}
.nr-form-row {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; margin-top: 12px; }}
@media (max-width: 560px) {{ .nr-form-row {{ grid-template-columns: 1fr; }} }}
.nr-field {{ display: flex; flex-direction: column; gap: 5px; }}
.nr-field label {{ font-size: 12.5px; font-weight: 600; color: var(--color-text-primary, #171717); }}
.nr-field input.ant-input {{ height: 36px; padding: 7px 12px; line-height: 20px; width: 100%; box-sizing: border-box; }}
</style>

<div class="nr-bar" id="nr-widget-bar">
  <div class="nr-bar-left">
    <span class="nr-bar-title">全国收件人</span>
    <div class="nr-pills" id="nr-pills">{"".join(pills_html)}</div>
  </div>
  {manage_btn}
</div>

<div class="nr-modal-mask nr-modal-backdrop" id="nr-modal" role="dialog" aria-modal="true" aria-labelledby="nr-modal-title">
  <div class="nr-modal-dialog">
    <div class="nr-modal-head">
      <h3 id="nr-modal-title">全国收件人管理</h3>
      <button type="button" class="ds-close" id="nr-close" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <div class="nr-modal-body">
      <div class="nr-picker">
        <input type="text" id="nr-staff-search" class="ant-input" placeholder="按姓名、区域或门店搜索并一键添加">
        <div class="nr-staff-list" id="nr-staff-list"></div>
      </div>

      <details class="nr-ext-box" id="nr-ext-details">
        <summary><svg class="ai" aria-hidden="true"><use href="#i-plus"/></svg><span id="nr-ext-summary-txt">添加外部人员或编辑备注</span></summary>
        <form id="nr-ext-form" novalidate>
          <input type="hidden" id="nr-f-id" value="">
          <div class="nr-form-row">
            <div class="nr-field">
              <label for="nr-f-name">姓名</label>
              <input type="text" id="nr-f-name" class="ant-input" maxlength="40" required placeholder="输入真实姓名">
            </div>
            <div class="nr-field">
              <label for="nr-f-phone">手机号（编辑时留空则保持不变）</label>
              <input type="tel" id="nr-f-phone" class="ant-input" maxlength="20" placeholder="11 位飞书手机号">
            </div>
          </div>
          <div class="nr-form-row">
            <div class="nr-field" style="grid-column:1 / -1">
              <label for="nr-f-note">备注（可选）</label>
              <input type="text" id="nr-f-note" class="ant-input" maxlength="120" placeholder="如：服务运营">
            </div>
          </div>
          <div style="margin-top:12px;display:flex;justify-content:flex-end;gap:8px">
            <button type="button" class="ant-btn ant-btn-sm" id="nr-ext-reset">重置</button>
            <button type="submit" class="ant-btn ant-btn-primary ant-btn-sm" id="nr-ext-submit">保存收件人</button>
          </div>
        </form>
      </details>

      <div class="nr-list" id="nr-items-list"></div>
    </div>
    <div class="nr-modal-foot">
      <button type="button" class="ant-btn" id="nr-done">完成</button>
    </div>
  </div>
</div>

<div class="nr-modal-mask nr-modal-backdrop" id="nr-confirm-modal" role="dialog" aria-modal="true" aria-labelledby="nr-confirm-title">
  <div class="nr-modal-dialog is-sm">
    <div class="nr-modal-head">
      <h3 id="nr-confirm-title">确认删除</h3>
      <button type="button" class="ds-close" id="nr-confirm-close" aria-label="关闭"><svg class="ai" aria-hidden="true"><use href="#i-close"/></svg></button>
    </div>
    <div class="nr-modal-body">
      <p id="nr-confirm-msg" style="margin:0;line-height:1.6"></p>
    </div>
    <div class="nr-modal-foot">
      <button type="button" class="ant-btn" id="nr-confirm-cancel">取消</button>
      <button type="button" class="ant-btn ant-btn-danger" id="nr-confirm-ok">确认删除</button>
    </div>
  </div>
</div>

<script id="nr-boot-data" type="application/json">{boot}</script>
<script>
(function(){{
  var bootEl = document.getElementById('nr-boot-data');
  if (!bootEl) return;
  var state = JSON.parse(bootEl.textContent || '{{}}');
  var modal = document.getElementById('nr-modal');
  var confirmModal = document.getElementById('nr-confirm-modal');
  var pendingDel = null;

  function esc(s) {{
    return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
  }}
  function toast(kind, msg) {{
    if (window.MheroFeedback && typeof window.MheroFeedback.toast === 'function') {{
      window.MheroFeedback.toast(kind, msg);
    }} else if (window.AntFeedback && AntFeedback.message && AntFeedback.message[kind]) {{
      AntFeedback.message[kind](msg);
    }}
  }}
  function syncScrollLock() {{
    if (window.MheroModalLock && window.MheroModalLock.sync) {{
      window.MheroModalLock.sync();
      return;
    }}
    var anyOpen = modal.classList.contains('is-open') || confirmModal.classList.contains('is-open');
    document.body.classList.toggle('ds-modal-open', anyOpen);
    document.documentElement.classList.toggle('ds-modal-open', anyOpen);
    document.body.style.overflow = anyOpen ? 'hidden' : '';
    document.documentElement.style.overflow = anyOpen ? 'hidden' : '';
  }}
  function openModal() {{
    renderStaff();
    renderItems();
    modal.classList.add('is-open');
    syncScrollLock();
  }}
  function closeModal() {{
    modal.classList.remove('is-open');
    syncScrollLock();
  }}
  function closeConfirm() {{
    pendingDel = null;
    confirmModal.classList.remove('is-open');
    syncScrollLock();
  }}

  function renderPills() {{
    var box = document.getElementById('nr-pills');
    if (!box) return;
    var active = (state.items || []).filter(function(x){{ return x.enabled !== false; }});
    box.innerHTML = active.length
      ? active.map(function(x){{ return '<span class="nr-pill">' + esc(x.name) + '</span>'; }}).join('')
      : '<span class="muted">暂无启用的全国收件人</span>';
  }}

  function renderStaff() {{
    var list = document.getElementById('nr-staff-list');
    var q = (document.getElementById('nr-staff-search').value || '').trim().toLowerCase();
    var rows = (state.staff_options || []).filter(function(p){{
      if (!q) return true;
      return (p.name + ' ' + p.role_label + ' ' + p.region + ' ' + p.store_name).toLowerCase().indexOf(q) >= 0;
    }}).slice(0, 30);
    if (!rows.length) {{
      list.innerHTML = '<div class="muted" style="padding:6px 4px;font-size:12.5px">未找到匹配人员，可在下方添加外部人员</div>';
      return;
    }}
    list.innerHTML = rows.map(function(p){{
      var meta = [p.role_label, p.region, p.store_name].filter(Boolean).join(' · ');
      return '<button type="button" class="nr-staff-opt" data-oid="' + esc(p.open_id || '') + '" data-dkey="' + esc(p.dir_key || '') + '" data-name="' + esc(p.name) + '">' +
        '<span><strong>' + esc(p.name) + '</strong></span>' +
        '<span class="nr-staff-meta">' + esc(meta) + '</span></button>';
    }}).join('');
  }}

  function renderItems() {{
    var box = document.getElementById('nr-items-list');
    var items = state.items || [];
    if (!items.length) {{
      box.innerHTML = '<div class="muted" style="padding:8px 0;text-align:center">暂无全国收件人</div>';
      return;
    }}
    box.innerHTML = items.map(function(it){{
      var on = it.enabled !== false;
      var stTag = on ? '<span class="ant-tag ant-tag-success">启用</span>' : '<span class="ant-tag">停用</span>';
      var fsTag = it.feishu_matched ? '<span class="ant-tag ant-tag-processing">飞书已匹配</span>' : '<span class="ant-tag ant-tag-warning">待匹配</span>';
      var noteHtml = it.note ? '<span class="muted" style="font-size:12.5px">' + esc(it.note) + '</span>' : '';
      return '<div class="nr-row' + (on ? '' : ' is-off') + '">' +
        '<div class="nr-row-main"><strong>' + esc(it.name) + '</strong>' + stTag + fsTag + noteHtml + '</div>' +
        '<div class="nr-row-acts">' +
          '<button type="button" class="ant-btn ant-btn-sm" data-nr-act="edit" data-id="' + esc(it.id) + '">编辑</button>' +
          '<button type="button" class="ant-btn ant-btn-sm" data-nr-act="toggle" data-id="' + esc(it.id) + '">' + (on ? '停用' : '启用') + '</button>' +
          '<button type="button" class="ant-btn ant-btn-sm ant-btn-danger" data-nr-act="delete" data-id="' + esc(it.id) + '">删除</button>' +
        '</div></div>';
    }}).join('');
  }}

  function resetExtForm() {{
    document.getElementById('nr-f-id').value = '';
    document.getElementById('nr-f-name').value = '';
    document.getElementById('nr-f-phone').value = '';
    document.getElementById('nr-f-note').value = '';
    document.getElementById('nr-ext-summary-txt').textContent = '添加外部人员或编辑备注';
  }}

  async function saveRecipient(payload) {{
    var resp = await fetch("/api/national-recipients", {{
      method: 'POST',
      credentials: 'same-origin',
      headers: {{ 'Content-Type': 'application/json' }},
      body: JSON.stringify(payload)
    }});
    var data = await resp.json();
    if (!resp.ok || !data.ok) throw new Error(data.error || '保存失败');
    state.items = data.items || [];
    renderPills();
    renderItems();
    toast('success', '已保存全国收件人');
  }}

  var openBtn = document.getElementById('nr-open-btn');
  if (openBtn) openBtn.addEventListener('click', openModal);
  document.getElementById('nr-close').addEventListener('click', closeModal);
  document.getElementById('nr-done').addEventListener('click', closeModal);
  modal.addEventListener('click', function(e){{ if (e.target === modal) closeModal(); }});
  document.getElementById('nr-staff-search').addEventListener('input', renderStaff);

  document.getElementById('nr-staff-list').addEventListener('click', async function(e){{
    var btn = e.target.closest('.nr-staff-opt');
    if (!btn) return;
    try {{
      await saveRecipient({{
        name: btn.getAttribute('data-name') || '',
        open_id: btn.getAttribute('data-oid') || '',
        dir_key: btn.getAttribute('data-dkey') || ''
      }});
    }} catch (err) {{
      toast('error', err.message || '添加失败');
    }}
  }});

  document.getElementById('nr-ext-reset').addEventListener('click', resetExtForm);
  document.getElementById('nr-ext-form').addEventListener('submit', async function(e){{
    e.preventDefault();
    try {{
      await saveRecipient({{
        id: document.getElementById('nr-f-id').value.trim(),
        name: document.getElementById('nr-f-name').value.trim(),
        phone: document.getElementById('nr-f-phone').value.trim(),
        note: document.getElementById('nr-f-note').value.trim()
      }});
      resetExtForm();
    }} catch (err) {{
      toast('error', err.message || '保存失败');
    }}
  }});

  document.getElementById('nr-items-list').addEventListener('click', async function(e){{
    var btn = e.target.closest('[data-nr-act]');
    if (!btn) return;
    var act = btn.getAttribute('data-nr-act');
    var rid = btn.getAttribute('data-id');
    var it = (state.items || []).find(function(x){{ return x.id === rid; }});
    if (!it) return;
    if (act === 'edit') {{
      document.getElementById('nr-f-id').value = it.id;
      document.getElementById('nr-f-name').value = it.name || '';
      document.getElementById('nr-f-phone').value = '';
      document.getElementById('nr-f-note').value = it.note || '';
      document.getElementById('nr-ext-summary-txt').textContent = '编辑：' + (it.name || '');
      document.getElementById('nr-ext-details').open = true;
    }} else if (act === 'toggle') {{
      try {{
        var r = await fetch("/api/national-recipients/" + encodeURIComponent(rid) + "/toggle", {{
          method: 'POST', credentials: 'same-origin',
          headers: {{ 'Content-Type': 'application/json' }},
          body: JSON.stringify({{ enabled: !it.enabled }})
        }});
        var d = await r.json();
        if (!r.ok || !d.ok) throw new Error(d.error || '操作失败');
        state.items = d.items || [];
        renderPills();
        renderItems();
        toast('success', it.enabled ? '已停用' : '已启用');
      }} catch (err) {{ toast('error', err.message || '操作失败'); }}
    }} else if (act === 'delete') {{
      pendingDel = it;
      document.getElementById('nr-confirm-msg').textContent = '确认删除全国收件人「' + (it.name || '') + '」？删除后将不再接收全国通知与待办。';
      confirmModal.classList.add('is-open');
      syncScrollLock();
    }}
  }});

  document.getElementById('nr-confirm-close').addEventListener('click', closeConfirm);
  document.getElementById('nr-confirm-cancel').addEventListener('click', closeConfirm);
  confirmModal.addEventListener('click', function(e){{ if (e.target === confirmModal) closeConfirm(); }});
  document.getElementById('nr-confirm-ok').addEventListener('click', async function(){{
    if (!pendingDel) return;
    var rid = pendingDel.id;
    closeConfirm();
    try {{
      var r = await fetch("/api/national-recipients/" + encodeURIComponent(rid) + "/delete", {{
        method: 'POST', credentials: 'same-origin'
      }});
      var d = await r.json();
      if (!r.ok || !d.ok) throw new Error(d.error || '删除失败');
      state.items = d.items || [];
      renderPills();
      renderItems();
      toast('success', '已删除');
    }} catch (err) {{ toast('error', err.message || '删除失败'); }}
  }});

  document.addEventListener('keydown', function(e){{
    if (e.key === 'Escape') {{
      if (confirmModal.classList.contains('is-open')) closeConfirm();
      else if (modal.classList.contains('is-open')) closeModal();
    }}
  }});
}})();
</script>
"""
