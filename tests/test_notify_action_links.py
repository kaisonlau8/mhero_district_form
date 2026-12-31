"""验证区域报表（reportdb）与 DMS 数据同步控制台（scripts）全部飞书通知和待办均附带准确深链接与按钮。"""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _card_buttons(card: dict) -> list[dict]:
    buttons: list[dict] = []
    for el in (card or {}).get("elements") or []:
        if isinstance(el, dict) and el.get("tag") == "action":
            for act in el.get("actions") or []:
                if isinstance(act, dict) and act.get("tag") == "button":
                    buttons.append(act)
    return buttons


def _login_report(client: TestClient, username: str, password: str) -> None:
    r_get = client.get("/login")
    m = re.search(r'name="csrf"\s+value="([^"]+)"', r_get.text)
    assert m, r_get.text[:300]
    r = client.post(
        "/login",
        data={"username": username, "password": password, "csrf": m.group(1), "next": "/"},
        follow_redirects=False,
    )
    assert r.status_code in (302, 303), r.text


# ---------------------------------------------------------------------------
# 1. DMS 数据同步控制台（scripts/feishu_webhook.py + scripts/feishu_im.py）
# ---------------------------------------------------------------------------


def test_dms_pipeline_card_buttons_default_and_base_url_override(monkeypatch):
    import feishu_webhook as fw

    # 即使环境残留 127.0.0.1 的 PUBLIC_BASE_URL，也必须使用对外公网 /dms/ 链接
    monkeypatch.setenv("PUBLIC_BASE_URL", "http://127.0.0.1:9003")
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)

    ok_res = {
        "status": "ok",
        "year": 2026,
        "quarter": 4,
        "startedAt": "2026-12-30 07:00:00",
        "finishedAt": "2026-12-30 07:05:00",
        "report": "/tmp/区域各指标情况一览1230.xlsx",
        "crawl": {"status": "ok", "fileCount": 7},
        "error": "",
    }
    ok_card = fw.build_pipeline_card(ok_res)["card"]
    ok_btns = _card_buttons(ok_card)
    assert any(
        b.get("url") == "https://sso-after-sales.m-hero.com/dms/"
        and (b.get("text") or {}).get("content") == "查看同步状态"
        and b.get("type") == "primary"
        for b in ok_btns
    ), ok_btns
    assert any(
        b.get("url") == "https://sso-after-sales.m-hero.com/report/"
        and (b.get("text") or {}).get("content") == "查看区域报表"
        for b in ok_btns
    ), ok_btns
    assert any(
        b.get("url") == "https://sso-after-sales.m-hero.com/dms/api/report/latest"
        and (b.get("text") or {}).get("content") == "下载报表"
        for b in ok_btns
    ), ok_btns

    # 失败卡片必须带主按钮直达 DMS 控制台，且不包含下载报表按钮
    fail_card = fw.build_pipeline_card({**ok_res, "status": "failed", "error": "连接超时"})["card"]
    fail_btns = _card_buttons(fail_card)
    assert len(fail_btns) == 1
    assert fail_btns[0]["url"] == "https://sso-after-sales.m-hero.com/dms/"
    assert fail_btns[0]["text"]["content"] == "查看同步状态"

    # MHERO_PUBLIC_BASE_URL 自定义域名覆盖
    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://custom.m-hero.test/")
    custom_btns = _card_buttons(fw.build_pipeline_card(ok_res)["card"])
    assert any(b.get("url") == "https://custom.m-hero.test/dms/" for b in custom_btns)
    assert any(b.get("url") == "https://custom.m-hero.test/dms/api/report/latest" for b in custom_btns)


