#!/usr/bin/env python3
"""Send Feishu custom-bot webhook notifications for district-form pipeline."""

from __future__ import annotations

import inspect
import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

from time_utils import beijing_strftime

try:
    from mhero_auth.feishu_todo import from_env as _todo_from_env
    from mhero_auth.heroclaw import (
        DELIVERY_MODE_LABELS as _HC_MODE_LABELS,
        HeroClawClient,
        NotifyConfigStore,
        build_card_action_blocks,
        build_simple_feishu_card,
        ensure_card_action_button,
        ensure_text_action_link,
        is_heroclaw_enabled,
        normalize_mobile,
        render_template_text,
        resolve_action_link,
    )
except ImportError:  # pragma: no cover
    _todo_from_env = None  # type: ignore[assignment]
    _HC_MODE_LABELS = {
        "notify": "仅发飞书通知",
        "todo": "仅发飞书待办",
        "both": "飞书通知 + 待办",
    }
    HeroClawClient = None  # type: ignore[assignment]
    NotifyConfigStore = None  # type: ignore[assignment]
    build_card_action_blocks = None  # type: ignore[assignment]
    build_simple_feishu_card = None  # type: ignore[assignment]
    ensure_card_action_button = None  # type: ignore[assignment]
    ensure_text_action_link = None  # type: ignore[assignment]
    is_heroclaw_enabled = lambda: False  # type: ignore[assignment]
    normalize_mobile = lambda p: "".join(ch for ch in str(p or "") if ch.isdigit())  # type: ignore[assignment]
    render_template_text = None  # type: ignore[assignment]
    resolve_action_link = None  # type: ignore[assignment]

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
load_dotenv(PLUGIN_ROOT / ".env")
DISTRICT_RULES_PATH = PLUGIN_ROOT / ".runtime" / "heroclaw_district_rules.json"


def get_district_notify_store(path: Path | None = None):
    if NotifyConfigStore is None:
        return None
    return NotifyConfigStore("district", path or DISTRICT_RULES_PATH)


def is_district_trigger_enabled(trigger_type: str = "sync_completed", *, store=None) -> bool:
    n_store = store or get_district_notify_store()
    if n_store is None:
        return True
    return bool(n_store.active_rules_for_trigger(trigger_type))


def set_district_sync_completed_enabled(enabled: bool, *, actor: str = "管理员", store=None) -> bool:
    n_store = store or get_district_notify_store()
    if n_store is None:
        return bool(enabled)
    rules = [r for r in n_store.list_rules() if r.get("trigger_type") == "sync_completed"]
    for rule in rules:
        n_store.set_enabled(str(rule["id"]), bool(enabled), actor=actor or "管理员")
    return bool(enabled)


def get_district_notify_summary(*, store=None) -> dict[str, Any]:
    n_store = store or get_district_notify_store()
    nat_count = 0
    try:
        from directory_sync import load_national_recipients

        nat_count = len(load_national_recipients())
    except Exception:  # noqa: BLE001
        nat_count = 0

    if n_store is None:
        return {
            "sync_completed_enabled": True,
            "sync_completed_mode": "notify",
            "sync_completed_mode_label": _HC_MODE_LABELS["notify"],
            "sync_completed_roles": ["group", "national"],
            "sync_failed_enabled": True,
            "sync_failed_mode": "both",
            "sync_failed_mode_label": _HC_MODE_LABELS["both"],
            "national_count": nat_count,
        }

    comp_rules = n_store.active_rules_for_trigger("sync_completed")
    fail_rules = n_store.active_rules_for_trigger("sync_failed")
    comp_primary = comp_rules[0] if comp_rules else None
    fail_primary = fail_rules[0] if fail_rules else None
    comp_mode = str(comp_primary.get("delivery_mode") or "notify") if comp_primary else "notify"
    fail_mode = str(fail_primary.get("delivery_mode") or "both") if fail_primary else "both"
    return {
        "sync_completed_enabled": bool(comp_rules),
        "sync_completed_mode": comp_mode,
        "sync_completed_mode_label": _HC_MODE_LABELS.get(comp_mode, "仅发飞书通知"),
        "sync_completed_roles": list(comp_primary.get("recipient_roles") or []) if comp_primary else [],
        "sync_failed_enabled": bool(fail_rules),
        "sync_failed_mode": fail_mode,
        "sync_failed_mode_label": _HC_MODE_LABELS.get(fail_mode, "飞书通知 + 待办"),
        "national_count": nat_count,
    }


