#!/usr/bin/env python3
"""Send Feishu custom-bot webhook notifications for district-form pipeline."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

try:
    from mhero_auth.feishu_todo import from_env as _todo_from_env
    from mhero_auth.heroclaw import (
        HeroClawClient,
        NotifyConfigStore,
        build_simple_feishu_card,
        is_heroclaw_enabled,
        render_template_text,
    )
except ImportError:  # pragma: no cover
    _todo_from_env = None  # type: ignore[assignment]
    HeroClawClient = None  # type: ignore[assignment]
    NotifyConfigStore = None  # type: ignore[assignment]
    build_simple_feishu_card = None  # type: ignore[assignment]
    is_heroclaw_enabled = lambda: False  # type: ignore[assignment]
    render_template_text = None  # type: ignore[assignment]

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
load_dotenv(PLUGIN_ROOT / ".env")
DISTRICT_RULES_PATH = PLUGIN_ROOT / ".runtime" / "heroclaw_district_rules.json"


def get_district_notify_store(path: Path | None = None):
    if NotifyConfigStore is None:
        return None
    return NotifyConfigStore("district", path or DISTRICT_RULES_PATH)

DEFAULT_WEBHOOK = (
    "https://open.feishu.cn/open-apis/bot/v2/hook/"
    "00329119-6957-4300-b9e8-81a260512bc1"
)
PUBLIC_BASE = os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:9003").rstrip("/")


def webhook_url() -> str:
    return (os.getenv("FEISHU_WEBHOOK_URL") or DEFAULT_WEBHOOK).strip()


def post_webhook(payload: dict[str, Any], *, timeout: float = 20, override_url: str = "", scene: str = "售后业务数据同步群通知") -> dict[str, Any]:
    url = (override_url or webhook_url()).strip()
    if not url:
        return {"ok": False, "error": "FEISHU_WEBHOOK_URL empty"}
    if HeroClawClient is not None and is_heroclaw_enabled():
        try:
            res = HeroClawClient("district").send_webhook(url, payload, scene=scene)
            return {"ok": bool(res.get("notify_ok", res.get("ok"))), "response": res}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
    title = "区域报表已生成" if ok else f"区域报表失败（{status}）"
    template = "green" if ok else "red"
    download_url = f"{PUBLIC_BASE}/api/report/latest"

    lines = [
        f"**周期**：{year} Q{quarter}",
        f"**状态**：{status}",
        f"**爬取**：{crawl_status}" + (f"（{file_count} 份）" if file_count is not None else ""),
        f"**开始**：{started}",
        f"**结束**：{finished}",
    ]
    if report_name:
        lines.append(f"**文件**：{report_name}")
    if error:
        lines.append(f"**错误**：{error[:400]}")
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": "\n".join(lines),
            },
        }
    ]
    if ok:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "下载报表"},
                        "type": "primary",
                        "url": download_url,
                    }
                ],
            }
        )

    return {
        "msg_type": "interactive",
        "card": {
            "header": {
                "template": template,
                "title": {"tag": "plain_text", "content": title},
            },
            "elements": elements,
        },
    }


def notify_national_im(result: dict[str, Any]) -> dict[str, Any]:
    """群通知之外，给本系统全国收件人私聊同一张卡片，成功时附 Excel。"""
    from directory_sync import load_national_recipients
    from feishu_im import resolve_phone_to_open_id, send_card_message, send_file_message

    people = load_national_recipients()
    if not people:
        return {"ok": True, "skipped": "no_national"}
    card = build_pipeline_card(result)["card"]
    report = str(result.get("report") or "")
    report_path = Path(report) if report else None
    sent: list[str] = []
    failed: list[dict[str, str]] = []
    for person in people:
        name = str(person.get("name") or person.get("phone") or "")
        open_id = str(person.get("open_id") or "").strip()
        phone = str(person.get("phone") or "").strip()
        try:
            if not open_id and phone:
                open_id = resolve_phone_to_open_id(phone)
            if not open_id:
                failed.append({"name": name, "error": "未解析"})
                continue
            send_card_message(open_id, card)
            if report_path and report_path.is_file():
                send_file_message(open_id, str(report_path))
            sent.append(name or open_id)
            print(f"[feishu] 全国收件人已私聊: {name or open_id}")
        except Exception as exc:
            failed.append({"name": name, "error": str(exc)})
            print(f"[feishu] 全国收件人私聊失败 {name}: {exc}")
    return {"ok": bool(sent) and not failed, "sent": sent, "failed": failed}


def notify_pipeline_result(result: dict[str, Any]) -> dict[str, Any]:
    """Notify Feishu group after pipeline finishes, then DM national recipients (with HeroClaw rule & Todo support)."""
    if result.get("status") == "dry_run":
        return {"ok": True, "skipped": "dry_run"}

    ok_status = str(result.get("status") or "") == "ok"
    trig = "sync_completed" if ok_status else "sync_failed"
    n_store = get_district_notify_store()
    active_rule = None
    if n_store is not None and n_store.path.exists():
        active_rule = n_store.primary_rule_for_trigger(trig)
        if active_rule is None:
            return {"ok": True, "skipped": "disabled_by_notify_rule"}

    payload = build_pipeline_card(result)
    ctx = {
        "周期": f"{result.get('year', '')} Q{result.get('quarter', '')}".strip(),
        "同步状态": "已完成" if ok_status else str(result.get("status") or "异常"),
        "文件份数": (result.get("crawl") or {}).get("fileCount") or 0,
        "开始时间": result.get("startedAt") or "",
        "完成时间": result.get("finishedAt") or "",
        "报表文件名": Path(str(result.get("report") or "")).name if result.get("report") else "",
        "异常原因": str(result.get("error") or ""),
    }
    do_notify = True
    do_todo = False
    roles_set = {"group", "national"}
    override_hook = ""
    todo_summary = f"处理售后业务数据同步异常（{ctx['周期']}）"
    if active_rule is not None and render_template_text is not None:
        d_mode = str(active_rule.get("delivery_mode") or "notify")
        do_notify = d_mode in ("notify", "both")
        do_todo = d_mode in ("todo", "both")
        roles_set = set(active_rule.get("recipient_roles") or [])
        override_hook = str(active_rule.get("group_target") or "").strip()
        r_title = render_template_text(active_rule.get("title_template", ""), ctx, system_id="district")
        r_body = render_template_text(active_rule.get("body_template", ""), ctx, system_id="district")
        todo_summary = render_template_text(active_rule.get("todo_summary_template", ""), ctx, system_id="district") or todo_summary
        if r_title:
            payload["card"]["header"]["title"]["content"] = r_title
        if r_body and payload["card"].get("elements"):
            payload["card"]["elements"][0]["text"]["content"] = r_body

    resp: dict[str, Any] = {"ok": True, "skipped": "group_disabled"}
    if do_notify and "group" in roles_set:
        resp = post_webhook(payload, override_url=override_hook, scene=(active_rule["name"] if active_rule else "售后业务数据同步通知"))
        if resp.get("ok"):
            print(f"[feishu] webhook ok: {resp.get('response')}")
        else:
            print(f"[feishu] webhook failed: {resp}")

    im: dict[str, Any] = {"ok": True, "skipped": "im_disabled"}
    if do_notify and bool(roles_set & {"national", "admin", "supervisor"}):
        try:
            im = notify_national_im(result)
        except Exception as exc:
            im = {"ok": False, "error": str(exc)}
            print(f"[feishu] 全国收件人私聊失败: {exc}")

    todo_info: dict[str, Any] = {"created": 0}
    if do_todo and _todo_from_env is not None:
        tc = _todo_from_env(dry_run=False)
        if tc is not None:
            from directory_sync import load_national_recipients
            from feishu_im import resolve_phone_to_open_id

            people = list(load_national_recipients())
            if active_rule and active_rule.get("custom_recipients"):
                people.extend(active_rule["custom_recipients"])
            for person in people:
                oid = str(person.get("open_id") or "").strip()
                ph = str(person.get("phone") or "").strip()
                if not oid and ph:
                    try:
                        oid = resolve_phone_to_open_id(ph)
                    except Exception:  # noqa: BLE001
                        oid = ""
                if oid:
                    tr = tc.create_todo(
                        summary=todo_summary,
                        assignee_open_ids=[oid],
                        description=ctx.get("异常原因") or ctx.get("报表文件名") or "",
                        origin_name="DMS 数据同步控制台",
                        origin_url=PUBLIC_BASE,
                        system="district",
                    )
                    if getattr(tr, "ok", False):
                        todo_info["created"] += 1

    return {"ok": bool(resp.get("ok")), "webhook": resp, "im": im, "todo": todo_info}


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