def test_dms_notify_pipeline_and_session_alert_heroclaw_links_and_todos(tmp_path, monkeypatch):
    import feishu_im
    import feishu_webhook as fw
    from mhero_auth.heroclaw import NotifyConfigStore

    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    monkeypatch.setattr(fw, "is_heroclaw_enabled", lambda: True)
    monkeypatch.setattr(feishu_im, "is_heroclaw_enabled", lambda: True)

    captured: dict[str, list[dict]] = {"webhook": [], "card": [], "text": [], "todo_open_id": [], "todo_phone": []}

    class _FakeHC:
        def __init__(self, system_id: str = "district"):
            self.system_id = system_id

        def send_webhook(self, url, payload, **kw):
            captured["webhook"].append({"url": url, "payload": payload, **kw})
            return {"ok": True, "notify_ok": True}

        def send_card(self, open_id, card, **kw):
            captured["card"].append({"open_id": open_id, "card": card, **kw})
            return {"ok": True, "notify_ok": True}

        def send_text(self, open_id, text, **kw):
            captured["text"].append({"open_id": open_id, "text": text, **kw})
            return {"ok": True, "notify_ok": True}

        def dispatch_todo(self, **kw):
            captured["todo_open_id"].append(kw)
            return {"ok": True, "todo_ok": True}

        def send(self, **kw):
            captured["todo_phone"].append(kw)
            return {"ok": True, "todo_ok": True}

    monkeypatch.setattr(fw, "HeroClawClient", _FakeHC)
    monkeypatch.setattr(feishu_im, "HeroClawClient", _FakeHC)
    monkeypatch.setattr(
        fw,
        "_collect_im_people",
        lambda **kw: [
            {"name": "测试甲", "open_id": "ou_test_001", "phone": "13800000001", "role": "national"},
            {"name": "测试乙", "open_id": "", "phone": "13800000002", "role": "national"},
        ],
    )
    monkeypatch.setattr(feishu_im, "resolve_phone_to_open_id", lambda phone: "")

    store = NotifyConfigStore("district", tmp_path / "district_rules.json")
    # 将 sync_completed 改为 card + both，以便一次验证群卡片、私聊卡片和飞书待办
    comp_rule = store.get_rule("district_sync_completed")
    assert comp_rule is not None
    comp_rule["delivery_mode"] = "both"
    comp_rule["msg_format"] = "card"
    comp_rule["recipient_roles"] = ["group", "national"]
    store.upsert_rule(comp_rule, actor="管理员")

    res_ok = fw.notify_pipeline_result(
        {
            "status": "ok",
            "year": 2026,
            "quarter": 4,
            "startedAt": "2026-12-30 07:00:00",
            "finishedAt": "2026-12-30 07:05:00",
            "report": "",
            "crawl": {"status": "ok", "fileCount": 7},
            "error": "",
        },
        store=store,
    )
    assert res_ok["ok"] is True
    assert res_ok["todo"]["created"] == 2

    expected_url = "https://sso-after-sales.m-hero.com/dms/"
    expected_label = "查看同步状态"

    # 1) 群机器人卡片
    assert len(captured["webhook"]) == 1
    wh = captured["webhook"][0]
    assert wh["action_url"] == expected_url
    assert wh["action_label"] == expected_label
    assert wh["event_type"] == "sync_completed"
    assert any(b["label"] == expected_label and b["url"] == expected_url and b["type"] == "primary" for b in (wh.get("buttons") or []))
    wh_btns = _card_buttons(wh["payload"]["card"])
    assert any(b.get("url") == expected_url and b["text"]["content"] == expected_label for b in wh_btns)

    # 2) 私聊卡片
    assert len(captured["card"]) == 2
    for item in captured["card"]:
        assert item["action_url"] == expected_url
        assert item["action_label"] == expected_label
        assert item["event_type"] == "sync_completed"
        assert any(b["label"] == expected_label and b["url"] == expected_url and b["type"] == "primary" for b in (item.get("buttons") or []))
        btns = _card_buttons(item["card"])
        assert any(b.get("url") == expected_url and b["text"]["content"] == expected_label for b in btns)

    # 3) 飞书待办（open_id 路径与 phone 路径均带 origin_url / action_url / description 深链接）
    assert len(captured["todo_open_id"]) == 1
    td_oid = captured["todo_open_id"][0]
    assert td_oid["origin_url"] == expected_url
    assert td_oid["origin_title"] == expected_label
    assert td_oid["action_url"] == expected_url
    assert td_oid["action_label"] == expected_label
    assert td_oid["event_type"] == "sync_completed"
    assert expected_url in td_oid["description"]

    assert len(captured["todo_phone"]) == 1
    td_ph = captured["todo_phone"][0]
    assert td_ph["action_url"] == expected_url
    assert td_ph["action_label"] == expected_label
    assert td_ph["event_type"] == "sync_completed"
    assert td_ph["todo"]["origin_url"] == expected_url
    assert td_ph["todo"]["origin_title"] == expected_label
    assert expected_url in td_ph["todo"]["description"]

    # 4) 将 sync_failed 改为 text + both，测试 notify_dms_session_alert
    for bucket in captured.values():
        bucket.clear()
    fail_rule = store.get_rule("district_sync_failed")
    assert fail_rule is not None
    fail_rule["delivery_mode"] = "both"
    fail_rule["msg_format"] = "text"
    fail_rule["recipient_roles"] = ["group", "national"]
    store.upsert_rule(fail_rule, actor="管理员")

    res_alert = fw.notify_dms_session_alert("会话过期需重新登录", stage="auto_refresh", attempts=2, store=store)
    assert res_alert["ok"] is True
    assert res_alert["todo"]["created"] == 2

    assert len(captured["webhook"]) == 1
    wh_txt = captured["webhook"][0]
    assert wh_txt["action_url"] == expected_url
    assert wh_txt["action_label"] == expected_label
    assert wh_txt["event_type"] == "sync_failed"
    assert expected_url in wh_txt["payload"]["content"]["text"]
    assert expected_label in wh_txt["payload"]["content"]["text"]

    assert len(captured["text"]) == 2
    for item in captured["text"]:
        assert item["action_url"] == expected_url
        assert item["action_label"] == expected_label
        assert item["event_type"] == "sync_failed"
        assert expected_url in item["text"]

    assert captured["todo_open_id"][0]["origin_url"] == expected_url
    assert captured["todo_open_id"][0]["event_type"] == "sync_failed"