DEFAULT_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "00329119-6957-4300-b9e8-81a260512bc1"
)
PUBLIC_BASE = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/") or (
    (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/") + "/dms"
)


def _dms_action_link(event_type: str = "", *, action_url: str = "", action_label: str = "") -> tuple[str, str]:
    base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
    default_url = f"{base}/dms/"
    default_label = "查看同步状态"
    if action_url and action_label:
        return action_url, action_label
    if resolve_action_link is not None:
        try:
            return resolve_action_link(
                "dms",
                event_type,
                action_url=action_url or default_url,
                action_label=action_label or default_label,
                base_url=base,
            )
        except Exception:  # noqa: BLE001
            pass
    return action_url or default_url, action_label or default_label


def _build_dms_buttons(
    result: dict[str, Any] | None = None,
    *,
    dms_url: str = "",
    dms_label: str = "查看同步状态",
) -> list[dict[str, str]]:
    base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
    eff_dms_url = dms_url or f"{base}/dms/"
    eff_dms_label = dms_label or "查看同步状态"
    btns: list[dict[str, str]] = [
        {"label": eff_dms_label, "url": eff_dms_url, "type": "primary"},
    ]
    if isinstance(result, dict) and str(result.get("status") or "") == "ok":
        env_pub = (os.getenv("PUBLIC_BASE_URL") or "").strip().rstrip("/")
        dl_base = env_pub if (env_pub and "127.0.0.1" not in env_pub and "localhost" not in env_pub) else eff_dms_url.rstrip("/")
        btns.append({"label": "查看区域报表", "url": f"{base}/report/", "type": "default"})
        btns.append({"label": "下载报表", "url": f"{dl_base}/api/report/latest", "type": "default"})
    return btns


def _ensure_card_has_button(
    card: dict[str, Any],
    action_url: str,
    action_label: str,
    *,
    buttons: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    if not isinstance(card, dict) or (not action_url and not buttons):
        return card
    if ensure_card_action_button is not None:
        return ensure_card_action_button(card, action_url, action_label, buttons=buttons)
    out = json.loads(json.dumps(card, ensure_ascii=False))
    elements = list(out.get("elements") or [])
    has_action = any(isinstance(el, dict) and el.get("tag") == "action" and el.get("actions") for el in elements)
    if not has_action:
        btn_items = buttons or [{"label": action_label, "url": action_url, "type": "primary"}]
        actions = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": b["label"]},
                "type": b.get("type") or "primary",
                "url": b["url"],
                "multi_url": {"url": b["url"], "pc_url": b["url"], "android_url": b["url"], "ios_url": b["url"]},
            }
            for b in btn_items
        ]
        elements.append({"tag": "action", "actions": actions})
        out["elements"] = elements
    return out


def _append_link_to_text(text: str, action_url: str, action_label: str) -> str:
    if not action_url:
        return text
    if ensure_text_action_link is not None:
        return ensure_text_action_link(text, action_url, action_label)
    if action_url in (text or ""):
        return text
    return f"{(text or '').rstrip()}\n{action_label}：{action_url}".strip()


def webhook_url() -> str:
    return (os.getenv("FEISHU_WEBHOOK_URL") or DEFAULT_WEBHOOK).strip()


