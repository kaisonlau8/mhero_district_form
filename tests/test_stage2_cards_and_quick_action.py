"""Stage 2 升级验收测试：
1. 全局更名（无「猛士服务运营」残留）；
2. 全面取消手动刷新/手动同步 UI 按钮（保留后台定时同步能力）；
3. 顶部流内提示条切换为 .ant-alert-toast-auto + MheroFeedback 浮层提示与滚动位置保持；
4. HeroClaw 飞书卡片交互按钮与签名一键审批落地页（GET 只读防预加载误写、POST 校验 admin + HMAC 签名落库并回发结果卡片）。
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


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


def _seed_quick_action_app(tmp_path: Path, monkeypatch):
    import mhero_auth.heroclaw as hc_mod
    from reportdb.auth import service as auth_svc
    from reportdb.db import connect
    from reportdb.webapp import create_app

    monkeypatch.setenv("REPORTDB_PBKDF2_ITERS", "1000")
    monkeypatch.setenv("MHERO_AUTH_SSO_SECRET", "stage2-test-sso-secret-key-2026")
    monkeypatch.setenv("REPORTDB_ADMIN_NOTIFY_PHONES", "值班管理员:13900009992")
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)

    sent_payloads: list[dict] = []

    def _fake_hc_send(self, **kw):
        sent_payloads.append({"system": self.system_id, **kw})
        return {"ok": True, "notify_ok": True, "todo_ok": True}

    monkeypatch.setattr(hc_mod, "is_heroclaw_enabled", lambda: True)
    monkeypatch.setattr(hc_mod.HeroClawClient, "send", _fake_hc_send)
    monkeypatch.setattr(hc_mod.HeroClawClient, "enabled", property(lambda self: True))

    db = tmp_path / "quick_action.sqlite3"
    app = create_app(db)
    c = connect(db)
    now = "2026-12-31 09:30:00"
    with c:
        c.execute(
            "INSERT INTO users(username,display_name,password_hash,role,full_detail,disabled,auth_source,created_at,supervisor_name)"
            " VALUES (?,?,?,?,1,0,'local',?,'')",
            ("13800006601", "陈超管", auth_svc.hash_password("Admin123456!"), "admin", now),
        )
        c.execute(
            "INSERT INTO users(username,display_name,password_hash,role,full_detail,disabled,auth_source,created_at,supervisor_name)"
            " VALUES (?,?,?,?,1,0,'local',?,'')",
            ("13800006602", "李只读", auth_svc.hash_password("Readonly1234!"), "readonly_admin", now),
        )
        c.execute(
            "INSERT INTO users(username,display_name,password_hash,role,full_detail,disabled,auth_source,created_at,supervisor_name)"
            " VALUES (?,?,?,?,1,0,'local',?,'赵督导')",
            ("13700006603", "赵督导", auth_svc.hash_password("Sup12345678!"), "supervisor", now),
        )
        c.execute(
            "INSERT INTO stores(code,name,region,seq,active,supervisor,supervisor_phone)"
            " VALUES ('ST01','武汉示范店','华中',1,1,'赵督导','13700006603')"
        )
        c.execute(
            "INSERT INTO snapshots(snapshot_date,ingested_at,source) VALUES ('2026-12-31', ?, 'test')",
            (now,),
        )
        c.execute(
            "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,requested_by,requested_at,request_snapshot,status,kind)"
            " VALUES ('LDP917QA000000001','LDP917QA000000001','first_service','ST01','武汉示范店','华中','其他','首保特殊情况','13700006603',?,'2026-12-31','pending','exempt')",
            (now,),
        )
        c.execute(
            "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,requested_by,requested_at,request_snapshot,status,kind)"
            " VALUES ('LDP917QA000000002','LDP917QA000000002','__all__','ST01','武汉示范店','华中','出口车','出口整车剔除','13700006603',?,'2026-12-31','pending','exclude')",
            (now,),
        )
    c.close()
    return app, db, sent_payloads


def test_global_rename_and_no_manual_sync_buttons():
    # 1) 全仓模板与源码零「猛士服务运营」残留
    for folder in ("reportdb", "templates", "scripts", "app"):
        for fp in (ROOT / folder).rglob("*"):
            if not fp.is_file() or fp.suffix not in {".py", ".html", ".js", ".css", ".md"}:
                continue
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            assert "猛士服务运营" not in txt, f"发现未更名残留: {fp}"

    # 2) DMS 控制台模板全面移除手动同步/刷新按钮
    dash_tpl = (ROOT / "templates" / "dashboard.html").read_text(encoding="utf-8")
    for forbidden in (
        'id="btn-sync-all"',
        'id="btn-sync-owners"',
        'id="btn-sync-reminders"',
        'id="btn-sync-accident"',
        'id="btn-run"',
        'id="btn-skip"',
        "立即同步",
        "同步全部业务数据",
        "同步并生成日报",
        "使用当前数据生成日报",
        "triggerHubSync",
        "runPipeline",
    ):
        assert forbidden not in dash_tpl, f"DMS 控制台仍含手动同步入口: {forbidden}"
    assert "自动同步周期" in dash_tpl
    assert "最新自动同步时间" in dash_tpl
    assert "MheroFeedback.confirm" in dash_tpl

    # 3) reportdb 模板不含手动同步统一账号按钮表单，且全部操作提示条已升级为 .ant-alert-toast-auto
    admin_users_tpl = (ROOT / "reportdb" / "templates" / "admin_users.html").read_text(encoding="utf-8")
    assert "/admin/users/sync-sso" not in admin_users_tpl

    for tpl_name in (
        "admin_exemptions.html",
        "admin_exemption_detail.html",
        "exemption_quick_action.html",
        "exemption_mine.html",
        "exemption_new.html",
        "exclusion_new.html",
        "exclusion_rules.html",
        "spare_settings.html",
        "weekly.html",
        "weekly_import.html",
        "account.html",
        "admin_users.html",
        "admin_user_stores.html",
    ):
        txt = (ROOT / "reportdb" / "templates" / tpl_name).read_text(encoding="utf-8")
        assert "ant-alert-toast-auto" in txt, f"{tpl_name} 缺少 ant-alert-toast-auto"
        assert "▼" not in txt and "▾" not in txt, f"{tpl_name} 含禁用倒三角"

    # 4) feedback.js 与 antd-lite.css 已同步 MheroFeedback 底座
    fb_js = (ROOT / "reportdb" / "assets" / "ds" / "feedback.js").read_text(encoding="utf-8")
    ds_css = (ROOT / "reportdb" / "assets" / "ds" / "antd-lite.css").read_text(encoding="utf-8")
    assert "window.MheroFeedback" in fb_js
    assert "consumeAutoAlerts" in fb_js
    assert ".ant-alert-toast-auto" in ds_css

    # 5) 区域报表全部模板无原生 confirm() 且审批列表保留滚动位置脚本
    for fp in (ROOT / "reportdb" / "templates").glob("*.html"):
        tpl_txt = fp.read_text(encoding="utf-8")
        assert "return confirm(" not in tpl_txt, f"{fp.name} 仍含原生 confirm()"
    ex_tpl = (ROOT / "reportdb" / "templates" / "admin_exemptions.html").read_text(encoding="utf-8")
    assert "mhero_report_admin_exemptions_scroll" in ex_tpl


def test_quick_action_approval_flow_end_to_end(tmp_path, monkeypatch):
    from mhero_auth.core import sign_action_token
    from reportdb import exemptions as ex_mod
    from reportdb.db import connect

    app, db, sent_payloads = _seed_quick_action_app(tmp_path, monkeypatch)

    # 1) 督导提交申请后，HeroClaw 发出带签名同意/驳回/查看详情 3 按钮卡片
    sup = TestClient(app)
    _login_report(sup, "13700006603", "Sup12345678!")
    sup_csrf = re.search(r'name="csrf"\s+value="([^"]+)"', sup.get("/account/password").text).group(1)
    monkeypatch.setattr(
        ex_mod,
        "request_exemptions",
        lambda *a, **kw: {"created": [1], "skipped": [], "problems": []},
    )
    r_sub = sup.post(
        "/exemptions/request",
        data={"indicator": "first_service", "date": "2026-12-31", "reason_1": "首保特殊情况", "csrf": sup_csrf},
        follow_redirects=False,
    )
    assert r_sub.status_code in (302, 303)
    assert sent_payloads
    btns = sent_payloads[0]["buttons"]
    assert [(b["label"], b["type"]) for b in btns] == [
        ("同意", "primary"),
        ("驳回", "danger"),
        ("查看详情", "default"),
    ]
    assert btns[2]["url"] == "https://sso-after-sales.m-hero.com/report/admin/exemptions"

    approve_url = urlsplit(btns[0]["url"])
    reject_url = urlsplit(btns[1]["url"])
    approve_qs = parse_qs(approve_url.query)
    reject_qs = parse_qs(reject_url.query)
    approve_tok = approve_qs["token"][0]
    reject_tok = reject_qs["token"][0]
    assert approve_url.path == "/report/admin/exemptions/1/quick-action"
    assert approve_qs["decision"] == ["approve"]
    assert reject_qs["decision"] == ["reject"]

    # 2) 未登录访问落地页 -> 跳转登录且保留 decision & token
    anon = TestClient(app)
    r_anon = anon.get(f"/admin/exemptions/1/quick-action?decision=approve&token={approve_tok}", follow_redirects=False)
    assert r_anon.status_code in (302, 303)
    assert "quick-action" in r_anon.headers["location"]
    assert "decision%3Dapprove" in r_anon.headers["location"]

    # 3) 督导与只读管理员无权访问 GET / POST（403）
    assert sup.get(f"/admin/exemptions/1/quick-action?decision=approve&token={approve_tok}").status_code == 403
    ro = TestClient(app)
    _login_report(ro, "13800006602", "Readonly1234!")
    assert ro.get(f"/admin/exemptions/1/quick-action?decision=approve&token={approve_tok}").status_code == 403

    # 4) 超级管理员登录校验非法/篡改/错位/过期签名 -> 400 且绝不写库
    adm = TestClient(app)
    _login_report(adm, "13800006601", "Admin123456!")
    assert adm.get(f"/admin/exemptions/1/quick-action?decision=approve&token={approve_tok}tampered").status_code == 400
    assert adm.get(f"/admin/exemptions/1/quick-action?decision=reject&token={approve_tok}").status_code == 400
    assert adm.get(f"/admin/exemptions/2/quick-action?decision=approve&token={approve_tok}").status_code == 400
    expired_tok = sign_action_token(
        "stage2-test-sso-secret-key-2026",
        "exemption_approve",
        "1",
        ttl=1,
        now=time.time() - 3600,
    )
    assert adm.get(f"/admin/exemptions/1/quick-action?decision=approve&token={expired_tok}").status_code == 400

    # 5) 超级管理员合法 GET：展示清晰 BoardUI 落地页且绝不修改数据库（防预加载器误写库）
    r_get_ok = adm.get(f"/admin/exemptions/1/quick-action?decision=approve&token={approve_tok}")
    assert r_get_ok.status_code == 200
    html_ok = r_get_ok.text
    assert "确认同意" in html_ok
    assert "LDP917QA000000001" in html_ok
    assert "武汉示范店" in html_ok
    assert "赵督导" in html_ok
    assert "13700006603" not in html_ok
    assert "13800006601" not in html_ok
    assert "▼" not in html_ok and "▾" not in html_ok
    assert 'class="ant-page-header-sub"' not in html_ok

    c = connect(db)
    assert c.execute("SELECT status FROM exemptions WHERE id=1").fetchone()["status"] == "pending"
    c.close()

    # 6) 超级管理员 POST 确认同意 -> 落库 approved + 跳转详情页带浮层 toast + HeroClaw 回发结果卡片
    adm_csrf = re.search(r'name="csrf"\s+value="([^"]+)"', html_ok).group(1)
    sent_payloads.clear()
    r_post_ok = adm.post(
        "/admin/exemptions/1/quick-action",
        data={"decision": "approve", "token": approve_tok, "comment": "一键核实同意", "csrf": adm_csrf},
        follow_redirects=False,
    )
    assert r_post_ok.status_code == 303
    assert r_post_ok.headers["location"].startswith("/admin/exemptions/1?msg=")

    c = connect(db)
    row1 = c.execute("SELECT status, review_comment FROM exemptions WHERE id=1").fetchone()
    assert row1["status"] == "approved"
    assert row1["review_comment"] == "一键核实同意"
    c.close()

    assert sent_payloads, "一键审批后应回发 HeroClaw 审批结果卡片"
    rev_btns = sent_payloads[0]["buttons"]
    assert [(b["label"], b["type"], b["url"]) for b in rev_btns] == [
        ("查看审批结果", "primary", "https://sso-after-sales.m-hero.com/report/exemptions/mine"),
        ("查看区域报表", "default", "https://sso-after-sales.m-hero.com/report/"),
    ]

    # 跟随跳转到详情页，验证浮层 toast 标记存在
    r_detail = adm.get(r_post_ok.headers["location"])
    assert r_detail.status_code == 200
    assert "ant-alert-toast-auto" in r_detail.text
    assert "已批准申请 #1" in r_detail.text

    # 7) 重复访问已处理的链接 -> 提示无需重复处理，不重复发通知
    sent_payloads.clear()
    r_dup = adm.get(f"/admin/exemptions/1/quick-action?decision=approve&token={approve_tok}")
    assert r_dup.status_code == 200
    assert "无需重复处理" in r_dup.text
    assert "确认同意" not in r_dup.text
    r_dup_post = adm.post(
        "/admin/exemptions/1/quick-action",
        data={"decision": "approve", "token": approve_tok, "csrf": adm_csrf},
    )
    assert r_dup_post.status_code == 200
    assert not sent_payloads

    # 8) 整车剔除单提交时生成 /report/admin/exclusions/2/quick-action 按钮，并通过该链接完成一键驳回
    sent_payloads.clear()
    monkeypatch.setattr(
        ex_mod,
        "request_exclusions",
        lambda *a, **kw: {"created": [2], "skipped": [], "problems": []},
    )
    monkeypatch.setattr(ex_mod, "supervisor_target_out_of_scope", lambda *a, **kw: False)
    r_sub_exc = sup.post(
        "/exclusions/request",
        data={"date": "2026-12-31", "xreason_LDP917QA000000002": "出口整车剔除", "csrf": sup_csrf},
        follow_redirects=False,
    )
    assert r_sub_exc.status_code in (302, 303)
    assert sent_payloads, "剔除申请提交应派发 HeroClaw 卡片"
    exc_btns = sent_payloads[0]["buttons"]
    assert [(b["label"], b["type"]) for b in exc_btns] == [
        ("同意", "primary"),
        ("驳回", "danger"),
        ("查看详情", "default"),
    ]
    exc_app_url = urlsplit(exc_btns[0]["url"])
    exc_rej_url = urlsplit(exc_btns[1]["url"])
    assert exc_app_url.path == "/report/admin/exclusions/2/quick-action"
    assert exc_rej_url.path == "/report/admin/exclusions/2/quick-action"
    assert exc_btns[2]["url"] == "https://sso-after-sales.m-hero.com/report/admin/exemptions"
    tok_rej2 = parse_qs(exc_rej_url.query)["token"][0]

    r_rej_get = adm.get(f"/admin/exclusions/2/quick-action?decision=reject&token={tok_rej2}")
    assert r_rej_get.status_code == 200
    assert "确认驳回" in r_rej_get.text
    assert 'action="/admin/exclusions/2/quick-action"' in r_rej_get.text
    csrf2 = re.search(r'name="csrf"\s+value="([^"]+)"', r_rej_get.text).group(1)

    r_rej_empty = adm.post(
        "/admin/exclusions/2/quick-action",
        data={"decision": "reject", "token": tok_rej2, "comment": "   ", "csrf": csrf2},
    )
    assert r_rej_empty.status_code == 400
    assert "请填写驳回理由" in r_rej_empty.text

    sent_payloads.clear()
    r_rej_ok = adm.post(
        "/admin/exclusions/2/quick-action",
        data={"decision": "reject", "token": tok_rej2, "comment": "缺少报关单证明", "csrf": csrf2},
        follow_redirects=False,
    )
    assert r_rej_ok.status_code == 303
    c = connect(db)
    row2 = c.execute("SELECT status, review_comment FROM exemptions WHERE id=2").fetchone()
    assert row2["status"] == "rejected"
    assert row2["review_comment"] == "缺少报关单证明"
    c.close()
    assert sent_payloads
    assert [(b["label"], b["type"], b["url"]) for b in sent_payloads[0]["buttons"]] == [
        ("查看审批结果", "primary", "https://sso-after-sales.m-hero.com/report/exemptions/mine"),
        ("查看区域报表", "default", "https://sso-after-sales.m-hero.com/report/"),
    ]