def test_dms_direct_fallbacks_preserve_links_and_buttons(monkeypatch):
    import feishu_im
    import feishu_webhook as fw

    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://fallback.m-hero.test")
    monkeypatch.setattr(fw, "is_heroclaw_enabled", lambda: False)
    monkeypatch.setattr(feishu_im, "is_heroclaw_enabled", lambda: False)

    # 1) _dispatch_district_todos 降级直连 FeishuTodoClient.create_todo
    created_todos: list[dict] = []

    class _FakeTodoClient:
        def create_todo(self, **kw):
            created_todos.append(kw)
            return SimpleNamespace(ok=True)

    monkeypatch.setattr(fw, "_todo_from_env", lambda dry_run=False: _FakeTodoClient())
    info = fw._dispatch_district_todos(
        [{"name": "测试甲", "open_id": "ou_direct_1", "phone": "", "role": "national"}],
        todo_summary="处理同步异常",
        description="导出失败",
        event_type="sync_failed",
    )
    assert info["created"] == 1
    assert len(created_todos) == 1
    td = created_todos[0]
    assert td["origin_url"] == "https://fallback.m-hero.test/dms/"
    assert td["origin_title"] == "查看同步状态"
    assert td["action_url"] == "https://fallback.m-hero.test/dms/"
    assert td["action_label"] == "查看同步状态"
    assert td["event_type"] == "sync_failed"
    assert "https://fallback.m-hero.test/dms/" in td["description"]

    # 2) feishu_im.send_text_message & send_card_message 降级直连飞书 OpenAPI
    raw_calls: list[dict] = []
    monkeypatch.setattr(feishu_im, "_auth_headers", lambda: {"Authorization": "Bearer test"})
    monkeypatch.setattr(
        feishu_im,
        "_json_request",
        lambda method, url, **kw: raw_calls.append({"url": url, "payload": kw.get("payload")}) or {"data": {"message_id": "m1"}},
    )

    feishu_im.send_text_message(
        "ou_direct_1",
        "同步提醒正文",
        action_url="https://fallback.m-hero.test/dms/",
        action_label="查看同步状态",
        event_type="sync_failed",
    )
    feishu_im.send_card_message(
        "ou_direct_1",
        {"header": {"title": {"tag": "plain_text", "content": "测试卡片"}}, "elements": [{"tag": "div", "text": {"tag": "lark_md", "content": "内容"}}]},
        action_url="https://fallback.m-hero.test/dms/",
        action_label="查看同步状态",
        event_type="sync_failed",
    )
    assert len(raw_calls) == 2
    txt_body = json.loads(raw_calls[0]["payload"]["content"])["text"]
    assert "https://fallback.m-hero.test/dms/" in txt_body
    assert "查看同步状态" in txt_body

    card_body = json.loads(raw_calls[1]["payload"]["content"])
    btns = _card_buttons(card_body)
    assert any(
        b.get("url") == "https://fallback.m-hero.test/dms/"
        and (b.get("text") or {}).get("content") == "查看同步状态"
        for b in btns
    )