def post_webhook(
    payload: dict[str, Any],
    *,
    timeout: float = 20,
    override_url: str = "",
    scene: str = "售后业务数据同步群通知",
    rule_id: str = "",
    title: str = "",
    biz_key: str = "",
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict[str, str]] | None = None,
    event_type: str = "",
) -> dict[str, Any]:
    url = (override_url or webhook_url()).strip()
    if not url:
        return {"ok": False, "error": "FEISHU_WEBHOOK_URL empty"}
    eff_url, eff_label = _dms_action_link(event_type, action_url=action_url, action_label=action_label)
    eff_buttons = list(buttons) if buttons else [{"label": eff_label, "url": eff_url, "type": "primary"}]
    send_payload = json.loads(json.dumps(payload, ensure_ascii=False))
    if isinstance(send_payload, dict):
        if send_payload.get("msg_type") == "interactive" and isinstance(send_payload.get("card"), dict):
            send_payload["card"] = _ensure_card_has_button(send_payload["card"], eff_url, eff_label, buttons=eff_buttons)
        elif send_payload.get("msg_type") == "text" and isinstance(send_payload.get("content"), dict):
            send_payload["content"]["text"] = _append_link_to_text(
                str(send_payload["content"].get("text") or ""), eff_url, eff_label
            )
    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            res = HeroClawClient("district").send_webhook(
                url,
                send_payload,
                scene=scene,
                rule_id=rule_id,
                event_type=event_type,
                action_url=eff_url,
                action_label=eff_label,
                buttons=eff_buttons,
                title=title,
                biz_key=biz_key,
            )
            return {"ok": bool(res.get("notify_ok", res.get("ok"))), "response": res}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
    data = json.dumps(send_payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json; charset=utf-8"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body) if body else {}
            except json.JSONDecodeError:
                parsed = {"raw": body}
            ok = int(parsed.get("code", 0) or 0) == 0 or parsed.get("StatusCode") == 0
            return {"ok": ok, "status": resp.status, "response": parsed}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "error": f"HTTP {exc.code}: {detail}"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def build_pipeline_card(result: dict[str, Any]) -> dict[str, Any]:
    status = str(result.get("status") or "unknown")
    year = result.get("year")
    quarter = result.get("quarter")
    report = str(result.get("report") or "")
    report_name = Path(report).name if report else ""
    started = result.get("startedAt") or ""
    finished = result.get("finishedAt") or ""
    error = str(result.get("error") or "")
    crawl = result.get("crawl") or {}
    file_count = crawl.get("fileCount")
    crawl_status = crawl.get("status") or "-"

    ok = status == "ok"
    status_cn = "已完成" if ok else ("同步异常" if status else "未知")
    title = "区域报表已生成" if ok else "区域报表同步异常"
    template = "green" if ok else "red"
    dms_url, dms_label = _dms_action_link("sync_completed" if ok else "sync_failed")
    btn_specs = _build_dms_buttons(result, dms_url=dms_url, dms_label=dms_label)

    lines = [
        f"**周期**：{year} Q{quarter}",
        f"**状态**：{status_cn}",
        f"**同步**：{'正常' if crawl_status == 'ok' else crawl_status}" + (f"（共 {file_count} 份业务表）" if file_count is not None else ""),
        f"**开始**：{started}",
        f"**结束**：{finished}",
    ]
    if report_name:
        lines.append(f"**文件**：{report_name}")
    if error:
        lines.append(f"**原因**：{error[:400]}")
    if build_card_action_blocks is not None:
        action_blocks = build_card_action_blocks(btn_specs, max_per_row=3)
    else:
        action_blocks = [
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": b["label"]},
                        "type": b["type"],
                        "url": b["url"],
                        "multi_url": {"url": b["url"], "pc_url": b["url"], "android_url": b["url"], "ios_url": b["url"]},
                    }
                    for b in btn_specs
                ],
            }
        ]
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": "\n".join(lines),
            },
        },
        *action_blocks,
        {
            "tag": "note",
            "elements": [{"tag": "plain_text", "content": "猛士售后智能管理 · DMS 数据同步控制台"}],
        },
    ]

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": elements,
        },
    }


