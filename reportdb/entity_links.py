"""全平台人/车/门店专属档案链接与批量反查适配器（基于 mhero_auth.store_groups，支持优雅降级）。"""

from __future__ import annotations

import os
from typing import Any, Callable, Iterable
from urllib.parse import quote

VIN_COL_KEYS = frozenset({"vin", "vehicle_vin", "chassis_no"})
VIN_COL_LABELS = frozenset({"VIN", "车架号", "底盘号"})

OWNER_ID_COL_KEYS = frozenset({"owner_id", "customer_id", "user_id"})
OWNER_ID_COL_LABELS = frozenset({"客户编号", "车主ID", "用车人ID"})

OWNER_NAME_COL_KEYS = frozenset({"owner_name", "customer_name"})
OWNER_NAME_COL_LABELS = frozenset({"车主姓名", "车主名称", "客户姓名", "车主"})

USER_NAME_COL_KEYS = frozenset({"user_name"})
USER_NAME_COL_LABELS = frozenset({"用车人姓名", "用车人名称"})

STORE_NAME_TO_CODE_COL: dict[str, str] = {
    "store_name": "store_code",
    "actual_store_name": "actual_store_code",
    "insure_store_name": "insure_store_code",
    "renew_store_name": "renew_store_code",
}

STORE_SYSTEM_ROUTES: tuple[tuple[str, str, str, str, int], ...] = (
    ("groups", "门店总档案", "总档案", "/segments/stores/{code}", 9016),
    ("contacts", "猛士联络人", "联络人", "/contacts/stores/{code}", 9015),
    ("cleaner", "企业微信管理", "企业微信", "/timeout/stores/{code}", 5001),
    ("report", "区域报表", "区域报表", "/report/stores/{code}", 9013),
    ("nss", "NSS 问卷提醒", "NSS 回访", "/nss/stores/{code}", 9005),
    ("accident", "事故车提醒", "事故车", "/accident/stores/{code}", 9000),
    ("vip", "VIP 保养提醒", "VIP 保养", "/vip/stores/{code}", 9002),
)

_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "testserver", "::1"})
_DISABLED_VALS = frozenset({"0", "off", "false", "disabled", "none"})


def _sg_module():
    try:
        from mhero_auth import store_groups as sg  # type: ignore

        return sg
    except ImportError:
        return None


def host_header_from_request(request: Any) -> str:
    if request is None:
        return ""
    headers = getattr(request, "headers", None)
    if headers is None:
        return ""
    return str(headers.get("x-forwarded-host") or headers.get("host") or "").strip()


def _is_masked_or_empty(val: Any) -> bool:
    s = str(val or "").strip()
    if not s or s in {"-", "—", "N/A", "null", "None"}:
        return True
    if "*" in s:
        return True
    return False


def _is_local_host(host_header: str) -> bool:
    raw_host = str(host_header or "").split(",")[0].strip().lower()
    if not raw_host:
        return False
    host_only = raw_host.split("]")[0].lstrip("[") if raw_host.startswith("[") else raw_host.split(":")[0]
    return host_only in _LOCAL_HOSTS


def segments_public_base(host_header: str = "") -> str:
    sg = _sg_module()
    if sg is not None and hasattr(sg, "segments_public_base"):
        try:
            return str(sg.segments_public_base(host_header or "")).rstrip("/")
        except Exception:  # noqa: BLE001
            pass
    grp = (os.getenv("MHERO_GROUPS_URL") or "").strip().rstrip("/")
    if _is_local_host(host_header) and grp and grp.lower() not in _DISABLED_VALS:
        return grp
    base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
    return f"{base}/segments"


def owner_profile_url(owner_id: Any, *, host_header: str = "") -> str:
    if _is_masked_or_empty(owner_id):
        return ""
    val = str(owner_id).strip()
    sg = _sg_module()
    if sg is not None and hasattr(sg, "owner_profile_url"):
        try:
            return str(sg.owner_profile_url(val, host_header=host_header or ""))
        except Exception:  # noqa: BLE001
            pass
    return f"{segments_public_base(host_header)}/owners/{quote(val, safe='')}"