# ---------------------------------------------------------------------------
# 2. 区域报表（reportdb/webapp.py）：豁免提交 / 审批 / 周报发布 / 测试发送
# ---------------------------------------------------------------------------


def _seed_report_app(tmp_path: Path, monkeypatch):
    import mhero_auth.heroclaw as hc_mod
    from reportdb.auth import service as auth_svc
    from reportdb.db import connect
    from reportdb.webapp import create_app

    monkeypatch.setenv("REPORTDB_PBKDF2_ITERS", "1000")

    sent_payloads: list[dict] = []

    def _fake_hc_send(self, **kw):
        sent_payloads.append({"system": self.system_id, **kw})
        return {"ok": True, "notify_ok": True, "todo_ok": True}

    monkeypatch.setattr(hc_mod, "is_heroclaw_enabled", lambda: True)
    monkeypatch.setattr(hc_mod.HeroClawClient, "send", _fake_hc_send)
    monkeypatch.setattr(hc_mod.HeroClawClient, "enabled", property(lambda self: True))
    monkeypatch.setenv("REPORTDB_ADMIN_NOTIFY_PHONES", "值班管理员:13900009991")

    db = tmp_path / "rpt_links.sqlite3"
    app = create_app(db)
    c = connect(db)
    now = "2026-12-30 09:00:00"
    with c:
        c.execute(
            "INSERT INTO users(username,display_name,password_hash,role,full_detail,disabled,auth_source,created_at,supervisor_name)"
            " VALUES (?,?,?,?,1,0,'local',?,'')",
            ("13800008881", "报表管理员", auth_svc.hash_password("Admin123456!"), "admin", now),
        )
        c.execute(
            "INSERT INTO users(username,display_name,password_hash,role,full_detail,disabled,auth_source,created_at,supervisor_name)"
            " VALUES (?,?,?,?,1,0,'local',?,'王督导')",
            ("13700007771", "王督导", auth_svc.hash_password("Sup12345678!"), "supervisor", now),
        )
        c.execute(
            "INSERT INTO stores(code,name,region,seq,active,supervisor,supervisor_phone)"
            " VALUES ('S01','武汉测试店','华中',1,1,'王督导','13700007771')"
        )
        c.execute(
            "INSERT INTO snapshots(snapshot_date,ingested_at,source) VALUES ('2026-12-30', ?, 'test')",
            (now,),
        )
        c.execute(
            "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,requested_by,requested_at,request_snapshot,status,kind)"
            " VALUES ('LDP91700000009901','LDP91700000009901','first_service','S01','武汉测试店','华中','其他','提交测试','13700007771',?,'2026-12-30','pending','exempt')",
            (now,),
        )
    c.close()
    return app, db, sent_payloads