def _collect_im_people(
    *,
    include_national: bool = True,
    extra_recipients: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    from reportdb.recipients import build_name_lookup, resolve_person_name

    people: list[dict[str, str]] = []
    seen: set[str] = set()
    raw_items: list[dict[str, Any]] = []
    if include_national:
        from directory_sync import load_national_recipients

        raw_items.extend(load_national_recipients())
    if extra_recipients:
        raw_items.extend(extra_recipients)
    name_map = build_name_lookup()
    for item in raw_items:
        if not isinstance(item, dict):
            continue
        if item.get("enabled") is False:
            continue
        oid = str(item.get("open_id") or "").strip()
        ph = normalize_mobile(item.get("phone") or "")
        key = oid or ph
        if not key or key in seen:
            continue
        seen.add(key)
        real_name = resolve_person_name(
            item.get("name") or "",
            open_id=oid,
            phone=ph,
            fallback="外部联系人",
            name_map=name_map,
        )
        people.append({
            "name": real_name,
            "phone": ph,
            "open_id": oid,
            "role": str(item.get("role") or "national"),
        })
    return people


def notify_national_im(
    result: dict[str, Any],
    *,
    card: dict[str, Any] | None = None,
    text: str = "",
    title: str = "",
    msg_format: str = "card",
    extra_recipients: list[dict[str, Any]] | None = None,
    include_national: bool = True,
    scene: str = "售后业务数据同步通知",
    rule_id: str = "",
    attach_report: bool = True,
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict[str, str]] | None = None,
    event_type: str = "",
) -> dict[str, Any]:
    """向全国收件人及规则额外指定接收人私聊发送通知，成功时附带日报 Excel。"""
    from feishu_im import resolve_phone_to_open_id, send_card_message, send_file_message, send_text_message

    people = _collect_im_people(include_national=include_national, extra_recipients=extra_recipients)
    if not people:
        return {"ok": True, "skipped": "no_recipients"}
    eff_url, eff_label = _dms_action_link(event_type, action_url=action_url, action_label=action_label)
    eff_buttons = list(buttons) if buttons else _build_dms_buttons(result, dms_url=eff_url, dms_label=eff_label)
    use_card = _ensure_card_has_button(
        card if card is not None else build_pipeline_card(result)["card"],
        eff_url,
        eff_label,
        buttons=eff_buttons,
    )
    use_text = _append_link_to_text(text or (f"{title}\n" if title else ""), eff_url, eff_label)
    report = str(result.get("report") or "")
    report_path = Path(report) if (attach_report and report) else None
    hc_on = bool(HeroClawClient is not None and is_heroclaw_enabled())
    sent: list[str] = []
    failed: list[dict[str, str]] = []
    for person in people:
        name = person["name"]
        open_id = person["open_id"]
        phone = person["phone"]
        role = person["role"]
        try:
            if not open_id and phone:
                try:
                    open_id = resolve_phone_to_open_id(phone)
                except Exception:  # noqa: BLE001
                    open_id = ""
            if not open_id and not (hc_on and phone):
                failed.append({"name": name, "error": "未解析"})
                continue
            if msg_format == "text":
                send_text_message(
                    open_id,
                    use_text,
                    phone=phone,
                    recipient_name=name,
                    recipient_role=role,
                    scene=scene,
                    rule_id=rule_id,
                    title=title,
                    action_url=eff_url,
                    action_label=eff_label,
                    buttons=eff_buttons,
                    event_type=event_type,
                )
            else:
                send_card_message(
                    open_id,
                    use_card,
                    phone=phone,
                    recipient_name=name,
                    recipient_role=role,
                    scene=scene,
                    rule_id=rule_id,
                    title=title,
                    action_url=eff_url,
                    action_label=eff_label,
                    buttons=eff_buttons,
                    event_type=event_type,
                )
            if open_id and report_path and report_path.is_file():
                send_file_message(
                    open_id,
                    str(report_path),
                    recipient_name=name,
                    recipient_role=role,
                    scene=scene,
                    rule_id=rule_id,
                )
            sent.append(name or open_id)
            print(f"[feishu] 私聊已发送: {name or open_id}")
        except Exception as exc:
            failed.append({"name": name, "error": str(exc)})
            print(f"[feishu] 私聊失败 {name}: {exc}")
    return {"ok": bool(sent) and not failed, "sent": sent, "failed": failed}


