import io
import re

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from reportdb.auth import service
from reportdb.ingest import ingest_datasets
from reportdb.webapp import create_app
from test_reportdb_calc import make_data

PAGES = ["/", "/tables/summary", "/tables/region-ranking", "/tables/direct-stores", "/tables/direct-ranking",
         "/tables/spare-parts", "/reports/weekly", "/data/stock", "/data/task", "/data/first-service",
         "/data/second-service", "/data/new-policy", "/data/renewal"]


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setenv("REPORTDB_PBKDF2_ITERS", "1000")


def login(client, username, password, expect=303):
    r = client.get("/login")
    csrf = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
    r = client.post("/login", data={"username": username, "password": password, "csrf": csrf, "next": "/"},
                    follow_redirects=False)
    assert r.status_code == expect, r.text[:200]
    return r


@pytest.fixture()
def app_env(tmp_path, conn):
    data, origin = make_data(conn)
    data["task"][0][8] = "LDP29H925TM016610"   # 完整 VIN，用来测脱敏
    data["task"][0][9] = "王晓华"
    ingest_datasets(conn, "2026-01-01", data, source="t", origin_renewal=origin)
    service.create_user(conn, "boss", "boss-password-1", role="admin")
    service.create_user(conn, "viewer1", "viewer-password-1", role="viewer")
    service.create_user(conn, "auditor", "auditor-password-1", role="viewer", full_detail=True)
    conn.close()
    return tmp_path / "t.sqlite3"


@pytest.fixture()
def client(app_env):
    """已用管理员登录的客户端。"""
    c = TestClient(create_app(app_env))
    login(c, "boss", "boss-password-1")
    return c


@pytest.fixture()
def viewer(app_env):
    c = TestClient(create_app(app_env))
    login(c, "viewer1", "viewer-password-1")
    return c


@pytest.fixture()
def anon(app_env):
    return TestClient(create_app(app_env))


def conn_path(tmp_path):
    return tmp_path / "t.sqlite3"


def test_all_pages_and_api(client):
    for p in PAGES:
        r = client.get(p)
        assert r.status_code == 200, p
        assert "<html" in r.text
    for p in ["/api/health", "/api/snapshots", "/api/tables", "/api/tables/summary", "/api/tables/spare-parts",
              "/api/stores", "/api/quality", "/api/data/task?size=5"]:
        assert client.get(p).status_code == 200, p
    assert client.get("/tables/nope").status_code == 404
    assert client.get("/tables/summary?date=1999-01-01").status_code == 404
    t = client.get("/api/tables/summary").json()
    assert t["blocks"][0]["rows"][0][0] == "华北" and len(t["blocks"]) == 6


def test_filters_and_pagination(client):
    html = client.get("/tables/direct-stores", params={"q": "南宁"}).text
    assert "猛士汽车南宁江南用户中心" in html and "天津北辰" not in html
    assert client.get("/data/task", params={"q": "南宁", "size": 10}).status_code == 200
    j = client.get("/api/data/task", params={"size": 1, "page": 2}).json()
    assert j["total"] == 3 and len(j["rows"]) == 1
    j = client.get("/api/data/stock", params={"q": "22806000", "region": ""}).json()
    assert j["total"] == 2


def test_masking_by_permission(app_env, client, viewer):
    # 用户（viewer）只看汇总：明细页 / 明细接口 / 明细导出一律 403（不论 full_detail）
    for u in ("/api/data/task", "/data/task", "/export/data/task.xlsx", "/data/task?token=x"):
        assert viewer.get(u).status_code == 403, u
    assert viewer.get("/api/data/task", headers={"X-Reportdb-Token": "x"}).status_code == 403
    assert viewer.get("/").status_code == 200
    # 管理员完整
    ok = client.get("/api/data/task").json()
    assert ok["masked"] is False and ok["rows"][0]["vin"] == "LDP29H925TM016610"
    aud = TestClient(create_app(app_env))
    login(aud, "auditor", "auditor-password-1")
    assert aud.get("/api/data/task").status_code == 403