def vehicle_profile_url(vin: Any, *, host_header: str = "") -> str:
    if _is_masked_or_empty(vin):
        return ""
    val = str(vin).strip().upper()
    sg = _sg_module()
    if sg is not None and hasattr(sg, "vehicle_profile_url"):
        try:
            return str(sg.vehicle_profile_url(val, host_header=host_header or ""))
        except Exception:  # noqa: BLE001
            pass
    return f"{segments_public_base(host_header)}/vehicles/{quote(val, safe='')}"


def store_profile_url(store_code: Any, *, system: str = "groups", host_header: str = "") -> str:
    if _is_masked_or_empty(store_code):
        return ""
    code = str(store_code).strip().upper()
    sg = _sg_module()
    if sg is not None and hasattr(sg, "store_profile_url"):
        try:
            return str(sg.store_profile_url(code, system=system, host_header=host_header or ""))
        except Exception:  # noqa: BLE001
            pass
    routes = getattr(sg, "STORE_SYSTEM_ROUTES", None) if sg is not None else None
    route_list = routes or STORE_SYSTEM_ROUTES
    entry = next((r for r in route_list if r[0] == system), route_list[0])
    sys_id, _lbl, _short, path_tpl, port = entry
    quoted = quote(code, safe="")
    if _is_local_host(host_header):
        env_key = f"MHERO_{sys_id.upper()}_URL"
        override = (os.getenv(env_key) or "").strip().rstrip("/")
        if override and override.lower() not in _DISABLED_VALS:
            return f"{override}/stores/{quoted}"
        return f"http://127.0.0.1:{port}/stores/{quoted}"
    base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
    return f"{base}{path_tpl.format(code=quoted)}"


def build_store_cross_links(
    store_code: Any,
    *,
    current_system: str = "report",
    host_header: str = "",
) -> list[dict[str, Any]]:
    if _is_masked_or_empty(store_code):
        return []
    code = str(store_code).strip().upper()
    sg = _sg_module()
    if sg is not None and hasattr(sg, "build_store_cross_links"):
        try:
            res = sg.build_store_cross_links(code, current_system=current_system, host_header=host_header or "")
            if isinstance(res, list) and res:
                return res
        except Exception:  # noqa: BLE001
            pass
    return [
        {
            "id": sys_id,
            "label": label,
            "short_label": short_label,
            "url": store_profile_url(code, system=sys_id, host_header=host_header),
            "active": sys_id == current_system,
        }
        for sys_id, label, short_label, _path_tpl, _port in STORE_SYSTEM_ROUTES
    ]


def lookup_store_detail(store_code: Any, *, host_header: str = "") -> dict[str, Any]:
    if _is_masked_or_empty(store_code):
        return {}
    code = str(store_code).strip().upper()
    sg = _sg_module()
    if sg is not None and hasattr(sg, "lookup_store_detail"):
        try:
            detail = sg.lookup_store_detail(code, host_header=host_header or "")
            if isinstance(detail, dict) and detail:
                return detail
        except Exception:  # noqa: BLE001
            pass
    if sg is not None and hasattr(sg, "resolve_store"):
        try:
            res = sg.resolve_store(code)
            if isinstance(res, dict) and res.get("code") and str(res.get("status") or "") != "non_store":
                return {
                    **res,
                    "cross_links": build_store_cross_links(res["code"], current_system="report", host_header=host_header),
                }
        except Exception:  # noqa: BLE001
            pass
    return {}


