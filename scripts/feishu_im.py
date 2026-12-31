"""HeroClaw 私聊：解析手机号、发卡片、发 Excel。"""

from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

try:
    from mhero_auth.heroclaw import (
        HeroClawClient,
        ensure_card_action_button,
        ensure_text_action_link,
        is_heroclaw_enabled,
    )
except ImportError:  # pragma: no cover
    HeroClawClient = None  # type: ignore[assignment]
    ensure_card_action_button = None  # type: ignore[assignment]
    ensure_text_action_link = None  # type: ignore[assignment]
    is_heroclaw_enabled = lambda: False  # type: ignore[assignment]

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
load_dotenv(PLUGIN_ROOT / ".env")

BASE_URL = "https://open.feishu.cn/open-apis"
_token_cache: dict[str, Any] = {"token": "", "expires_at": 0.0}
_phone_cache_path = PLUGIN_ROOT / "config" / "phone_open_ids.json"


def _json_request(method: str, url: str, *, headers: dict | None = None, payload: dict | None = None, timeout: float = 30) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req_headers = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    parsed = json.loads(body) if body else {}
    if int(parsed.get("code") or 0) != 0:
        raise RuntimeError(parsed.get("msg") or str(parsed))
    return parsed


def get_tenant_token() -> str:
    if _token_cache["token"] and time.time() < float(_token_cache["expires_at"]):
        return str(_token_cache["token"])
    app_id = os.getenv("APP_ID", "").strip()
    app_secret = os.getenv("APP_SECRET", "").strip()
    if not app_id or not app_secret:
        raise RuntimeError("缺少 APP_ID 或 APP_SECRET")
    data = _json_request(
        "POST",
        f"{BASE_URL}/auth/v3/tenant_access_token/internal",
        payload={"app_id": app_id, "app_secret": app_secret},
        timeout=15,
    )
    _token_cache["token"] = data["tenant_access_token"]
    _token_cache["expires_at"] = time.time() + int(data.get("expire") or 7200) - 300
    return str(_token_cache["token"])


def _auth_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {get_tenant_token()}"}