def _call_notify_national_im(result: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    """调用 notify_national_im；兼容单测中单参 lambda 桩函数。"""
    try:
        sig = inspect.signature(notify_national_im)
        accepts_kw = "card" in sig.parameters or any(
            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
    except (TypeError, ValueError):
        accepts_kw = False
    if accepts_kw:
        return notify_national_im(result, **kwargs)
    return notify_national_im(result)


def _dispatch_district_todos(
    people: list[dict[str, str]],
    *,
    todo_summary: str,
    description: str,
    due_time: str = "18:00",
    scene: str = "售后业务数据同步待办",
    rule_id: str = "",
    biz_key: str = "",
    action_url: str = "",
    action_label: str = "",
    event_type: str = "",
) -> dict[str, Any]:
    todo_info: dict[str, Any] = {"created": 0}
    if not people:
        return todo_info
    today_str = beijing_strftime("%Y-%m-%d")
    due_at = f"{today_str} {(due_time or '18:00').strip()}:00"
    eff_url, eff_label = _dms_action_link(event_type, action_url=action_url, action_label=action_label)
    desc_with_link = _append_link_to_text(description, eff_url, eff_label)

    if HeroClawClient is not None and is_heroclaw_enabled():
        hc = HeroClawClient("district")
        for person in people:
            oid = person["open_id"]
            ph = person["phone"]
            name = person["name"]
            role = person["role"]
            dedup = f"{rule_id or 'district'}:{biz_key or today_str}:{oid or ph}"
            try:
                if oid:
                    res = hc.dispatch_todo(
                        action="upsert",
                        summary=todo_summary,
                        description=desc_with_link,
                        assignee_open_ids=[oid],
                        due_at=due_at,
                        origin_name="DMS 数据同步控制台",
                        origin_url=eff_url,
                        origin_title=eff_label,
                        action_url=eff_url,
                        action_label=eff_label,
                        event_type=event_type,
                        dedup_key=dedup,
                        scene=scene,
                        rule_id=rule_id,
                        recipient_name=name,
                        recipient_role=role,
                        biz_key=biz_key,
                    )
                elif ph:
                    res = hc.send(
                        channel="todo",
                        sub_type="todo_upsert",
                        scene=scene,
                        rule_id=rule_id,
                        event_type=event_type,
                        action_url=eff_url,
                        action_label=eff_label,
                        phone=ph,
                        recipient_name=name,
                        recipient_role=role,
                        biz_key=biz_key,
                        title=todo_summary,
                        text=desc_with_link,
                        todo={
                            "action": "upsert",
                            "summary": todo_summary,
                            "description": desc_with_link,
                            "due_at": due_at,
                            "origin_name": "DMS 数据同步控制台",
                            "origin_url": eff_url,
                            "origin_title": eff_label,
                            "action_url": eff_url,
                            "action_label": eff_label,
                            "system": "district",
                            "dedup_key": dedup,
                        },
                    )
                else:
                    continue
                if res.get("todo_ok", res.get("ok")):
                    todo_info["created"] += 1
            except Exception:  # noqa: BLE001
                continue
        return todo_info

    if _todo_from_env is None:
        return todo_info
    tc = _todo_from_env(dry_run=False)
    if tc is None:
        return todo_info
    from feishu_im import resolve_phone_to_open_id

    for person in people:
        oid = person["open_id"]
        ph = person["phone"]
        if not oid and ph:
            try:
                oid = resolve_phone_to_open_id(ph)
            except Exception:  # noqa: BLE001
                oid = ""
        if oid:
            tr = tc.create_todo(
                summary=todo_summary,
                assignee_open_ids=[oid],
                description=desc_with_link,
                due_at=due_at,
                origin_name="DMS 数据同步控制台",
                origin_url=eff_url,
                origin_title=eff_label,
                action_url=eff_url,
                action_label=eff_label,
                event_type=event_type,
                system="district",
            )
            if getattr(tr, "ok", False):
                todo_info["created"] += 1
    return todo_info


def _dispatch_district_rule(
    rule: dict[str, Any] | None,
    *,
    result: dict[str, Any],
    ctx: dict[str, Any],
    default_payload: dict[str, Any],
    default_todo_summary: str,
    biz_key: str = "",
    attach_report: bool = True,
    event_type: str = "",
    action_url: str = "",
    action_label: str = "",
    buttons: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    eff_url, eff_label = _dms_action_link(event_type, action_url=action_url, action_label=action_label)
    eff_buttons = list(buttons) if buttons else _build_dms_buttons(result, dms_url=eff_url, dms_label=eff_label)
    payload = json.loads(json.dumps(default_payload, ensure_ascii=False))
    do_notify = True
    do_todo = False
    msg_format = "card"
    roles_set = {"group", "national"}
    override_hook = ""
    custom_recips: list[dict[str, Any]] = []
    scene = "售后业务数据同步通知"
    rule_id = ""
    r_title = str((payload.get("card") or {}).get("header", {}).get("title", {}).get("content") or "")
    r_body = ""
    todo_summary = default_todo_summary
    todo_due_time = "18:00"

    if rule is not None:
        d_mode = str(rule.get("delivery_mode") or "notify")
        do_notify = d_mode in ("notify", "both")
        do_todo = d_mode in ("todo", "both")
        msg_format = str(rule.get("msg_format") or "card")
        roles_set = set(rule.get("recipient_roles") or [])
        override_hook = str(rule.get("group_target") or "").strip()
        custom_recips = list(rule.get("custom_recipients") or [])
        scene = str(rule.get("name") or scene)
        rule_id = str(rule.get("id") or "")
        todo_due_time = str(rule.get("todo_due_time") or "18:00")
        if render_template_text is not None:
            t_rendered = render_template_text(rule.get("title_template", ""), ctx, system_id="district")
            b_rendered = render_template_text(rule.get("body_template", ""), ctx, system_id="district")
            td_rendered = render_template_text(rule.get("todo_summary_template", ""), ctx, system_id="district")
            if t_rendered:
                r_title = t_rendered
            if b_rendered:
                r_body = b_rendered
            if td_rendered:
                todo_summary = td_rendered
            if r_title and isinstance(payload.get("card"), dict):
                payload["card"]["header"]["title"]["content"] = r_title
            if r_body and isinstance(payload.get("card"), dict) and payload["card"].get("elements"):
                payload["card"]["elements"][0]["text"]["content"] = r_body

    if isinstance(payload.get("card"), dict):
        payload["card"] = _ensure_card_has_button(payload["card"], eff_url, eff_label, buttons=eff_buttons)

    plain_text = _append_link_to_text(f"{r_title}\n{r_body}".strip(), eff_url, eff_label)
    webhook_payload = (
        {"msg_type": "text", "content": {"text": plain_text}}
        if msg_format == "text"
        else payload
    )

    resp: dict[str, Any] = {"ok": True, "skipped": "group_disabled"}
    if do_notify and "group" in roles_set:
        resp = post_webhook(
            webhook_payload,
            override_url=override_hook,
            scene=scene,
            rule_id=rule_id,
            title=r_title,
            biz_key=biz_key,
            action_url=eff_url,
            action_label=eff_label,
            buttons=eff_buttons,
            event_type=event_type,
        )
        if resp.get("ok"):
            print(f"[feishu] webhook ok: {resp.get('response')}")
        else:
            print(f"[feishu] webhook failed: {resp}")

    include_national = bool(roles_set & {"national", "admin", "supervisor"})
    im: dict[str, Any] = {"ok": True, "skipped": "im_disabled"}
    if do_notify and (include_national or custom_recips):
        try:
            im = _call_notify_national_im(
                result,
                card=payload.get("card"),
                text=plain_text,
                title=r_title,
                msg_format=msg_format,
                extra_recipients=custom_recips,
                include_national=include_national,
                scene=scene,
                rule_id=rule_id,
                attach_report=attach_report,
                action_url=eff_url,
                action_label=eff_label,
                buttons=eff_buttons,
                event_type=event_type,
            )
        except Exception as exc:
            im = {"ok": False, "error": str(exc)}
            print(f"[feishu] 私聊推送失败: {exc}")

    todo_info: dict[str, Any] = {"created": 0}
    if do_todo:
        people = _collect_im_people(include_national=include_national, extra_recipients=custom_recips)
        todo_info = _dispatch_district_todos(
            people,
            todo_summary=todo_summary,
            description=r_body or ctx.get("异常原因") or ctx.get("报表文件名") or "",
            due_time=todo_due_time,
            scene=scene,
            rule_id=rule_id,
            biz_key=biz_key,
            action_url=eff_url,
            action_label=eff_label,
            event_type=event_type,
        )

    ok_overall = bool(resp.get("ok", True)) and bool(im.get("ok", True))
    return {"ok": ok_overall, "rule_id": rule_id, "webhook": resp, "im": im, "todo": todo_info}


def notify_pipeline_result(result: dict[str, Any], *, store=None) -> dict[str, Any]:
    """Notify Feishu group & recipients after pipeline finishes (strictly governed by HeroClaw rules)."""
    if result.get("status") == "dry_run":
        return {"ok": True, "skipped": "dry_run"}

    ok_status = str(result.get("status") or "") == "ok"
    trig = "sync_completed" if ok_status else "sync_failed"
    n_store = store or get_district_notify_store()
    active_rules: list[dict[str, Any] | None] = [None]
    if n_store is not None:
        found = n_store.active_rules_for_trigger(trig)
        if not found:
            return {"ok": True, "skipped": "disabled_by_notify_rule"}
        active_rules = list(found)

    default_payload = build_pipeline_card(result)
    dms_url, dms_label = _dms_action_link(trig)
    dms_buttons = _build_dms_buttons(result, dms_url=dms_url, dms_label=dms_label)
    ctx = {
        "周期": f"{result.get('year', '')} Q{result.get('quarter', '')}".strip(),
        "同步状态": "已完成" if ok_status else str(result.get("status") or "异常"),
        "文件份数": (result.get("crawl") or {}).get("fileCount") or 0,
        "开始时间": result.get("startedAt") or "",
        "完成时间": result.get("finishedAt") or "",
        "报表文件名": Path(str(result.get("report") or "")).name if result.get("report") else "",
        "异常原因": str(result.get("error") or ""),
    }
    biz_key = f"pipe-{beijing_strftime('%Y%m%d')}-{trig}"
    outcomes = [
        _dispatch_district_rule(
            rule,
            result=result,
            ctx=ctx,
            default_payload=default_payload,
            default_todo_summary=f"处理售后业务数据同步异常（{ctx['周期']}）",
            biz_key=biz_key,
            attach_report=ok_status,
            event_type=trig,
            action_url=dms_url,
            action_label=dms_label,
            buttons=dms_buttons,
        )
        for rule in active_rules
    ]
    first = outcomes[0]
    if len(outcomes) == 1:
        return first
    return {
        "ok": all(o.get("ok") for o in outcomes),
        "webhook": first["webhook"],
        "im": first["im"],
        "todo": {"created": sum(int((o.get("todo") or {}).get("created") or 0) for o in outcomes)},
        "rules": outcomes,
    }


def notify_dms_session_alert(
    reason_text: str,
    *,
    stage: str = "",
    attempts: int = 0,
    store=None,
) -> dict[str, Any]:
    """DMS 登录掉线 / 自动续期失败告警：统一受「通知管理」sync_failed 规则与 HeroClaw 接口管控。"""
    n_store = store or get_district_notify_store()
    active_rules: list[dict[str, Any] | None] = [None]
    if n_store is not None:
        found = n_store.active_rules_for_trigger("sync_failed")
        if not found:
            return {"ok": True, "skipped": "disabled_by_notify_rule"}
        active_rules = list(found)

    now_str = beijing_strftime("%Y-%m-%d %H:%M:%S")
    period = ""
    try:
        from crawl_district_reports import load_settings

        st = load_settings()
        period = f"{st.get('year', '')} Q{st.get('quarter', '')}".strip()
    except Exception:  # noqa: BLE001
        period = ""

    status_label = f"登录会话异常（{stage}）" if stage else "登录会话异常"
    dms_url, dms_label = _dms_action_link("sync_failed")
    dms_buttons = [{"label": dms_label, "url": dms_url, "type": "primary"}]
    ctx = {
        "周期": period or beijing_strftime("%Y-%m-%d"),
        "同步状态": status_label,
        "文件份数": 0,
        "开始时间": now_str,
        "完成时间": now_str,
        "报表文件名": "",
        "异常原因": str(reason_text or "DMS 登录会话已失效，请重新完成登录"),
    }
    default_payload = {
        "msg_type": "interactive",
        "card": _ensure_card_has_button(
            {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": "red",
                    "title": {"tag": "plain_text", "content": "DMS 登录会话异常告警"},
                },
                "elements": [
                    {"tag": "div", "text": {"tag": "lark_md", "content": ctx["异常原因"]}},
                    {
                        "tag": "note",
                        "elements": [{"tag": "plain_text", "content": "猛士售后智能管理 · DMS 数据同步控制台"}],
                    },
                ],
            },
            dms_url,
            dms_label,
            buttons=dms_buttons,
        ),
    }
    synthetic_result = {
        "status": "session_expired",
        "startedAt": now_str,
        "finishedAt": now_str,
        "report": "",
        "error": ctx["异常原因"],
        "attempts": attempts,
    }
    biz_key = f"dms-session-{beijing_strftime('%Y%m%d%H')}"
    outcomes = [
        _dispatch_district_rule(
            rule,
            result=synthetic_result,
            ctx=ctx,
            default_payload=default_payload,
            default_todo_summary=f"处理 DMS 登录会话掉线告警（{ctx['周期']}）",
            biz_key=biz_key,
            attach_report=False,
            event_type="sync_failed",
            action_url=dms_url,
            action_label=dms_label,
            buttons=dms_buttons,
        )
        for rule in active_rules
    ]
    first = outcomes[0]
    if len(outcomes) == 1:
        return first
    return {
        "ok": all(o.get("ok") for o in outcomes),
        "webhook": first["webhook"],
        "im": first["im"],
        "todo": {"created": sum(int((o.get("todo") or {}).get("created") or 0) for o in outcomes)},
        "rules": outcomes,
    }


if __name__ == "__main__":
    demo = {
        "status": "ok",
        "year": 2026,
        "quarter": 3,
        "startedAt": "demo",
        "finishedAt": "demo",
        "report": str(PLUGIN_ROOT / "output" / "区域各指标情况一览0812.xlsx"),
        "crawl": {"status": "ok", "fileCount": 7},
        "error": "",
    }
    print(json.dumps(notify_pipeline_result(demo), ensure_ascii=False, indent=2))
