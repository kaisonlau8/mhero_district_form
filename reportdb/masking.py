"""全平台统一脱敏适配层（区域报表）。

统一规范：
- 仅对「中国大陆 11 位手机号」与「18 位居民身份证号」执行脱敏：
  - 手机号：`138****5678`
  - 18 位身份证号：`420101********123X`
- 所有其他业务数据（VIN / 车架号、车主与用车人姓名、车牌号、客户地址、客户编号、门店名、日期等）
  一律不做脱敏，保持完整原值展示与导出。
"""
from __future__ import annotations

import re
from typing import Any

try:
    from mhero_auth.privacy import (
        mask_id_card as _auth_mask_id_card,
        mask_phone as _auth_mask_phone,
        mask_sensitive_obj as _auth_mask_sensitive_obj,
        mask_sensitive_text as _auth_mask_sensitive_text,
    )
except ImportError:  # pragma: no cover
    _FALLBACK_PHONE_RE = re.compile(
        r"(?<![0-9A-Za-z])(?:\(\+?86\)\s*|\+?86[\s-]?)?(1[3-9]\d)[\s-]?\d{4}[\s-]?(\d{4})(?![0-9A-Za-z])"
    )
    _FALLBACK_EXPLICIT_ID_RE = re.compile(r"^\d{17}[\dXx]$")
    _FALLBACK_MASKED_ID_RE = re.compile(r"^\d{6}\*{6,8}\d{3}[\dXx]$")
    _FALLBACK_ID_TEXT_RE = re.compile(
        r"(?<![0-9A-Za-z])([1-9]\d{5})((?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01]))(\d{3}[\dXx])(?![0-9A-Za-z])"
    )

    def _auth_mask_phone(value: Any) -> str:
        if value is None:
            return ""
        raw = str(value).strip()
        return _FALLBACK_PHONE_RE.sub(r"\1****\2", raw) if raw else ""

    def _auth_mask_sensitive_text(value: Any) -> str:
        if value is None:
            return ""
        text = str(value)
        if not text:
            return ""
        text = _FALLBACK_ID_TEXT_RE.sub(r"\1********\3", text)
        return _FALLBACK_PHONE_RE.sub(r"\1****\2", text)

    def _auth_mask_id_card(value: Any) -> str:
        if value is None:
            return ""
        raw = str(value).strip()
        if not raw:
            return ""
        if _FALLBACK_MASKED_ID_RE.fullmatch(raw):
            return raw
        if _FALLBACK_EXPLICIT_ID_RE.fullmatch(raw):
            return f"{raw[:6]}********{raw[-4:]}"
        compact = re.sub(r"[\s-]+", "", raw)
        if len(raw) <= 22 and _FALLBACK_EXPLICIT_ID_RE.fullmatch(compact):
            return f"{compact[:6]}********{compact[-4:]}"
        return _auth_mask_sensitive_text(raw)

    _auth_mask_sensitive_obj = None  # type: ignore[assignment]

_ID_CARD_KEY_TOKENS = (
    "id_card",
    "idcard",
    "id_no",
    "idno",
    "id_number",
    "cert_no",
    "cert_num",
    "identity_no",
    "identity_card",
    "身份证",
    "证件号",
    "证件号码",
)
_EXACT_TEL_KEYS = frozenset({"tel", "telephone", "tel_no", "tel_num"})


def _is_phone_key(key: str) -> bool:
    k = str(key or "").strip()
    if not k:
        return False
    kl = k.lower()
    if "hash" in kl:
        return False
    if "phone" in kl or "mobile" in kl or "手机" in k or "电话" in k:
        return True
    return kl in _EXACT_TEL_KEYS or kl.endswith(("_tel", "_telephone")) or kl.startswith(("tel_", "telephone_"))


def _is_id_card_key(key: str) -> bool:
    k = str(key or "").strip()
    if not k:
        return False
    kl = k.lower()
    return any(tok in kl or tok in k for tok in _ID_CARD_KEY_TOKENS)


def mask_vin(v: Any) -> Any:
    """保留兼容签名：全平台规范要求 VIN 不做脱敏，原样返回。"""
    return v


def mask_name(v: Any) -> Any:
    """保留兼容签名：全平台规范要求姓名不做脱敏，仅拦截意外夹带的手机号或 18 位身份证号。"""
    if v is None or v == "":
        return v
    return _auth_mask_sensitive_text(v)


def mask_phone(v: Any) -> Any:
    if v is None or v == "":
        return v
    return _auth_mask_phone(v)


def mask_id_card(v: Any) -> Any:
    if v is None or v == "":
        return v
    return _auth_mask_id_card(v)


def mask_sensitive_text(v: Any) -> Any:
    if v is None or v == "":
        return v
    return _auth_mask_sensitive_text(v)


def mask_sensitive_obj(obj: Any, *, skip_keys=()) -> Any:
    if _auth_mask_sensitive_obj is not None:
        return _auth_mask_sensitive_obj(obj, skip_keys=skip_keys)
    return obj


def mask_row(ds, row: dict, full_detail: bool = True) -> dict:
    """按全平台统一规范脱敏单行明细：仅脱敏手机号与 18 位身份证号，VIN/姓名等其他字段原样保留。"""
    del full_detail  # 保留历史参数签名兼容，全角色统一仅脱敏手机号与 18 位身份证号
    out = dict(row)
    phone_cols = set(getattr(ds, "mask_phone", ()) or ())
    for k, val in list(out.items()):
        if val is None or val == "":
            continue
        if k in phone_cols or _is_phone_key(k):
            out[k] = mask_phone(val)
        elif _is_id_card_key(k):
            out[k] = mask_id_card(val)
        elif isinstance(val, str):
            out[k] = mask_sensitive_text(val)
    return out


def mask_exemption_row(row: dict) -> dict:
    """脱敏豁免/剔除记录文本字段中可能夹带的手机号与 18 位身份证号（VIN 与姓名原样保留）。"""
    out = dict(row)
    for k in ("reason_category", "reason", "evidence", "review_comment"):
        if k in out and isinstance(out[k], str) and out[k]:
            out[k] = mask_sensitive_text(out[k])
    return out


def mask_exemption_log_row(row: dict) -> dict:
    """脱敏审批变更日志中可能夹带的手机号与 18 位身份证号。"""
    out = dict(row)
    if isinstance(out.get("comment"), str) and out["comment"]:
        out["comment"] = mask_sensitive_text(out["comment"])
    return out
