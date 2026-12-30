"""全平台人/车专属档案链接与批量反查适配器（基于 mhero_auth.store_groups，支持优雅降级）。"""

from __future__ import annotations

import os
from typing import Any, Iterable
from urllib.parse import quote

VIN_COL_KEYS = frozenset({"vin", "vehicle_vin", "chassis_no"})
VIN_COL_LABELS = frozenset({"VIN", "车架号", "底盘号"})

OWNER_ID_COL_KEYS = frozenset({"owner_id", "customer_id", "user_id"})
OWNER_ID_COL_LABELS = frozenset({"客户编号", "车主ID", "用车人ID"})

OWNER_NAME_COL_KEYS = frozenset({"owner_name", "customer_name"})
OWNER_NAME_COL_LABELS = frozenset({"车主姓名", "车主名称", "客户姓名", "车主"})

USER_NAME_COL_KEYS = frozenset({"user_name"})
USER_NAME_COL_LABELS = frozenset({"用车人姓名", "用车人名称"})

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


def segments_public_base(host_header: str = "") -> str:
    sg = _sg_module()
    if sg is not None and hasattr(sg, "segments_public_base"):
        try:
            return str(sg.segments_public_base(host_header or "")).rstrip("/")
        except Exception:  # noqa: BLE001
            pass
    raw_host = str(host_header or "").split(",")[0].strip().lower()
    if raw_host.startswith("["):
        host_only = raw_host.split("]")[0].lstrip("[")
    else:
        host_only = raw_host.split(":")[0]
    grp = (os.getenv("MHERO_GROUPS_URL") or "").strip().rstrip("/")
    if host_only in _LOCAL_HOSTS and grp and grp.lower() not in _DISABLED_VALS:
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
) -> dict[str, Any]:
    host_header = host_header_from_request(request)
    if enabled:
        looked = lookup_vehicles_owners(vins=vins, owner_ids=owner_ids, host_header=host_header)
    else:
        looked = {"by_vin": {}, "by_owner": {}}
    by_vin: dict[str, dict[str, Any]] = looked["by_vin"]
    by_owner: dict[str, dict[str, Any]] = looked["by_owner"]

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

    return {
        "entity_by_vin": by_vin,
        "entity_by_owner": by_owner,
        "vehicle_url": _vehicle_url,
        "owner_url": _owner_url,
        "entity_for_vin": _entity_for_vin,
        "owner_url_for_row": _owner_url_for_row,
        "is_vin_col": is_vin_col,
        "is_owner_id_col": is_owner_id_col,
        "is_owner_name_col": is_owner_name_col,
        "is_user_name_col": is_user_name_col,
    }