def test_report_exemption_submitted_and_reviewed_carry_deep_links_and_todo_origin(tmp_path, monkeypatch):
    from reportdb import exemptions as ex_mod

    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    app, db, sent_payloads = _seed_report_app(tmp_path, monkeypatch)

    # 1) 督导提交豁免申请 -> 触发 report_exemption_submitted（默认 delivery_mode=both，同时发通知与待办）
    sup = TestClient(app)
    _login_report(sup, "13700007771", "Sup12345678!")
    tok_html = sup.get("/exemptions/mine").text
    csrf_m = re.search(r'name="csrf"\s+value="([^"]+)"', tok_html) or re.search(r'csrf_token["\']?\s*[:=]\s*["\']([^"\']+)', tok_html)
    if not csrf_m:
        tok_html = sup.get("/account/password").text
        csrf_m = re.search(r'name="csrf"\s+value="([^"]+)"', tok_html)
    assert csrf_m

    monkeypatch.setattr(
        ex_mod,
        "request_exemptions",
        lambda *args, **kwargs: {"created": [1], "skipped": [], "problems": []},
    )
    r_sub = sup.post(
        "/exemptions/request",
        data={"indicator": "first_service", "date": "2026-12-30", "reason_1": "客户要求豁免", "csrf": csrf_m.group(1)},
        follow_redirects=False,
    )
    assert r_sub.status_code in (302, 303)
    assert sent_payloads, "豁免提交应通过 HeroClaw 派发通知与待办"

    expected_ex_url = "https://sso-after-sales.m-hero.com/report/admin/exemptions"
    expected_ex_label = "处理豁免申请"
    for item in sent_payloads:
        assert item["system"] == "report"
        assert item["event_type"] == "exemption_submitted"
        assert item["action_url"] == expected_ex_url
        assert item["action_label"] == expected_ex_label
        struct_btns = item.get("buttons") or []
        assert [b["label"] for b in struct_btns] == ["同意", "驳回", "查看详情"], struct_btns
        assert [b["type"] for b in struct_btns] == ["primary", "danger", "default"], struct_btns
        assert "/report/admin/exemptions/1/quick-action?decision=approve&token=" in struct_btns[0]["url"]
        assert "/report/admin/exemptions/1/quick-action?decision=reject&token=" in struct_btns[1]["url"]
        assert struct_btns[2]["url"] == expected_ex_url
        if item.get("card"):
            btns = _card_buttons(item["card"])
            assert [(b.get("text") or {}).get("content") for b in btns] == ["同意", "驳回", "查看详情"], btns
            assert [b.get("type") for b in btns] == ["primary", "danger", "default"], btns
            assert btns[2].get("url") == expected_ex_url
        if item.get("todo"):
            assert item["todo"]["origin_url"] == expected_ex_url
            assert item["todo"]["origin_title"] == expected_ex_label
            assert item["todo"]["action_url"] == expected_ex_url
            assert item["todo"]["action_label"] == expected_ex_label
            assert expected_ex_url in item["todo"]["description"]
    assert any(item.get("todo") for item in sent_payloads), "豁免提交默认规则应包含飞书待办"

    # 2) 管理员审批豁免申请 -> 触发 report_exemption_reviewed
    sent_payloads.clear()
    adm = TestClient(app)
    _login_report(adm, "13800008881", "Admin123456!")
    adm_html = adm.get("/admin/exemptions").text
    adm_csrf = re.search(r'name="csrf"\s+value="([^"]+)"', adm_html)
    assert adm_csrf
    r_rev = adm.post(
        "/admin/exemptions/review",
        data={"action": "approve", "ids": ["1"], "comment": "核实通过", "csrf": adm_csrf.group(1)},
        follow_redirects=False,
    )
    assert r_rev.status_code in (302, 303)
    assert sent_payloads, "豁免审批应派发结果通知"
    expected_mine_url = "https://sso-after-sales.m-hero.com/report/exemptions/mine"
    expected_rpt_url = "https://sso-after-sales.m-hero.com/report/"
    for item in sent_payloads:
        assert item["event_type"] == "exemption_reviewed"
        assert item["action_url"] == expected_mine_url
        assert item["action_label"] == "查看审批结果"
        struct_btns = item.get("buttons") or []
        assert [(b["label"], b["type"], b["url"]) for b in struct_btns] == [
            ("查看审批结果", "primary", expected_mine_url),
            ("查看区域报表", "default", expected_rpt_url),
        ], struct_btns
        if item.get("card"):
            btns = _card_buttons(item["card"])
            assert [(b["text"]["content"], b["type"], b["url"]) for b in btns] == [
                ("查看审批结果", "primary", expected_mine_url),
                ("查看区域报表", "default", expected_rpt_url),
            ], btns


