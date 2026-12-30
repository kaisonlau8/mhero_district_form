"""门店主数据：模板种子 + 多维表格（参与考核特约店清单）同步。

多维表格只读：这里调用 scripts/directory_sync.py 里的 _fetch_records()（只发 GET），
结果只写 DB，不写 data/store_directory.json，也不触碰任何飞书写接口。
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import config
from .db import get_meta, set_meta


def _sg_module():
    """延迟加载全平台共享的 mhero_auth.store_groups；离线或缺失时优雅降级为 None。"""
    try:
        from mhero_auth import store_groups as sg  # type: ignore
        return sg
    except ImportError:
        return None


def _fold(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip().casefold()


def store_groups_available() -> bool:
    sg = _sg_module()
    if sg is None:
        return False
    try:
        return bool(sg.is_available())
    except Exception:  # noqa: BLE001
        return False


def store_groups_signature() -> str:
    """当前生效 store_groups 快照的轻量签名；不可用或禁用时返回空串。"""
    sg = _sg_module()
    if sg is None:
        return ""
    try:
        sig = sg.snapshot_signature()
        if sig is not None:
            return f"{sig[0]}:{sig[1]}:{sig[2]}"
        # HTTP 回退场景：首次未加载时触发一次轻量加载再取签名
        if os.getenv("MHERO_GROUPS_URL", "").strip() and sg.is_available():
            sig = sg.snapshot_signature()
            if sig is not None:
                return f"{sig[0]}:{sig[1]}:{sig[2]}"
    except Exception:  # noqa: BLE001
        pass
    return ""


def _resolve_sg_token(sg, token: str) -> dict[str, Any] | None:
    if not token:
        return None
    res = sg.resolve_store(token)
    if res is None:
        up = token.upper()
        if up != token:
            res = sg.resolve_store(up)
    return res


def resolve_store_mapping(
    code: Any = None,
    name: Any = None,
    *,
    allow_name_fallback: bool = True,
) -> dict[str, Any] | None:
    """实时调用 mhero_auth.store_groups 解析原始门店编码/名称/别名。

    返回：
    - `{"code", "name", "region", "region_full", "status": "mapped"}`（region 为 reportdb 口径短区名）
    - `{"code": "", "name": "", "region": None, "region_full": "", "status": "non_store" | "pending"}`
    - `None`（未配置/不可用/未命中）
    """
    sg = _sg_module()
    if sg is None:
        return None
    try:
        if not sg.is_available():
            return None
    except Exception:  # noqa: BLE001
        return None

    c = str(code or "").strip()
    n = str(name or "").strip()
    c_pending: dict[str, Any] | None = None

    if c:
        res = _resolve_sg_token(sg, c)
        if res is not None:
            status = str(res.get("status") or "")
            if status == "mapped" and res.get("code") and res.get("name"):
                reg_full = str(res.get("region") or "").strip()
                return {
                    "code": str(res["code"]).strip(),
                    "name": str(res["name"]).strip(),
                    "region": norm_region(reg_full),
                    "region_full": reg_full,
                    "status": "mapped",
                }
            if status == "non_store":
                return {"code": "", "name": "", "region": None, "region_full": "", "status": "non_store"}
            c_pending = {"code": "", "name": "", "region": None, "region_full": "", "status": status or "pending"}

    if (allow_name_fallback or not c) and n:
        res = sg.resolve_store(n)
        if res is not None:
            status = str(res.get("status") or "")
            if status == "mapped" and res.get("code") and res.get("name"):
                reg_full = str(res.get("region") or "").strip()
                return {
                    "code": str(res["code"]).strip(),
                    "name": str(res["name"]).strip(),
                    "region": norm_region(reg_full),
                    "region_full": reg_full,
                    "status": "mapped",
                }
            if status == "non_store":
                return {"code": "", "name": "", "region": None, "region_full": "", "status": "non_store"}
            return {"code": "", "name": "", "region": None, "region_full": "", "status": status or "pending"}

    return c_pending


def build_store_resolver(conn: sqlite3.Connection) -> Callable[..., dict[str, Any] | None]:
    """构建结合「门店关联（store_groups）」与本库启用门店表（stores WHERE active=1）的实时解析器。

    - 若 store_groups 将原始门店显式标为 non_store → 返回 None（不误归属）；
    - 若 store_groups 映射到标准门店且该标准门店在本库处于启用状态 → 返回标准门店 dict，并附 `_sg_region`、`_sg_mapped=True`；
    - 离线或未命中 store_groups 时平滑回退到本库 stores 表的 code/name 匹配。
    """
    by_code: dict[str, dict[str, Any]] = {}
    by_name: dict[str, dict[str, Any]] = {}
    for r in conn.execute("SELECT * FROM stores WHERE active=1 ORDER BY seq, code"):
        d = dict(r)
        cf = _fold(d.get("code"))
        nf = _fold(d.get("name"))
        if cf:
            by_code[cf] = d
        if nf:
            by_name.setdefault(nf, d)

    sg_ready = store_groups_available()

    def resolve(code: Any = None, name: Any = None, *, allow_name_fallback: bool = True) -> dict[str, Any] | None:
        if sg_ready:
            sg_res = resolve_store_mapping(code, name, allow_name_fallback=allow_name_fallback)
            if sg_res is not None:
                if sg_res["status"] == "non_store":
                    return None
                if sg_res["status"] == "mapped":
                    st = by_code.get(_fold(sg_res["code"])) or by_name.get(_fold(sg_res["name"]))
                    if st is not None:
                        return {
                            **st,
                            "_sg_region": sg_res["region"],
                            "_sg_region_full": sg_res["region_full"],
                            "_sg_mapped": True,
                        }
        cf = _fold(code)
        if cf and cf in by_code:
            return by_code[cf]
        if allow_name_fallback or not cf:
            nf = _fold(name)
            if nf and nf in by_name:
                return by_name[nf]
        return None

    return resolve


def expand_store_match_keys(
    conn: sqlite3.Connection,
    *,
    store: str = "",
    region: str = "",
    store_codes: set[str] | None = None,
) -> tuple[set[str], set[str]]:
    """展开目标门店（或区域/编码集合）对应的全部匹配键 `(codes_lower, names_lower)`。

    包含标准门店自身编码与名称，以及 `store_groups` 中映射到目标标准门店的全部历史旧店编码、旧店名与别名。
    """
    codes: set[str] = set()
    names: set[str] = set()
    target_codes: set[str] = set()

    if store_codes is not None:
        for c in store_codes:
            cf = _fold(c)
            if cf:
                target_codes.add(cf)
                codes.add(cf)
        if target_codes:
            for r in conn.execute("SELECT code, name FROM stores WHERE active=1"):
                cf = _fold(r["code"])
                if cf in target_codes:
                    nf = _fold(r["name"])
                    if nf:
                        names.add(nf)
    elif store:
        raw = str(store).strip()
        rf = _fold(raw)
        if rf:
            names.add(rf)
        resolver = build_store_resolver(conn)
        st = resolver(raw, raw, allow_name_fallback=True)
        if st is not None:
            cf = _fold(st.get("code"))
            nf = _fold(st.get("name"))
            if cf:
                target_codes.add(cf)
                codes.add(cf)
            if nf:
                names.add(nf)
        else:
            # 可能是编码本身
            if rf:
                codes.add(rf)
    elif region:
        reg_norm = norm_region(region) or str(region).strip()
        for r in conn.execute("SELECT code, name FROM stores WHERE active=1 AND region=?", (reg_norm,)):
            cf = _fold(r["code"])
            nf = _fold(r["name"])
            if cf:
                target_codes.add(cf)
                codes.add(cf)
            if nf:
                names.add(nf)

    if not target_codes or not store_groups_available():
        return codes, names

    sg = _sg_module()
    if sg is None:
        return codes, names
    try:
        for item in sg.list_stores():
            cf = _fold(item.get("code"))
            if cf not in target_codes:
                continue
            codes.add(cf)
            nf = _fold(item.get("name"))
            if nf:
                names.add(nf)
            for al in item.get("aliases") or []:
                af = _fold(al)
                if af:
                    names.add(af)
        for raw_name, rec in sg.get_store_mappings().items():
            if not isinstance(rec, dict) or rec.get("status") != "mapped":
                continue
            tcf = _fold(rec.get("target_code"))
            if tcf not in target_codes:
                continue
            rnf = _fold(raw_name)
            if rnf:
                names.add(rnf)
            rcf = _fold(rec.get("raw_code"))
            if rcf:
                codes.add(rcf)
    except Exception:  # noqa: BLE001
        pass
    return codes, names


def _now() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sup_name(v: Any) -> str | None:
    """督导可能是字符串，或 directory_sync 的 {name, open_id, phone} 结构。"""
    if isinstance(v, dict):
        v = v.get("name")
    v = str(v).strip() if v else ""
    return v or None


_HUAZHONG_ALIASES = frozenset({
    "华中1区", "华中2区", "华中一区", "华中二区",
    "华中1", "华中2", "华中一", "华中二",
})


def norm_region(v: Any) -> str | None:
    """区域名归一：去空白、结尾一个「区」；华中1区/华中2区等旧别名统一归为「华中」。"""
    t = re.sub(r"\s+", "", str(v)) if v else ""
    if not t:
        return None
    if t in _HUAZHONG_ALIASES:
        return "华中"
    if t.endswith("区") and len(t) > 1:
        t = t[:-1]
    if t in _HUAZHONG_ALIASES:
        return "华中"
    return t or None


NO_REGION = "无区域"  # DMS 区域为空时的区域口径（不再回退多维表格区域）


class StoreSyncAborted(RuntimeError):
    """多维表格返回的门店名单为空或明显偏少：放弃本次同步，保留现有门店表。"""


def upsert_stores(
    conn: sqlite3.Connection,
    rows: list[dict[str, Any]],
    *,
    authoritative: bool | None = None,
    source: str = "bitable",
    min_ratio: float | None = None,
) -> dict[str, int]:
    """rows: [{code,name,region,province,city,district}]。
    - 已有门店：更新名称/省市区和多维表格区域（bitable_region），保留 DMS 归属的 region。
    - 新门店：追加到 seq 末尾（active=1），region 先为 NULL，待 apply_dms_regions 写入。
    - 多维表格区域只写 bitable_region（仅信息展示），不参与门店区域归属。
    - authoritative=True（默认，多维表格为唯一来源）：不在清单里的门店 active=0，in_bitable=0。
    - 安全闸：清单为空，或有效门店数 < 当前启用门店数 × min_ratio（默认 50%）→ 抛 StoreSyncAborted，什么都不改。
    """
    if authoritative is None:
        authoritative = config.stores_authoritative()
    if min_ratio is None:
        min_ratio = config.STORE_SYNC_MIN_RATIO
    incoming = {str(r.get("code") or "").strip() for r in rows} - {""}
    current_active = conn.execute("SELECT COUNT(*) FROM stores WHERE active=1").fetchone()[0]
    if not incoming:
        raise StoreSyncAborted("多维表格返回的门店名单为空，已放弃同步，保留现有门店表")
    if authoritative and current_active and len(incoming) < current_active * min_ratio:
        raise StoreSyncAborted(
            f"多维表格只返回 {len(incoming)} 家门店，少于当前启用门店 {current_active} 家的 {int(min_ratio*100)}%，已放弃同步，保留现有门店表")
    added = updated = deactivated = 0
    seen: set[str] = set()
    with conn:
        max_seq = conn.execute("SELECT COALESCE(MAX(seq),0) FROM stores").fetchone()[0]
        for r in rows:
            code = str(r.get("code") or "").strip()
            if not code:
                continue
            seen.add(code)
            r = dict(r, region=norm_region(r.get("region")))
            cur = conn.execute("SELECT code,name FROM stores WHERE code=?", (code,)).fetchone()
            if cur:
                conn.execute(
                    "UPDATE stores SET name=?, bitable_region=?, province=?, city=?, district=?, in_bitable=1,"
                    " active=1, source=?, updated_at=? WHERE code=?",
                    (r.get("name") or cur["name"], r.get("region"), r.get("province"),
                     r.get("city"), r.get("district"), source, _now(), code),
                )
                if "supervisor" in r:
                    conn.execute("UPDATE stores SET supervisor=?, supervisor_phone=? WHERE code=?",
                                 (_sup_name(r.get("supervisor")), _sup_phone(r), code))
                updated += 1
            else:
                max_seq += 1
                conn.execute(
                    "INSERT INTO stores(code,name,region,bitable_region,province,city,district,seq,active,source,in_bitable,updated_at)"
                    " VALUES (?,?,NULL,?,?,?,?,?,1,?,1,?)",
                    (code, r.get("name") or code, r.get("region"), r.get("province"), r.get("city"),
                     r.get("district"), max_seq, source, _now()),
                )
                if "supervisor" in r:
                    conn.execute("UPDATE stores SET supervisor=?, supervisor_phone=? WHERE code=?",
                                 (_sup_name(r.get("supervisor")), _sup_phone(r), code))
                added += 1
        if authoritative and seen:
            cur = conn.execute(
                f"UPDATE stores SET active=0, in_bitable=0 WHERE active=1 AND code NOT IN ({','.join('?' * len(seen))})",
                tuple(seen),
            )
            deactivated = cur.rowcount
        missing = conn.execute("SELECT COUNT(*) FROM stores WHERE in_bitable=0 AND active=1").fetchone()[0]
    set_meta(conn, "stores_synced_at", _now())
    set_meta(conn, "stores_source", source)
    return {"added": added, "updated": updated, "deactivated": deactivated, "active_not_in_bitable": missing,
            "total": conn.execute("SELECT COUNT(*) FROM stores WHERE active=1").fetchone()[0]}


def _sup_phone(r: dict) -> str | None:
    """多维表格「督导手机号」→ 11 位手机号（去掉 +86 / 空格）；目录缓存里 supervisor 是 {name, phone, open_id}。"""
    raw = r.get("supervisor_phone")
    if raw is None and isinstance(r.get("supervisor"), dict):
        raw = r["supervisor"].get("phone")
    digits = re.sub(r"\D", "", str(raw or ""))
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits if re.fullmatch(r"1\d{10}", digits) else None


def sync_direct_segment_from_groups(conn: sqlite3.Connection, groups_export: Path | str | None = None) -> int:
    """从「门店与用户分群（m-hero-groups）」的 direct-stores 分群同步直营门店标记（stores.direct_order）。

    优先经由共享 `mhero_auth.store_groups`（支持热重载与 HTTP 回退），显式传参时直接读取指定文件；
    未配置或不可用时保持原有 direct_order 不变。
    """
    direct_codes: list[str] = []
    if groups_export is not None:
        path = Path(str(groups_export)).expanduser()
        if not path.is_file():
            return 0
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        for seg in (data.get("segments") or []) if isinstance(data, dict) else []:
            if isinstance(seg, dict) and seg.get("slug") == "direct-stores":
                direct_codes = [str(c).strip() for c in (seg.get("store_codes") or []) if str(c).strip()]
                break
    else:
        sg = _sg_module()
        segs: list[dict[str, Any]] = []
        if sg is not None:
            try:
                if sg.is_available():
                    segs = sg.list_segments()
            except Exception:  # noqa: BLE001
                segs = []
        if not segs:
            raw = os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip()
            if raw:
                path = Path(raw).expanduser()
                if path.is_file():
                    try:
                        data = json.loads(path.read_text(encoding="utf-8"))
                        if isinstance(data, dict) and isinstance(data.get("segments"), list):
                            segs = data["segments"]
                    except (OSError, ValueError):
                        segs = []
        for seg in segs:
            if isinstance(seg, dict) and seg.get("slug") == "direct-stores":
                direct_codes = [str(c).strip() for c in (seg.get("store_codes") or []) if str(c).strip()]
                break
    if not direct_codes:
        return 0
    # 校验门店表含 direct_order 列
    cols = {r[1] for r in conn.execute("PRAGMA table_info(stores)")}
    if "direct_order" not in cols:
        return 0
    existing_order = {
        r["code"]: r["direct_order"]
        for r in conn.execute("SELECT code, direct_order FROM stores WHERE direct_order IS NOT NULL")
    }
    ordered = sorted(
        direct_codes,
        key=lambda c: (existing_order.get(c) is None, existing_order.get(c) or 99999, c),
    )
    with conn:
        conn.execute("UPDATE stores SET direct_order = NULL")
        updated = 0
        for idx, code in enumerate(ordered, 1):
            cur = conn.execute("UPDATE stores SET direct_order = ? WHERE code = ? AND active = 1", (idx, code))
            updated += int(cur.rowcount or 0)
    set_meta(conn, "direct_segment_synced_at", _now())
    return updated


def sync_from_directory_json(conn: sqlite3.Connection, path: Path | None = None, **kw) -> dict[str, int]:
    """用本地缓存 data/store_directory.json（directory_sync 写出的文件）更新门店表。离线可用。"""
    p = Path(path) if path else config.PROJECT_ROOT / "data" / "store_directory.json"
    data = json.loads(p.read_text(encoding="utf-8"))
    res = upsert_stores(conn, data.get("stores") or [], source="directory_json", **kw)
    set_meta(conn, "stores_directory_synced_at", str(data.get("synced_at") or ""))
    sync_direct_segment_from_groups(conn)
    return res


_LIVE_CONTACTS_LOCK = threading.Lock()
_LIVE_CONTACTS_STATE: dict[str, Any] = {"checked_at": 0.0, "sig": ""}


def maybe_refresh_from_contacts_export(conn: sqlite3.Connection, *, min_interval: float = 2.0) -> bool:
    """当 MHERO_CONTACTS_EXPORT_PATH（及可选 MHERO_GROUPS_EXPORT_PATH）更新时，轻量增量刷新门店表。

    仅在显式配置了 MHERO_CONTACTS_EXPORT_PATH 且文件存在时启用；按 mtime 节流，无变化时几乎零开销。
    """
    raw_c = os.getenv("MHERO_CONTACTS_EXPORT_PATH", "").strip()
    if not raw_c:
        return False
    now_mono = time.monotonic()
    with _LIVE_CONTACTS_LOCK:
        if min_interval > 0 and (now_mono - float(_LIVE_CONTACTS_STATE["checked_at"])) < min_interval:
            return False
        _LIVE_CONTACTS_STATE["checked_at"] = now_mono
        c_path = Path(raw_c).expanduser()
        try:
            c_st = c_path.stat()
            if not c_path.is_file():
                return False
        except OSError:
            return False
        sig_parts = [f"{c_path}:{c_st.st_mtime_ns}:{c_st.st_size}"]
        raw_g = os.getenv("MHERO_GROUPS_EXPORT_PATH", "").strip()
        if raw_g:
            try:
                g_path = Path(raw_g).expanduser()
                if g_path.is_file():
                    g_st = g_path.stat()
                    sig_parts.append(f"{g_path}:{g_st.st_mtime_ns}:{g_st.st_size}")
            except OSError:
                pass
        sig = "|".join(sig_parts)
        if sig == _LIVE_CONTACTS_STATE["sig"]:
            return False
        try:
            saved = get_meta(conn, "contacts_live_sig")
            if saved == sig:
                _LIVE_CONTACTS_STATE["sig"] = sig
                return False
            sync_from_directory_json(conn, path=c_path)
            set_meta(conn, "contacts_live_sig", sig)
            _LIVE_CONTACTS_STATE["sig"] = sig
            return True
        except (OSError, ValueError, StoreSyncAborted, sqlite3.Error):
            return False


def sync_from_contacts(conn: sqlite3.Connection, **kw) -> dict[str, int]:
    """从「猛士联络人」同步门店与督导（MHERO_CONTACTS_URL / MHERO_CONTACTS_EXPORT_PATH），只写 DB。"""
    scripts = str(config.PROJECT_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import directory_sync as ds  # noqa: WPS433

    stores, _ = ds.fetch_contacts_stores()
    if not stores:
        raise StoreSyncAborted("猛士联络人未返回有效门店，已放弃同步，保留现有门店表")
    res = upsert_stores(conn, stores, source="contacts", **kw)
    set_meta(conn, "stores_directory_synced_at", _now())
    sync_direct_segment_from_groups(conn)
    return res


def sync_from_bitable(conn: sqlite3.Connection, **kw) -> dict[str, int]:
    """同步门店表：优先从「猛士联络人」读取；未配置联络人源时才回退旧多维表格只读 GET。"""
    scripts = str(config.PROJECT_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import directory_sync as ds  # noqa: WPS433

    if ds.contacts_configured():
        return sync_from_contacts(conn, **kw)

    stores = []
    for fields in ds._fetch_records():
        code = ds._field_text(fields.get("店代码") or fields.get("门店编码"))
        if not code:
            continue
        stores.append({
            "code": code,
            "name": ds._field_text(fields.get("店名称") or fields.get("门店名称")),
            "region": ds._field_text(fields.get("区域")),
            "province": ds._field_text(fields.get("门店省")),
            "city": ds._field_text(fields.get("门店市")),
            "district": ds._field_text(fields.get("门店区")),
            "supervisor": (ds._parse_user(fields.get("督导")) or (None,))[0],
            "supervisor_phone": ds._field_text(fields.get("督导手机号")),
        })
    if not stores:
        raise StoreSyncAborted("参与考核特约店清单未返回有效门店，已放弃同步，保留现有门店表")
    res = upsert_stores(conn, stores, source="bitable", **kw)
    set_meta(conn, "stores_directory_synced_at", _now())
    return res


_LIVE_GROUPS_LOCK = threading.RLock()
_LIVE_GROUPS_STATE: dict[str, str] = {}
_LIVE_GROUPS_REMAP_STATE: dict[tuple[str, str], str] = {}
_LIVE_GROUPS_CALC_STATE: dict[tuple[str, str], str] = {}


def reset_live_refresh_state() -> None:
    """清空门店关联与联络人热刷新内存缓存（供单测或显式刷新调用）。"""
    with _LIVE_CONTACTS_LOCK:
        _LIVE_CONTACTS_STATE.update({"checked_at": 0.0, "sig": ""})
    with _LIVE_GROUPS_LOCK:
        _LIVE_GROUPS_STATE.clear()
        _LIVE_GROUPS_REMAP_STATE.clear()
        _LIVE_GROUPS_CALC_STATE.clear()


def _conn_db_key(conn: sqlite3.Connection) -> str:
    try:
        row = conn.execute("PRAGMA database_list").fetchone()
        dbfile = str(row[2] or "").strip() if row else ""
        if dbfile:
            return dbfile
    except sqlite3.Error:
        pass
    return f"mem:{id(conn)}"


def _remap_snapshot_rows(conn: sqlite3.Connection, snap: str) -> None:
    """按最新门店表与「门店关联」映射重算单个快照明细行的 region 与 in_scope，并刷新最新快照门店区域。"""
    from .datasets import DATASETS

    lookup = region_lookup_factory(conn)
    with conn:
        for ds in DATASETS:
            if not ds.has_region:
                continue
            rows = conn.execute(
                f"SELECT row_no,{ds.store_code_col},{ds.store_name_col},src_region FROM {ds.table} WHERE snapshot_date=?",
                (snap,),
            ).fetchall()
            if not rows:
                continue
            conn.executemany(
                f"UPDATE {ds.table} SET region=?, in_scope=? WHERE snapshot_date=? AND row_no=?",
                [(*lookup(r[1], r[2], r[3]), snap, r[0]) for r in rows],
            )
    apply_dms_regions(conn, snap)


def mark_snapshot_store_groups_sig(
    conn: sqlite3.Connection,
    snap: str,
    *,
    remapped: bool = False,
    calculated: bool = False,
) -> None:
    """记录快照已与当前 store_groups 签名对齐，避免紧随其后的查询重复重算。"""
    sig = store_groups_signature()
    if not sig or not snap:
        return
    db_key = _conn_db_key(conn)
    with _LIVE_GROUPS_LOCK:
        if remapped:
            set_meta(conn, f"store_groups_remap_sig:{snap}", sig)
            _LIVE_GROUPS_REMAP_STATE[(db_key, snap)] = sig
        if calculated:
            set_meta(conn, f"store_groups_calc_sig:{snap}", sig)
            _LIVE_GROUPS_CALC_STATE[(db_key, snap)] = sig


def maybe_refresh_from_store_groups(
    conn: sqlite3.Connection,
    *,
    snap: str | None = None,
    recompute_results: bool = True,
) -> bool:
    """当「门店关联（store_groups.json）」发生变化时，零重启实时刷新直营分群、明细归属与汇总缓存。

    - 无变化时仅做一次 `stat()` 与内存比对，微秒级返回 False；
    - 变化时按需仅重算目标快照（或最新快照），避免阻塞全历史快照；
    - `store_groups` 不可用/禁用时直接返回 False，零副作用。
    """
    sig = store_groups_signature()
    if not sig:
        return False

    db_key = _conn_db_key(conn)
    with _LIVE_GROUPS_LOCK:
        global_ok = _LIVE_GROUPS_STATE.get(db_key) == sig
        if global_ok:
            if not snap:
                return False
            remap_ok = _LIVE_GROUPS_REMAP_STATE.get((db_key, snap)) == sig
            calc_ok = (not recompute_results) or (_LIVE_GROUPS_CALC_STATE.get((db_key, snap)) == sig)
            if remap_ok and calc_ok:
                return False

        changed = False
        try:
            saved_global = get_meta(conn, "store_groups_live_sig")
            if saved_global != sig:
                sync_direct_segment_from_groups(conn)
                set_meta(conn, "store_groups_live_sig", sig)
                changed = True
            _LIVE_GROUPS_STATE[db_key] = sig

            target_snap = snap
            if not target_snap:
                row = conn.execute("SELECT MAX(snapshot_date) FROM snapshots").fetchone()
                target_snap = row[0] if row and row[0] else None

            if target_snap:
                remap_key = f"store_groups_remap_sig:{target_snap}"
                calc_key = f"store_groups_calc_sig:{target_snap}"
                need_remap = get_meta(conn, remap_key) != sig
                if need_remap:
                    _remap_snapshot_rows(conn, target_snap)
                    set_meta(conn, remap_key, sig)
                    changed = True
                _LIVE_GROUPS_REMAP_STATE[(db_key, target_snap)] = sig

                if recompute_results and (need_remap or get_meta(conn, calc_key) != sig):
                    from . import calc

                    calc.compute_and_store(conn, target_snap)
                    set_meta(conn, calc_key, sig)
                    changed = True
                if recompute_results:
                    _LIVE_GROUPS_CALC_STATE[(db_key, target_snap)] = sig
        except (OSError, ValueError, sqlite3.Error):
            return False
        return changed


def ensure_snapshot_mapped(
    conn: sqlite3.Connection,
    snap: str,
    *,
    recompute_results: bool = True,
) -> bool:
    """确保指定快照已按当前最新「门店关联」映射归属（有变更时毫秒级自动增量刷新）。"""
    return maybe_refresh_from_store_groups(conn, snap=snap, recompute_results=recompute_results)


def region_lookup_factory(conn: sqlite3.Connection):
    """返回 f(code, name, src_region=None)->(region|None, in_scope)。
    是否参与考核（in_scope）认启用中的标准门店，并通过「门店关联」将历史旧店/销售店/别名动态归属至标准门店；
    明确标为 non_store 的原始门店返回 (None, 0)。
    已通过门店关联解析出标准售后区域时优先采用标准售后区域，否则取 DMS 导出的区域列（归一后）；DMS 为空 → 「无区域」。"""
    resolver = build_store_resolver(conn)

    def lookup(code: Any, name: Any, src_region: Any = None) -> tuple[str | None, int]:
        st = resolver(code, name, allow_name_fallback=True)
        if st is None:
            return None, 0
        sg_reg = st.get("_sg_region") if st.get("_sg_mapped") else None
        return (sg_reg or norm_region(src_region) or NO_REGION), 1

    return lookup


def apply_dms_regions(conn: sqlite3.Connection, snap: str) -> dict[str, Any]:
    """把门店表的 region 设为该快照 DMS 导出里该店出现最多的区域（归一后）；结合「门店关联」把旧店/别名投票归并至标准门店。
    只在 snap 是最新快照时执行（门店表只反映最新状态）。
    返回 {changed:[...], fallback_rows:{ds:n}, fallback_stores:[...]}；fallback 现指落到「无区域」的明细行/门店。"""
    from .datasets import DATASETS
    latest = conn.execute("SELECT MAX(snapshot_date) FROM snapshots").fetchone()[0]
    if latest and snap < latest:
        return {"skipped": True}
    votes: dict[str, dict[str, int]] = {}
    fb_rows: dict[str, int] = {}
    fb_stores: set[str] = set()
    resolver = build_store_resolver(conn)
    sg_ready = store_groups_available()
    sg_regions_by_code: dict[str, str] = {}
    if sg_ready:
        sg = _sg_module()
        if sg is not None:
            try:
                for item in sg.list_stores():
                    cf = _fold(item.get("code"))
                    rg = norm_region(item.get("region"))
                    if cf and rg:
                        sg_regions_by_code[cf] = rg
            except Exception:  # noqa: BLE001
                pass
    for ds in DATASETS:
        if not ds.has_region:
            continue
        for r in conn.execute(
            f"SELECT {ds.store_code_col} c, {ds.store_name_col} n, src_region, region FROM {ds.table} WHERE snapshot_date=? AND in_scope=1", (snap,)):
            st = resolver(r["c"], r["n"], allow_name_fallback=True)
            key = _fold(st["code"]) if st is not None else _fold(r["c"])
            d = (st.get("_sg_region") if (st is not None and st.get("_sg_mapped")) else None) or norm_region(r["src_region"])
            if d:
                if key:
                    votes.setdefault(key, {}).setdefault(d, 0)
                    votes[key][d] += 1
            else:
                fb_rows[ds.key] = fb_rows.get(ds.key, 0) + 1
    changed = []
    with conn:
        for s in conn.execute("SELECT code,name,region FROM stores WHERE active=1").fetchall():
            cf = _fold(s["code"])
            v = votes.get(cf)
            if v:
                new = max(v.items(), key=lambda kv: kv[1])[0]
            elif cf in sg_regions_by_code:
                new = sg_regions_by_code[cf]
            else:
                new = NO_REGION
            if new == NO_REGION:
                fb_stores.add(s["code"] or "")
            if new != s["region"]:
                conn.execute("UPDATE stores SET region=? WHERE code=?", (new, s["code"]))
                changed.append((s["code"], s["name"], s["region"], new))
    return {"changed": changed, "fallback_rows": fb_rows, "fallback_stores": sorted(fb_stores)}