def lookup_vehicles_owners(
    vins: Iterable[Any] = (),
    owner_ids: Iterable[Any] = (),
    *,
    host_header: str = "",
) -> dict[str, dict[str, Any]]:
    clean_vins: list[str] = []
    seen_v: set[str] = set()
    for raw in vins or ():
        if _is_masked_or_empty(raw):
            continue
        v = str(raw).strip().upper()
        if v not in seen_v:
            seen_v.add(v)
            clean_vins.append(v)

    clean_oids: list[str] = []
    seen_o: set[str] = set()
    for raw in owner_ids or ():
        if _is_masked_or_empty(raw):
            continue
        o = str(raw).strip()
        if o not in seen_o:
            seen_o.add(o)
            clean_oids.append(o)

    if not clean_vins and not clean_oids:
        return {"by_vin": {}, "by_owner": {}}

    sg = _sg_module()
    if sg is None or not hasattr(sg, "lookup_vehicles_owners"):
        return {"by_vin": {}, "by_owner": {}}
    try:
        res = sg.lookup_vehicles_owners(
            vins=clean_vins,
            owner_ids=clean_oids,
            host_header=host_header or "",
        )
        if isinstance(res, dict):
            return {
                "by_vin": dict(res.get("by_vin") or {}),
                "by_owner": dict(res.get("by_owner") or {}),
            }
    except Exception:  # noqa: BLE001
        pass
    return {"by_vin": {}, "by_owner": {}}


def resolve_canonical_store_code(
    store_code: Any = "",
    store_name: Any = "",
    *,
    local_resolver: Callable[..., dict[str, Any] | None] | None = None,
) -> str:
    """将原始门店编码/门店名称解析为标准门店编码（用于全站点击直达 /stores/{code}）。"""
    sc = "" if _is_masked_or_empty(store_code) else str(store_code).strip()
    sn = "" if _is_masked_or_empty(store_name) else str(store_name).strip()
    if not sc and not sn:
        return ""

    sg = _sg_module()
    sg_non_store = False
    if sg is not None and hasattr(sg, "resolve_store"):
        for token in (sc, sc.upper() if sc else "", sn):
            if not token:
                continue
            try:
                res = sg.resolve_store(token)
            except Exception:  # noqa: BLE001
                res = None
            if not isinstance(res, dict):
                continue
            st = str(res.get("status") or "").strip().lower()
            if st == "non_store":
                sg_non_store = True
                continue
            code = str(res.get("code") or "").strip().upper()
            if code and st != "pending":
                return code

    if local_resolver is not None:
        try:
            hit = local_resolver(sc or None, sn or None, allow_name_fallback=True)
            if isinstance(hit, dict) and hit.get("code"):
                return str(hit["code"]).strip().upper()
        except Exception:  # noqa: BLE001
            pass

    if sc and not sg_non_store:
        return sc.upper()
    return ""


def is_vin_col(col_key: str, col_label: str = "") -> bool:
    k = str(col_key or "").strip().lower()
    l = str(col_label or "").strip()
    return k in VIN_COL_KEYS or l in VIN_COL_LABELS


def is_owner_id_col(col_key: str, col_label: str = "") -> bool:
    k = str(col_key or "").strip().lower()
    l = str(col_label or "").strip()
    return k in OWNER_ID_COL_KEYS or l in OWNER_ID_COL_LABELS


def is_owner_name_col(col_key: str, col_label: str = "") -> bool:
    k = str(col_key or "").strip().lower()
    l = str(col_label or "").strip()
    return k in OWNER_NAME_COL_KEYS or l in OWNER_NAME_COL_LABELS


def is_user_name_col(col_key: str, col_label: str = "") -> bool:
    k = str(col_key or "").strip().lower()
    l = str(col_label or "").strip()
    return k in USER_NAME_COL_KEYS or l in USER_NAME_COL_LABELS


def is_store_name_col(col_key: str, col_label: str = "") -> bool:
    k = str(col_key or "").strip().lower()
    if k in STORE_NAME_TO_CODE_COL:
        return True
    l = str(col_label or "").strip()
    return bool(l and "门店" in l and "编码" not in l and "大区" not in l and "区域" not in l)


def store_code_col_for(col_key: str) -> str:
    return STORE_NAME_TO_CODE_COL.get(str(col_key or "").strip().lower(), "store_code")


def cols_have_owner_link_col(cols: Iterable[tuple[str, str]]) -> bool:
    return any(
        is_owner_id_col(c, l) or is_owner_name_col(c, l) or is_user_name_col(c, l)
        for c, l in cols
    )