def test_interaction_feedback_markup(anon, client):
    """按钮 loading / Spin / 上传进度 / message 的样式和脚本随页面下发。"""
    login_html = anon.get("/login").text
    home = client.get("/").text
    spare = client.get("/settings/spare-parts").text
    for html in (login_html, home):
        assert "antd-feedback" in html
        assert "ant-btn-loading" in html
        assert "ant-spin-fullscreen" in html
        assert "ant-message" in html
        assert "ant-progress" in html
        assert 'id="i-loading"' in html
    assert 'type="file"' in spare and "/settings/spare-parts/upload" in spare
    assert 'class="ant-btn ant-btn-primary" type="submit"' in login_html


def test_reportdb_and_district_notifications_management(client, viewer, app_env, tmp_path, monkeypatch):
    import re
    import sqlite3

    # 1) 区域报表（FastAPI）顶栏去重 + 规则边界文案 + 通知管理权限与审计
    home_html = client.get("/").text
    hdr_m = re.search(r"<header\b[^>]*class=\"topbar\"[^>]*>.*?</header>", home_html, re.S)
    assert hdr_m is not None
    assert hdr_m.group(0).count('href="/notifications"') == 1, "顶栏「通知管理」不应重复出现"

    excl_html = client.get("/settings/exclusion-rules").text
    assert 'class="ant-page-header-sub"' not in excl_html
    assert 'href="/notifications"' in excl_html

    r_page = client.get("/notifications")
    assert r_page.status_code == 200
    assert "通知管理" in r_page.text
    assert "全国收件人" in r_page.text
    assert "督导提交指标修正或剔除申请提醒" in r_page.text
    assert "▼" not in r_page.text and "▾" not in r_page.text

    # 普通用户（user/viewer）无权访问通知管理与规则配置（全部 403）
    assert viewer.get("/notifications").status_code == 403
    assert viewer.post("/api/notifications/rules", json={"name": "禁止"}).status_code == 403
    assert viewer.post("/api/notifications/rules/report_exemption_submitted/toggle", json={"enabled": False}).status_code == 403
    assert viewer.post("/api/notifications/rules/report_exemption_submitted/delete").status_code == 403
    assert viewer.post("/api/notifications/test", json={"rule_id": "report_exemption_submitted", "dry_run": True}).status_code == 403

    # 模板变量校验 + 安全测试发送防呆（禁止未填手机号真实群发）
    r_bad_var = client.post(
        "/api/notifications/rules",
        json={
            "name": "非法变量测试",
            "trigger_type": "exemption_reviewed",
            "delivery_mode": "notify",
            "recipient_roles": ["applicant"],
            "title_template": "标题",
            "body_template": "非法字段：{不存在的字段}",
        },
    )
    assert r_bad_var.status_code == 400

    r_bad_test = client.post(
        "/api/notifications/test",
        json={"rule_id": "report_exemption_submitted", "dry_run": False, "test_phone": ""},
    )
    assert r_bad_test.status_code == 400

    # 管理员可保存规则、启停、演练测试并记录审计日志
    r_save = client.post(
        "/api/notifications/rules",
        json={
            "name": "驳回申请同步待办",
            "trigger_type": "exemption_reviewed",
            "delivery_mode": "both",
            "recipient_roles": ["applicant", "supervisor"],
            "title_template": "审批反馈：{审批结果}",
            "body_template": "门店：{门店名称}",
            "todo_summary_template": "复核申请：{门店名称}",
        },
    )
    assert r_save.status_code == 200
    rule_id = r_save.json()["rule"]["id"]
    r_tog = client.post(f"/api/notifications/rules/{rule_id}/toggle", json={"enabled": False})
    assert r_tog.status_code == 200 and r_tog.json()["rule"]["enabled"] is False
    r_test = client.post("/api/notifications/test", json={"rule_id": rule_id, "dry_run": True})
    assert r_test.status_code == 200
    assert r_test.json()["ok"] is True
    r_del = client.post(f"/api/notifications/rules/{rule_id}/delete")
    assert r_del.status_code == 200

    # 审计表记录 notify.* 操作（本地 /admin/users 已停用并迁入黄页权限管理中心）
    assert client.get("/admin/users", follow_redirects=False).status_code == 302
    con_a = sqlite3.connect(str(app_env))
    try:
        actions = {r[0] for r in con_a.execute("SELECT action FROM audit_log").fetchall()}
    finally:
        con_a.close()
    assert {"notify.save", "notify.toggle", "notify.test", "notify.delete"}.issubset(actions)

    # 2) DMS 数据同步控制台（Flask）通知管理页 + 首页联动单一配置源
    import scripts.web_console as dms_wc
    import feishu_webhook as fw

    rules_file = tmp_path / "dms_rules.json"
    if dms_wc._district_notify_store is not None:
        monkeypatch.setattr(dms_wc._district_notify_store, "path", rules_file)
    monkeypatch.setattr(fw, "DISTRICT_RULES_PATH", rules_file)

    dms_client = dms_wc.app.test_client()
    dms_resp = dms_client.get("/notifications")
    assert dms_resp.status_code == 200
    dms_html = dms_resp.get_data(as_text=True)
    assert "通知管理" in dms_html
    assert "全国收件人" in dms_html
    assert "业务数据同步与区域日报完成通知" in dms_html
    assert "▼" not in dms_html and "▾" not in dms_html

    # 停用 sync_completed 规则后，首页与 /api/status 立即同步为关闭且不冲突
    t_off = dms_client.post("/api/notifications/rules/district_sync_completed/toggle", json={"enabled": False})
    assert t_off.status_code == 200 and t_off.get_json()["rule"]["enabled"] is False
    st_off = dms_client.get("/api/status").get_json()
    assert st_off["notify_summary"]["sync_completed_enabled"] is False
    assert st_off["settings"]["notify_feishu"] is False
    dash_off = dms_client.get("/").get_data(as_text=True)
    assert "已在「通知管理」中停用" in dash_off

    # 保存报表周期（不传 notify_feishu）不会意外重新开启已停用的通知规则
    monkeypatch.setattr(dms_wc, "save_settings", lambda y, q, **kw: None)
    r_set = dms_client.post("/api/settings", json={"year": 2026, "quarter": 4})
    assert r_set.status_code == 200
    assert r_set.get_json()["notify_summary"]["sync_completed_enabled"] is False

    # 重新启用规则后，首页与 /api/status 立即同步为开启
    t_on = dms_client.post("/api/notifications/rules/district_sync_completed/toggle", json={"enabled": True})
    assert t_on.status_code == 200 and t_on.get_json()["rule"]["enabled"] is True
    st_on = dms_client.get("/api/status").get_json()
    assert st_on["notify_summary"]["sync_completed_enabled"] is True
    assert st_on["settings"]["notify_feishu"] is True

    # 只读 SSO 账号无权修改全国收件人或保存控制台设置
    monkeypatch.setattr(dms_wc, "_district_can_edit_notify", lambda: False)
    assert dms_client.post("/contacts/national/add", data={"name": "测试", "phone": "13800000000"}).status_code == 403
    assert dms_client.post("/contacts/national/delete", data={"name": "测试", "phone": "13800000000"}).status_code == 403
    assert dms_client.post("/api/national-recipients", json={"name": "测试", "phone": "13800000000"}).status_code == 403
    assert dms_client.post("/api/settings", json={"year": 2026, "quarter": 4}).status_code == 403
    contacts_ro = dms_client.get("/contacts").get_data(as_text=True)
    assert 'id="btn-add-national"' not in contacts_ro
    assert "<th>手机号</th>" not in contacts_ro
    assert 'href="/notifications"' in contacts_ro