def _load_phone_cache() -> dict[str, str]:
    if not _phone_cache_path.exists():
        return {}
    try:
        data = json.loads(_phone_cache_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    raw = data.get("by_phone") if isinstance(data, dict) else {}
    return raw if isinstance(raw, dict) else {}


def _save_phone_cache(cache: dict[str, str]) -> None:
    _phone_cache_path.parent.mkdir(parents=True, exist_ok=True)
    _phone_cache_path.write_text(
        json.dumps({"by_phone": cache}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if digits.startswith("86") and len(digits) == 13:
        digits = digits[2:]
    return digits


def cached_open_id(phone: str) -> str:
    return str(_load_phone_cache().get(normalize_phone(phone)) or "")


def resolve_phone_to_open_id(phone: str) -> str:
    phone = normalize_phone(phone)
    if len(phone) != 11:
        return ""
    cache = _load_phone_cache()
    if cache.get(phone):
        return cache[phone]
    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            oid = HeroClawClient("district").resolve_phones([phone]).get(phone, "")
            if oid:
                cache[phone] = oid
                _save_phone_cache(cache)
                return oid
        except Exception:  # noqa: BLE001
            pass
    data = _json_request(
        "POST",
        f"{BASE_URL}/contact/v3/users/batch_get_id?user_id_type=open_id",
        headers=_auth_headers(),
        payload={"mobiles": [phone], "emails": [], "include_resigned": False},
        timeout=15,
    )
    user_list = (data.get("data") or {}).get("user_list") or []
    open_id = ""
    if user_list:
        open_id = str(user_list[0].get("user_id") or user_list[0].get("open_id") or "")
    if open_id:
        cache[phone] = open_id
        _save_phone_cache(cache)
    return open_id


def send_text_message(
    open_id: str = "",
    text: str = "",
    *,
    phone: str = "",
    recipient_name: str = "",
    recipient_role: str = "national",
    scene: str = "售后业务数据同步通知",
    rule_id: str = "",
    title: str = "",
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict[str, str]] | None = None,
    event_type: str = "",
) -> dict:
    final_text = text
    if action_url:
        if ensure_text_action_link is not None:
            final_text = ensure_text_action_link(text, action_url, action_label or "查看同步状态")
        elif action_url not in final_text:
            lbl = action_label or "查看同步状态"
            final_text = f"{final_text}\n{lbl}：{action_url}".strip()
    if HeroClawClient is not None and is_heroclaw_enabled():
        res = HeroClawClient("district").send_text(
            open_id,
            final_text,
            phone=phone,
            scene=scene,
            rule_id=rule_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            buttons=buttons,
            title=title,
            recipient_name=recipient_name,
            recipient_role=recipient_role,
        )
        if not res.get("notify_ok", res.get("ok")):
            raise RuntimeError(res.get("error") or "HeroClaw 发送文本失败")
        return res.get("notify_result") or {"message_id": res.get("message_id", "")}
    if not open_id:
        raise RuntimeError("缺少接收人 open_id")
    data = _json_request(
        "POST",
        f"{BASE_URL}/im/v1/messages?receive_id_type=open_id",
        headers=_auth_headers(),
        payload={
            "receive_id": open_id,
            "msg_type": "text",
            "content": json.dumps({"text": final_text}, ensure_ascii=False),
        },
    )
    return data.get("data") or {}


def send_card_message(
    open_id: str,
    card: dict,
    *,
    phone: str = "",
    recipient_name: str = "",
    recipient_role: str = "national",
    scene: str = "售后业务数据同步通知",
    rule_id: str = "",
    title: str = "",
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict[str, str]] | None = None,
    event_type: str = "",
) -> dict:
    final_card = card
    if (action_url or buttons) and isinstance(card, dict):
        lbl = action_label or "查看同步状态"
        if ensure_card_action_button is not None:
            final_card = ensure_card_action_button(card, action_url, lbl, buttons=buttons)
        else:
            final_card = json.loads(json.dumps(card, ensure_ascii=False))
            elements = list(final_card.get("elements") or [])
            if not any(isinstance(el, dict) and el.get("tag") == "action" and el.get("actions") for el in elements):
                btn_items = buttons or [{"label": lbl, "url": action_url, "type": "primary"}]
                elements.append(
                    {
                        "tag": "action",
                        "actions": [
                            {
                                "tag": "button",
                                "text": {"tag": "plain_text", "content": b["label"]},
                                "type": b.get("type") or "primary",
                                "url": b["url"],
                                "multi_url": {"url": b["url"], "pc_url": b["url"], "android_url": b["url"], "ios_url": b["url"]},
                            }
                            for b in btn_items
                        ],
                    }
                )
                final_card["elements"] = elements
    if HeroClawClient is not None and is_heroclaw_enabled():
        res = HeroClawClient("district").send_card(
            open_id,
            final_card,
            phone=phone,
            scene=scene,
            rule_id=rule_id,
            event_type=event_type,
            action_url=action_url,
            action_label=action_label,
            buttons=buttons,
            title=title,
            recipient_name=recipient_name,
            recipient_role=recipient_role,
        )
        if not res.get("notify_ok", res.get("ok")):
            raise RuntimeError(res.get("error") or "HeroClaw 发送卡片失败")
        return res.get("notify_result") or {"message_id": res.get("message_id", "")}
    data = _json_request(
        "POST",
        f"{BASE_URL}/im/v1/messages?receive_id_type=open_id",
        headers=_auth_headers(),
        payload={
            "receive_id": open_id,
            "msg_type": "interactive",
            "content": json.dumps(final_card, ensure_ascii=False),
        },
    )
    return data.get("data") or {}


def send_file_message(
    open_id: str,
    file_path: str,
    *,
    recipient_name: str = "",
    recipient_role: str = "national",
    scene: str = "区域指标日报附件",
    rule_id: str = "",
) -> dict:
    if HeroClawClient is not None and is_heroclaw_enabled():
        res = HeroClawClient("district").send_file(
            open_id,
            file_path,
            scene=scene,
            rule_id=rule_id,
            recipient_name=recipient_name,
            recipient_role=recipient_role,
        )
        if not res.get("notify_ok"):
            raise RuntimeError(res.get("error") or "HeroClaw 发送附件失败")
        return res.get("notify_result") or {"message_id": res.get("message_id", "")}
    path = Path(file_path)
    boundary = f"----mhero{uuid.uuid4().hex}"
    file_bytes = path.read_bytes()
    chunks = [
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file_type\"\r\n\r\nxlsx\r\n".encode(),
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file_name\"\r\n\r\n{path.name}\r\n".encode(),
        (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"{path.name}\"\r\n"
            "Content-Type: application/vnd.openxmlformats-officedocument.spreadsheetml.sheet\r\n\r\n"
        ).encode()
        + file_bytes
        + b"\r\n",
        f"--{boundary}--\r\n".encode(),
    ]
    body = b"".join(chunks)
    req = urllib.request.Request(
        f"{BASE_URL}/im/v1/files",
        data=body,
        headers={
            **_auth_headers(),
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        uploaded = json.loads(resp.read().decode("utf-8", errors="replace"))
    if int(uploaded.get("code") or 0) != 0:
        raise RuntimeError(uploaded.get("msg") or "上传 Excel 失败")
    file_key = (uploaded.get("data") or {}).get("file_key") or ""
    if not file_key:
        raise RuntimeError("上传 Excel 未返回 file_key")
    data = _json_request(
        "POST",
        f"{BASE_URL}/im/v1/messages?receive_id_type=open_id",
        headers=_auth_headers(),
        payload={
            "receive_id": open_id,
            "msg_type": "file",
            "content": json.dumps({"file_key": file_key}),
        },
    )
    return data.get("data") or {}