def build_template_helpers(
    request: Any = None,
    *,
    vins: Iterable[Any] = (),
    owner_ids: Iterable[Any] = (),
    enabled: bool = True,
    conn: Any = None,
    date: str = "",
) -> dict[str, Any]:
    host_header = host_header_from_request(request)
    if enabled:
        looked = lookup_vehicles_owners(vins=vins, owner_ids=owner_ids, host_header=host_header)
    else:
        looked = {"by_vin": {}, "by_owner": {}}
    by_vin: dict[str, dict[str, Any]] = looked["by_vin"]
    by_owner: dict[str, dict[str, Any]] = looked["by_owner"]

    local_resolver = None
    if conn is not None:
        try:
            from . import stores as stores_mod

            local_resolver = stores_mod.build_store_resolver(conn)
        except Exception:  # noqa: BLE001
            local_resolver = None

    store_url_cache: dict[tuple[str, str], str] = {}
    date_qs = f"?date={quote(str(date).strip(), safe='')}" if str(date or "").strip() else ""

    def _vehicle_url(vin: Any) -> str:
        if not enabled or _is_masked_or_empty(vin):
            return ""
        v_key = str(vin).strip().upper()
        hit = by_vin.get(v_key)
        if hit and hit.get("vehicle_url"):
            return str(hit["vehicle_url"])
        return vehicle_profile_url(v_key, host_header=host_header)

    def _owner_url(oid: Any) -> str:
        if not enabled or _is_masked_or_empty(oid):
            return ""
        o_key = str(oid).strip()
        hit = by_owner.get(o_key)
        if hit and hit.get("owner_url"):
            return str(hit["owner_url"])
        return owner_profile_url(o_key, host_header=host_header)

    def _entity_for_vin(vin: Any) -> dict[str, Any] | None:
        if not enabled or _is_masked_or_empty(vin):
            return None
        return by_vin.get(str(vin).strip().upper())

    def _owner_url_for_row(row_vin: Any, kind: str = "owner", displayed_name: Any = "") -> str:
        if not enabled or _is_masked_or_empty(row_vin) or _is_masked_or_empty(displayed_name):
            return ""
        hit = by_vin.get(str(row_vin).strip().upper())
        if not hit:
            return ""
        disp = str(displayed_name).strip()
        if kind == "user":
            uid = str(hit.get("user_id") or "").strip()
            if uid:
                return _owner_url(uid)
            oid = str(hit.get("owner_id") or hit.get("primary_person_id") or "").strip()
            o_name = str(hit.get("owner_name") or hit.get("primary_person_name") or "").strip()
            if oid and (not o_name or disp == o_name):
                return _owner_url(oid)
            return ""
        oid = str(hit.get("owner_id") or hit.get("primary_person_id") or "").strip()
        if oid:
            return _owner_url(oid)
        return str(hit.get("owner_url") or "")

    def _store_url(store_code: Any = "", store_name: Any = "") -> str:
        if not enabled:
            return ""
        key = (str(store_code or "").strip(), str(store_name or "").strip())
        if key in store_url_cache:
            return store_url_cache[key]
        code = resolve_canonical_store_code(key[0], key[1], local_resolver=local_resolver)
        url = f"/stores/{quote(code, safe='')}{date_qs}" if code else ""
        store_url_cache[key] = url
        return url

    return {
        "entity_by_vin": by_vin,
        "entity_by_owner": by_owner,
        "vehicle_url": _vehicle_url,
        "owner_url": _owner_url,
        "store_url": _store_url,
        "entity_for_vin": _entity_for_vin,
        "owner_url_for_row": _owner_url_for_row,
        "is_vin_col": is_vin_col,
        "is_owner_id_col": is_owner_id_col,
        "is_owner_name_col": is_owner_name_col,
        "is_user_name_col": is_user_name_col,
        "is_store_name_col": is_store_name_col,
        "store_code_col_for": store_code_col_for,
    }