def test_dms_pipeline_and_session_alert_follow_notify_rules(tmp_path, monkeypatch):
    import sys
    from pathlib import Path
    from mhero_auth.heroclaw import NotifyConfigStore

    scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import directory_sync as dsync
    import dms_auto_login as auto_login
    import feishu_webhook as fw

    store = NotifyConfigStore("district", tmp_path / "district_rules.json")
    monkeypatch.setattr(fw, "DISTRICT_RULES_PATH", store.path)
    monkeypatch.setattr(dsync, "load_national_recipients", lambda: [{"name": "全国负责人", "phone": "13800001111", "open_id": "ou_nat_1"}])

    sent_hooks = []
    sent_ims = []
    sent_todos = []
    monkeypatch.setattr(fw, "post_webhook", lambda payload, **kw: sent_hooks.append((payload, kw)) or {"ok": True})
    monkeypatch.setattr(fw, "notify_national_im", lambda result, **kw: sent_ims.append((result, kw)) or {"ok": True, "sent": ["全国负责人"]})
    monkeypatch.setattr(fw, "_dispatch_district_todos", lambda people, **kw: sent_todos.append((people, kw)) or {"created": len(people)})

    ok_result = {
        "status": "ok",
        "year": 2026,
        "quarter": 4,
        "startedAt": "2026-12-29 08:30:00",
        "finishedAt": "2026-12-29 08:32:00",
        "report": "",
        "crawl": {"status": "ok", "fileCount": 7},
        "error": "",
    }
    # 1) 默认启用 sync_completed：按规则渲染模板并推送群 + 全国收件人
    res_ok = fw.notify_pipeline_result(ok_result, store=store)
    assert res_ok["ok"] is True
    assert len(sent_hooks) == 1
    assert "已完成" in sent_hooks[0][0]["card"]["elements"][0]["text"]["content"]
    assert "爬取" not in sent_hooks[0][0]["card"]["elements"][0]["text"]["content"]
    assert len(sent_ims) == 1
    assert sent_ims[0][1]["include_national"] is True

    # 2) 停用 sync_completed：完成推送跳过，但 sync_failed 掉线告警仍正常受独立规则控制（含 Todo）
    store.set_enabled("district_sync_completed", False, actor="tester")
    sent_hooks.clear()
    sent_ims.clear()
    sent_todos.clear()
    res_skip = fw.notify_pipeline_result(ok_result, store=store)
    assert res_skip.get("skipped") == "disabled_by_notify_rule"
    assert not sent_hooks and not sent_ims

    alert_res = auto_login.send_alert("DMS 会话已失效，请重新登录")
    assert alert_res["ok"] is True
    assert len(sent_hooks) == 1
    assert "DMS 会话已失效" in sent_hooks[0][0]["card"]["elements"][0]["text"]["content"]
    assert len(sent_todos) == 1 and sent_todos[0][1]["rule_id"] == "district_sync_failed"

    # 3) 停用 sync_failed：掉线告警同步停用
    store.set_enabled("district_sync_failed", False, actor="tester")
    sent_hooks.clear()
    sent_todos.clear()
    alert_off = auto_login.send_alert("再次掉线")
    assert alert_off["result"].get("skipped") == "disabled_by_notify_rule"
    assert not sent_hooks and not sent_todos

    # 4) run_pipeline(skip_notify=None) 不受旧 crawl_settings.json["notify_feishu"]=False 干扰，统一由「通知管理」控制
    import run_pipeline as rp

    store.set_enabled("district_sync_completed", True, actor="tester")
    sent_hooks.clear()
    monkeypatch.setattr(rp, "PLUGIN_ROOT", tmp_path)
    monkeypatch.setattr(rp, "load_settings", lambda: {"year": 2026, "quarter": 4, "notify_feishu": False})
    monkeypatch.setattr(rp, "build_from_download", lambda d, o: o / "demo.xlsx")
    monkeypatch.delenv("MHERO_REPORT_ENGINE", raising=False)
    monkeypatch.delenv("MHERO_REPORTDB", raising=False)
    res_pipe = rp.run_pipeline(skip_crawl=True, skip_notify=None)
    assert res_pipe["status"] == "ok"
    assert len(sent_hooks) == 1, "默认调度应读取「通知管理」而非过期的 crawl_settings.notify_feishu"

    # 5) 显式 skip_notify=True 仅跳过本次，不修改「通知管理」持久化规则
    sent_hooks.clear()
    res_pipe_skip = rp.run_pipeline(skip_crawl=True, skip_notify=True)
    assert res_pipe_skip["status"] == "ok" and not sent_hooks
    assert fw.is_district_trigger_enabled("sync_completed", store=store) is True