def test_report_weekly_published_and_test_send_carry_deep_links_and_override(tmp_path, monkeypatch):
    from reportdb import weekly_report as weekly_mod
    from reportdb.db import connect

    monkeypatch.setenv("MHERO_PUBLIC_BASE_URL", "https://report-custom.m-hero.test")
    app, db, sent_payloads = _seed_report_app(tmp_path, monkeypatch)

    # 写入一个合成全国收件人或走管理员角色确保有接收人
    # 并将 report_periodic_ready 接收角色设为 admin（测试独立不依赖外部 national_recipients.json）
    c = connect(db)
    c.close()

    adm = TestClient(app)
    _login_report(adm, "13800008881", "Admin123456!")

    cfg = adm.get("/api/notifications/config").json()
    pub_rule = next(r for r in cfg["rules"] if r["id"] == "report_periodic_ready")
    pub_rule["recipient_roles"] = ["admin"]
    pub_rule["delivery_mode"] = "both"
    pub_rule["todo_summary_template"] = pub_rule.get("todo_summary_template") or "查阅区域报表（{报表周期}）"
    save_r = adm.post("/api/notifications/rules", json=pub_rule)
    assert save_r.status_code == 200 and save_r.json()["ok"], save_r.text

    # 1) 触发周报发布（/reports/weekly/import）
    page_html = adm.get("/account/password").text
    csrf_m = re.search(r'name="csrf"\s+value="([^"]+)"', page_html)
    assert csrf_m
    monkeypatch.setattr(weekly_mod, "import_operation", lambda *args, **kwargs: None)

    sent_payloads.clear()
    r_imp = adm.post(
        "/reports/weekly/import",
        data={"kind": "operation", "week": "2026-12-28", "csrf": csrf_m.group(1)},
        files={"file": ("weekly_demo.xlsx", io.BytesIO(b"PK\x03\x04demo"), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert r_imp.status_code in (302, 303)
    assert sent_payloads, "周报发布应触发 report_published 通知"

    expected_rpt_url = "https://report-custom.m-hero.test/report/"
    expected_rpt_label = "查看区域报表"
    for item in sent_payloads:
        assert item["system"] == "report"
        assert item["event_type"] == "report_published"
        assert item["action_url"] == expected_rpt_url
        assert item["action_label"] == expected_rpt_label
        if item.get("card"):
            btns = _card_buttons(item["card"])
            assert any(
                b.get("url") == expected_rpt_url and (b.get("text") or {}).get("content") == expected_rpt_label
                for b in btns
            ), btns
        if item.get("todo"):
            assert item["todo"]["origin_url"] == expected_rpt_url
            assert item["todo"]["origin_title"] == expected_rpt_label

    # 2) 测试发送接口（dry_run=True）对豁免与周报规则也必须自动带出准确深链接
    sent_payloads.clear()
    r_t1 = adm.post("/api/notifications/test", json={"rule_id": "report_exemption_submitted", "dry_run": True})
    assert r_t1.status_code == 200 and r_t1.json()["ok"]
    r_t2 = adm.post("/api/notifications/test", json={"rule_id": "report_periodic_ready", "dry_run": True})
    assert r_t2.status_code == 200 and r_t2.json()["ok"]

    assert len(sent_payloads) == 2
    assert sent_payloads[0]["action_url"] == "https://report-custom.m-hero.test/report/admin/exemptions"
    assert sent_payloads[0]["action_label"] == "处理豁免申请"
    assert sent_payloads[1]["action_url"] == "https://report-custom.m-hero.test/report/"
    assert sent_payloads[1]["action_label"] == "查看区域报表"