def test_reportdb_exemption_notify_dispatches_all_reviewed_and_resolves_admin(tmp_path, monkeypatch):
    import re
    from fastapi.testclient import TestClient
    import mhero_auth.heroclaw as hc_mod
    from reportdb.auth import service as auth_svc
    from reportdb.db import connect
    from reportdb.webapp import create_app

    db = tmp_path / "rpt_notify.sqlite3"
    dispatched = []
    monkeypatch.setattr(hc_mod, "is_heroclaw_enabled", lambda: True)
    monkeypatch.setattr(
        hc_mod,
        "dispatch_rule_to_recipients",
        lambda store, rule, *, context, recipients, biz_key="", **kw: dispatched.append(
            {"rule_id": rule["id"], "context": context, "recipients": recipients, "biz_key": biz_key}
        ) or {"ok": True},
    )
    monkeypatch.setenv("REPORTDB_ADMIN_NOTIFY_PHONES", "值班管理员:13900009999")

    app = create_app(db)
    c = connect(db)
    now = "2026-12-29 10:00:00"
    with c:
        c.execute(
            "INSERT INTO users(username,display_name,password_hash,role,full_detail,disabled,auth_source,created_at,supervisor_name)"
            " VALUES (?,?,?,?,1,0,'local',?,'')",
            ("13800008888", "超级管理员", auth_svc.hash_password("Admin123456!"), "admin", now),
        )
        c.execute(
            "INSERT INTO users(username,display_name,password_hash,role,full_detail,disabled,auth_source,created_at,supervisor_name)"
            " VALUES (?,?,?,?,1,0,'local',?,'张督导')",
            ("13700007777", "张督导", auth_svc.hash_password("Sup12345678!"), "supervisor", now),
        )
        c.execute(
            "INSERT INTO stores(code,name,region,seq,active,supervisor,supervisor_phone) VALUES ('S1','武汉光谷店','华中',1,1,'张督导','13700007777')"
        )
        c.execute(
            "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,requested_by,requested_at,request_snapshot,status,kind)"
            " VALUES ('LDP91700000000001','LDP91700000000001','first_service','S1','武汉光谷店','华中','其他','理由1','13700007777',?,'2026-12-29','pending','exempt')",
            (now,),
        )
        c.execute(
            "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,requested_by,requested_at,request_snapshot,status,kind)"
            " VALUES ('LDP91700000000002','LDP91700000000002','first_service','S1','武汉光谷店','华中','其他','理由2','13700007777',?,'2026-12-29','pending','exempt')",
            (now,),
        )
    c.close()

    adm = TestClient(app)
    login(adm, "13800008888", "Admin123456!")
    tok_html = adm.get("/admin/exemptions").text
    m = re.search(r'name="csrf"\s+value="([^"]+)"', tok_html)
    assert m
    r_rev = adm.post(
        "/admin/exemptions/review",
        data={"action": "reject", "ids": ["1", "2"], "comment": "凭证不足", "csrf": m.group(1)},
        follow_redirects=False,
    )
    assert r_rev.status_code in (302, 303)
    assert len(dispatched) == 2, "批量审批应逐条触达全部申请"
    assert {d["biz_key"] for d in dispatched} == {"ex-1", "ex-2"}
    assert dispatched[0]["context"]["审批结果"] == "已驳回"
    assert dispatched[0]["context"]["审批意见"] == "凭证不足"
    roles_found = {(r["role"], r["phone"]) for r in dispatched[0]["recipients"]}
    assert ("admin", "13800008888") in roles_found
    assert ("admin", "13900009999") in roles_found
    assert ("applicant", "13700007777") in roles_found
    assert ("supervisor", "13700007777") in roles_found
    assert dispatched[0]["context"]["申请人"] == "张督导"

    # 页面展示全部解析为真实姓名，严禁直接暴露 11 位登录手机号
    for path_chk in ("/admin/exemptions?status=", "/admin/exemptions/1", "/account/password"):
        page_html = adm.get(path_chk).text
        assert "13800008888" not in page_html, (path_chk, "不应暴露管理员手机号")
        assert "13700007777" not in page_html, (path_chk, "不应暴露督导手机号")
        assert 'class="ant-page-header-sub"' not in page_html, path_chk
    assert "张督导" in adm.get("/admin/exemptions?status=").text
    assert "超级管理员" in adm.get("/admin/exemptions/1").text


def test_national_recipients_crud_and_no_phone_exposure(client, viewer, tmp_path, monkeypatch):
    import sys
    from pathlib import Path

    scripts_dir = str(Path(__file__).resolve().parent.parent / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import directory_sync as dsync
    import reportdb.recipients as rmod
    import scripts.web_console as dms_wc

    nat_file = tmp_path / "national_recipients.json"
    dir_file = tmp_path / "store_directory.json"
    dir_file.write_text(
        '{"stores":[{"code":"S01","name":"武汉光谷店","region":"华中","supervisor":{"name":"张督导","phone":"13700001111","open_id":"ou_sup_1"},"service_managers":[{"name":"李经理","phone":"13600002222","open_id":"ou_mgr_1"}]}]}',
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_NATIONAL_RECIPIENTS_PATH", str(nat_file))
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(dir_file))
    monkeypatch.setattr(dsync, "NATIONAL_PATH", nat_file)
    monkeypatch.setattr(rmod, "_default_resolve_phone_to_open_id", lambda ph: "ou_ext_1" if ph == "13900003333" else "")

    # 1) /report/ 全国收件人 CRUD + RBAC + 零手机号泄露（普通 user 不可访问通知收件人配置 -> 403）
    assert viewer.get("/api/national-recipients").status_code == 403
    assert viewer.post("/api/national-recipients", json={"name": "越权", "phone": "13900003333"}).status_code == 403

    r_add_dir = client.post("/api/national-recipients", json={"name": "张督导", "open_id": "ou_sup_1", "note": "华中"})
    assert r_add_dir.status_code == 200 and r_add_dir.json()["ok"] is True
    item1 = r_add_dir.json()["item"]
    assert item1["name"] == "张督导" and item1["feishu_matched"] is True and "phone" not in item1

    r_add_ext = client.post("/api/national-recipients", json={"name": "王运营", "phone": "13900003333", "note": "全国"})
    assert r_add_ext.status_code == 200
    item2 = r_add_ext.json()["item"]
    assert item2["name"] == "王运营" and item2["feishu_matched"] is True and "phone" not in item2

    # 编辑备注无需重填手机号
    r_edit = client.post("/api/national-recipients", json={"id": item2["id"], "name": "王运营", "note": "全国总控"})
    assert r_edit.status_code == 200 and r_edit.json()["item"]["note"] == "全国总控"

    # 停用后不参与活跃全国收件人投递
    r_tog = client.post(f"/api/national-recipients/{item2['id']}/toggle", json={"enabled": False})
    assert r_tog.status_code == 200 and r_tog.json()["item"]["enabled"] is False
    active = rmod.load_active_national_recipients(path=nat_file)
    assert [x["name"] for x in active] == ["张督导"]

    # GET 接口与渲染页面绝不暴露任何明文手机号
    cfg_resp = client.get("/api/national-recipients")
    assert cfg_resp.status_code == 200
    for secret_phone in ("13700001111", "13600002222", "13900003333"):
        assert secret_phone not in cfg_resp.text
        assert secret_phone not in client.get("/notifications").text

    # 2) /dms/ 共享同一份全国收件人数据与 CRUD + /dms/contacts 零手机号列
    dms_client = dms_wc.app.test_client()
    contacts_html = dms_client.get("/contacts").get_data(as_text=True)
    assert "张督导" in contacts_html and "李经理" in contacts_html
    assert "<th>手机号</th>" not in contacts_html
    for secret_phone in ("13700001111", "13600002222", "13900003333"):
        assert secret_phone not in contacts_html

    r_del = dms_client.post(f"/api/national-recipients/{item1['id']}/delete")
    assert r_del.status_code == 200 and len(r_del.get_json()["items"]) == 1

    r_del2 = client.delete(f"/api/national-recipients/{item2['id']}")
    assert r_del2.status_code == 200 and r_del2.json()["items"] == []


def test_exports(client):
    wb = load_workbook(io.BytesIO(client.get("/export/tables/all.xlsx").content))
    assert wb.sheetnames == ["总表", "区域指标", "直营店指标", "常备件备库率"]
    assert wb["直营店指标"]["A3"].value == "猛士汽车南宁江南用户中心"
    assert wb["直营店指标"]["D3"].number_format == "0.0%"
    one = load_workbook(io.BytesIO(client.get("/export/tables/spare-parts.xlsx").content))
    assert one.sheetnames == ["常备件备库率"] and one.active["F1"].value == 22806000


def test_ui_copy_has_no_internal_jargon(client):
    from pathlib import Path

    for path in ("/data/task", "/data/first-service", "/data/renewal"):
        html = client.get(path).text
        for bad in ("已脱敏：VIN", "已授权完整视图", "客户级字段已脱敏", "processor.py", "origin=backlog"):
            assert bad not in html, (path, bad)

    # 本地 /admin/users 已停用并 302 跳转黄页权限管理中心
    r_users = client.get("/admin/users", follow_redirects=False)
    assert r_users.status_code == 302 and r_users.headers["location"].endswith("/admin/accounts")

    account_html = client.get("/account/password").text
    for bad in ("VIN/姓名脱敏", "完整明细："):
        assert bad not in account_html, bad

    home_html = client.get("/").text
    assert "VIN / 姓名已脱敏" not in home_html and "/api/quality" not in home_html
    daily_html = client.get("/reports/daily").text
    assert "按权限脱敏" not in daily_html and "含明细 sheet" not in daily_html

    root = Path(__file__).resolve().parent.parent
    for rel in ("templates/dashboard.html", "templates/contacts.html", "templates/base.html",
                "templates/notifications.html", "app/static/index.html", "app/static/app.js"):
        txt = (root / rel).read_text(encoding="utf-8")
        for bad in ("浏览器会话", "内置模板", "${t.path}", "爬虫", "爬取", "▼", "▾", '#i-down"', '#i-up"', "nav-meta", "ant-page-header-sub"):
            assert bad not in txt, (rel, bad)
    for p in (root / "reportdb" / "templates").glob("*.html"):
        txt = p.read_text(encoding="utf-8")
        for bad in ("已脱敏：VIN", "已授权完整视图", "客户级字段已脱敏", "（{{ backend_name }}）",
                    "{{ u.auth_source }}", "▼", "▾", '#i-down"', '#i-up"', "ant-page-header-sub"):
            assert bad not in txt, (p.name, bad)
    weekly_tpl = (root / "reportdb" / "templates" / "weekly.html").read_text(encoding="utf-8")
    assert "details.weekly-audit > summary::-webkit-details-marker" in weekly_tpl
    assert "details.weekly-edit > summary::after" in weekly_tpl
    ex_tpl = (root / "reportdb" / "templates" / "admin_exemptions.html").read_text(encoding="utf-8")
    assert '<th class="nosort"><label class="ant-checkbox ds-check-inline"' in ex_tpl
    assert '选择 <input type="checkbox"' not in ex_tpl
