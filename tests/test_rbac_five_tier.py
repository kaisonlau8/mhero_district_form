"""五级 RBAC 权限隔离、黄页权限中心统一迁入与全站布局统一验收测试（#362）。

覆盖两大系统：
1. 区域报表（reportdb）：
   - 停用本地 /admin/users：GET /admin/users* 302 跳转黄页权限管理中心；POST /admin/users* 与导出返回 403；导航零残留。
   - 超级管理员（admin）：全读写、审批、配置与通知管理。
   - 只读管理员（readonly_admin）：全国报表/明细/审批/配置/通知只读，所有写接口 403，前端隐藏写按钮。
   - 督导（supervisor）：全国对标只读，仅本所辖区域（实时读取 permissions-policy.json）可提交豁免/剔除/周报原因，跨区提交返回 403，下拉仅列管辖区/店，无权访问管理与通知页（403）。
   - 门店（store）：按绑定 store_codes 严格行级隔离且全只读；未绑定时展示友好空态且零全国回退；访问非绑定门店 /stores/<code> 返回 403；/exemptions/mine 仅只读本店申请；禁写与禁访问通知/管理（403）。
   - 用户（user）：仅汇总报表（含 /stores 与 /stores/<code> 纯汇总无单车明细/申请），禁止访问明细/申请/通知/管理（403）。
2. DMS 数据同步控制台（scripts/web_console.py）：
   - 超级管理员全读写；只读管理员全局只读且所有同步/配置/浏览器/导入写接口返回 403 并隐藏操作按钮；
   - 督导/门店/用户默认模板无入口（403），即便单独开通也严禁写操作并阻断/隐藏 /notifications*（403）；
   - 布局统一：移除 980px 覆写，继承 1360px / 24px / 56px / .ds-nav。
"""
from __future__ import annotations

import io
import json
import re
import time
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

from mhero_auth.core import AuthConfig, Authenticator, Session
from mhero_auth import policy as mh_policy
from reportdb import exemptions as ex
from reportdb.auth import service
from reportdb.db import connect
from reportdb.webapp import create_app
from test_reportdb_exemptions import D1, D2, SNAP1, load as load_all_inds, vin_of


def _csrf(client: TestClient, path: str = "/") -> str:
    html = client.get(path).text
    m = re.search(r'name="csrf" value="([^"]+)"', html)
    return m.group(1) if m else ""


def _wb_text(resp) -> str:
    wb = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=True)
    parts: list[str] = []
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            for v in row:
                if v is not None:
                    parts.append(str(v))
    wb.close()
    return "\n".join(parts)


@pytest.fixture()
def rbac_env(tmp_path: Path, conn, monkeypatch):
    """构建带共享 permissions-policy.json 的五级角色测试环境。"""
    load_all_inds(conn, SNAP1)
    st_map = {
        r["name"]: (r["code"], r["region"])
        for r in conn.execute("SELECT code, name, region FROM stores")
    }
    code_d1, reg_d1 = st_map[D1]
    code_d2, reg_d2 = st_map[D2]
    assert reg_d1 and reg_d2 and reg_d1 != reg_d2, (reg_d1, reg_d2)

    policy_file = tmp_path / "permissions-policy.json"
    pol_doc = mh_policy.default_policy_doc()
    pol_doc["accounts"] = {
        "sup_s": {
            "regions": [reg_d1],
            "store_codes": [],
            "use_template_apps": True,
            "custom_apps": [],
        },
        "store_d1": {
            "regions": [],
            "store_codes": [code_d1],
            "use_template_apps": True,
            "custom_apps": [],
        },
        "store_empty": {
            "regions": [],
            "store_codes": [],
            "use_template_apps": True,
            "custom_apps": [],
        },
    }
    policy_file.write_text(json.dumps(pol_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setenv("MHERO_AUTH_POLICY_FILE", str(policy_file))
    monkeypatch.setenv("MHERO_AUTH_HUB_URL", "https://sso-after-sales.m-hero.com")

    # 预先给 D1 与 D2 各造一条待审批申请，验证 store 行级隔离
    admin_u = type("U", (), {"username": "gadmin", "role": "admin"})()
    ex.request_exemptions(
        conn,
        admin_u,
        "first_service",
        SNAP1,
        vins=[vin_of("first_service", "A1")],
        reason="D1测试申请",
    )
    ex.request_exemptions(
        conn,
        admin_u,
        "first_service",
        SNAP1,
        vins=[vin_of("first_service", "B1")],
        reason="D2测试申请",
    )

    db_path = tmp_path / "t.sqlite3"
    users_spec = {
        "gadmin": ("admin", "oidc", 1, "王超管"),
        "roadmin": ("readonly_admin", "oidc", 0, "李只读"),
        "sup_s": ("supervisor", "oidc", 0, "张督导"),
        "store_d1": ("store", "oidc", 0, "赵店长"),
        "store_empty": ("store", "oidc", 0, "未绑定店长"),
        "user1": ("user", "oidc", 0, "周用户"),
    }
    app = create_app(db_path)
    clients: dict[str, TestClient] = {}
    for uname, (role, src, ga, disp) in users_spec.items():
        uid = service.create_user(
            conn,
            uname,
            None,
            role=role,
            auth_source=src,
            display_name=disp,
            supervisor_name=disp if role == "supervisor" else "",
        )
        conn.execute("UPDATE users SET global_admin=? WHERE id=?", (ga, uid))
        conn.commit()
        tok, _ = service.create_session(conn, uid)
        c = TestClient(app)
        c.cookies.set("reportdb_session", tok)
        clients[uname] = c
    conn.close()
    return {
        "db": db_path,
        "policy_file": policy_file,
        "code_d1": code_d1,
        "code_d2": code_d2,
        "reg_d1": reg_d1,
        "reg_d2": reg_d2,
        "clients": clients,
    }


def test_admin_users_retired_redirect_and_write_403(rbac_env):
    gadmin = rbac_env["clients"]["gadmin"]
    sup = rbac_env["clients"]["sup_s"]

    # GET /admin/users 与子路径统一 302 到黄页权限管理中心
    for cli in (gadmin, sup):
        r1 = cli.get("/admin/users", follow_redirects=False)
        assert r1.status_code == 302
        assert r1.headers["location"] == "https://sso-after-sales.m-hero.com/admin/accounts"
        r2 = cli.get("/admin/users/1/stores", follow_redirects=False)
        assert r2.status_code == 302
        assert r2.headers["location"] == "https://sso-after-sales.m-hero.com/admin/accounts"

    # 本地用户管理写接口与导出全部 403
    tok = _csrf(gadmin)
    for method, url in (
        ("POST", "/admin/users/sync-sso"),
        ("POST", "/admin/users/create"),
        ("POST", "/admin/users/1/update"),
        ("POST", "/admin/users/1/password"),
        ("POST", "/admin/users/1/stores"),
        ("POST", "/admin/preview/1/start"),
        ("GET", "/export/admin/users.xlsx"),
        ("GET", "/export/admin/users/1/stores.xlsx"),
    ):
        resp = gadmin.request(method, url, data={"csrf": tok} if method == "POST" else None, follow_redirects=False)
        assert resp.status_code == 403, (method, url, resp.status_code)

    # 导航与首页无本地 /admin/users 与旧域名 oa-m-hero.41box.com
    home_html = gadmin.get("/").text
    assert 'href="/admin/users"' not in home_html
    assert "oa-m-hero.41box.com" not in home_html
    assert "https://sso-after-sales.m-hero.com/admin/accounts" in home_html
    assert "权限管理中心" in home_html


def test_admin_users_redirect_prefers_unified_gateway_over_legacy_hub_env(rbac_env, monkeypatch):
    """即便生产环境 MHERO_HUB_URL/MHERO_AUTH_HUB_URL 仍指向旧域名，经统一网关访问时仍固定跳统一网关权限中心。"""
    gadmin = rbac_env["clients"]["gadmin"]
    monkeypatch.setenv("MHERO_HUB_URL", "https://oa-m-hero.41box.com")
    monkeypatch.setenv("MHERO_AUTH_HUB_URL", "https://oa-m-hero.41box.com")

    # 1) X-Forwarded-Host 为统一网关时，302 与页面链接均强制指向 sso-after-sales.m-hero.com
    r_xfh = gadmin.get(
        "/admin/users",
        headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"},
        follow_redirects=False,
    )
    assert r_xfh.status_code == 302
    assert r_xfh.headers["location"] == "https://sso-after-sales.m-hero.com/admin/accounts"

    r_sub_xfh = gadmin.get(
        "/admin/users/1/stores",
        headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com:443, 127.0.0.1"},
        follow_redirects=False,
    )
    assert r_sub_xfh.status_code == 302
    assert r_sub_xfh.headers["location"] == "https://sso-after-sales.m-hero.com/admin/accounts"

    # 2) 直接 Host 为统一网关时同样固定指向 sso-after-sales.m-hero.com
    r_host = gadmin.get(
        "/admin/users",
        headers={"Host": "sso-after-sales.m-hero.com"},
        follow_redirects=False,
    )
    assert r_host.status_code == 302
    assert r_host.headers["location"] == "https://sso-after-sales.m-hero.com/admin/accounts"

    home_gw = gadmin.get("/", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"}).text
    assert "https://sso-after-sales.m-hero.com/admin/accounts" in home_gw
    assert "oa-m-hero.41box.com" not in home_gw

    # 3) 经旧域名访问时回退到 MHERO_HUB_URL
    r_legacy = gadmin.get(
        "/admin/users",
        headers={"Host": "report-m-hero.41box.com"},
        follow_redirects=False,
    )
    assert r_legacy.status_code == 302
    assert r_legacy.headers["location"] == "https://oa-m-hero.41box.com/admin/accounts"


def test_readonly_admin_global_read_zero_writes(rbac_env):
    ro = rbac_env["clients"]["roadmin"]
    code_d1 = rbac_env["code_d1"]

    for url in (
        "/",
        "/tables/summary",
        "/stores",
        f"/stores/{code_d1}",
        "/data/first-service",
        "/admin/exemptions",
        "/settings/spare-parts",
        "/settings/exclusion-rules",
        "/notifications",
        "/api/notifications/config",
        "/api/national-recipients",
    ):
        assert ro.get(url).status_code == 200, url

    # 前端隐藏写操作按钮与表单
    assert 'action="/admin/exemptions/review"' not in ro.get("/admin/exemptions").text
    assert 'action="/settings/spare-parts/upload"' not in ro.get("/settings/spare-parts").text
    assert 'action="/settings/exclusion-rules/add"' not in ro.get("/settings/exclusion-rules").text

    # 所有写接口返回 403
    tok = _csrf(ro)
    assert ro.post("/exemptions/request", data={"csrf": tok, "indicator": "first_service", "date": SNAP1}).status_code == 403
    assert ro.post("/exclusions/request", data={"csrf": tok, "date": SNAP1}).status_code == 403
    assert ro.post("/admin/exemptions/review", data={"csrf": tok, "action": "approve", "ids": 1}).status_code == 403
    assert ro.post("/settings/exclusion-rules/add", data={"csrf": tok, "dataset": "first-service", "column": "vin", "value": "X"}).status_code == 403
    assert ro.post("/reports/weekly/commentary", data={"csrf": tok, "week": "2026-01-05", "region": rbac_env["reg_d1"], "body": "x"}).status_code == 403
    assert ro.post("/api/notifications/rules", json={"name": "deny"}).status_code == 403
    assert ro.post("/api/national-recipients", json={"name": "deny", "phone": "13800001234"}).status_code == 403


def test_supervisor_region_scoped_writes_and_config_hidden(rbac_env):
    sup = rbac_env["clients"]["sup_s"]
    reg_d1, reg_d2 = rbac_env["reg_d1"], rbac_env["reg_d2"]

    # 全国可读对标
    data_j = sup.get("/api/data/first-service?size=50").json()
    stores_seen = {r["store_name"] for r in data_j["rows"]}
    assert {D1, D2}.issubset(stores_seen)

    # 顶栏展示区域徽章且隐藏管理/通知
    home_html = sup.get("/").text
    assert reg_d1 in home_html
    assert 'href="/notifications"' not in home_html
    assert 'href="/admin/exemptions"' not in home_html

    # 管理、设置与通知管理全部 403
    for blocked in (
        "/admin/exemptions",
        "/settings/spare-parts",
        "/settings/exclusion-rules",
        "/reports/weekly/import",
        "/notifications",
        "/notifications/heroclaw",
        "/api/notifications/config",
        "/api/national-recipients",
    ):
        assert sup.get(blocked).status_code == 403, blocked

    # 申请页下拉仅列出所辖区域与门店，不出现跨区/跨店选项
    ex_html = sup.get("/exemptions/new?indicator=second_service").text
    assert reg_d1 in ex_html and D1 in ex_html
    assert f"<option >{reg_d2}</option>" not in ex_html and f"<option>{reg_d2}</option>" not in ex_html
    assert f"<option >{D2}</option>" not in ex_html and f"<option>{D2}</option>" not in ex_html

    # 本区域（D1）提交成功
    c = connect(rbac_env["db"])
    try:
        rn_d1 = c.execute("SELECT row_no FROM second_service WHERE store_name=? AND done='否' LIMIT 1", (D1,)).fetchone()[0]
        rn_d2 = c.execute("SELECT row_no FROM second_service WHERE store_name=? AND done='否' LIMIT 1", (D2,)).fetchone()[0]
    finally:
        c.close()

    tok = _csrf(sup, "/exemptions/new?indicator=second_service")
    ok_r = sup.post(
        "/exemptions/request",
        data={"indicator": "second_service", "date": SNAP1, f"reason_{rn_d1}": "本区正当申请", "csrf": tok},
        follow_redirects=False,
    )
    assert ok_r.status_code == 303 and "msg=" in ok_r.headers["location"]

    # 跨区域（D2）提交修正结果与整车剔除均返回 403
    bad_ex = sup.post(
        "/exemptions/request",
        data={"indicator": "second_service", "date": SNAP1, f"reason_{rn_d2}": "跨区越权", "csrf": tok},
        follow_redirects=False,
    )
    assert bad_ex.status_code == 403

    bad_excl = sup.post(
        "/exclusions/request",
        data={"date": SNAP1, f"xreason_{vin_of('second_service', 'B1')}": "跨区整车剔除", "csrf": tok},
        follow_redirects=False,
    )
    assert bad_excl.status_code == 403

    # 周报原因：仅允许本区域，跨区域 403
    w_tok = _csrf(sup, "/reports/weekly")
    assert sup.post(
        "/reports/weekly/commentary",
        data={"week": "2026-01-05", "region": reg_d2, "body": "越权填写", "csrf": w_tok},
        follow_redirects=False,
    ).status_code == 403
    ok_w = sup.post(
        "/reports/weekly/commentary",
        data={"week": "2026-01-05", "region": reg_d1, "body": "本区原因说明", "csrf": w_tok},
        follow_redirects=False,
    )
    assert ok_w.status_code == 303


def test_store_row_level_isolation_and_unbound_empty_state(rbac_env):
    st_d1 = rbac_env["clients"]["store_d1"]
    st_empty = rbac_env["clients"]["store_empty"]
    code_d1, code_d2 = rbac_env["code_d1"], rbac_env["code_d2"]

    # ---- 已绑定 D1 的门店账号 ----
    home_html = st_d1.get("/").text
    assert D1 in home_html
    assert D2 not in home_html
    assert "全国" not in home_html.split("<table")[1].split("</table>")[0]
    assert 'href="/exemptions/mine"' in home_html
    assert 'href="/notifications"' not in home_html
    assert 'href="/admin/exemptions"' not in home_html
    assert 'href="/exemptions/new"' not in home_html

    # 门店列表与 API 仅返回 D1
    stores_api = st_d1.get("/api/stores").json()
    assert [s["code"] for s in stores_api] == [code_d1]
    assert D1 in st_d1.get("/stores").text and D2 not in st_d1.get("/stores").text

    # 单店详情：本店 200，非绑定门店 403
    assert st_d1.get(f"/stores/{code_d1}").status_code == 200
    assert st_d1.get(f"/export/stores/{code_d1}.xlsx").status_code == 200
    assert st_d1.get(f"/stores/{code_d2}").status_code == 403
    assert st_d1.get(f"/export/stores/{code_d2}.xlsx").status_code == 403

    # 明细数据 API / 页面 / 导出严格按 D1 过滤（传 ?store=D2 也不能越权）
    j_all = st_d1.get("/api/data/first-service?size=50").json()
    assert j_all["total"] >= 1
    assert all(r["store_name"] == D1 for r in j_all["rows"])
    j_cross = st_d1.get(f"/api/data/first-service?store={D2}&size=50").json()
    assert j_cross["total"] == 0

    # 导出 Excel 仅含 D1，不含 D2
    for exp_url in (
        f"/export/home.xlsx?date={SNAP1}",
        f"/export/stores.xlsx?date={SNAP1}",
        f"/export/data/first-service.xlsx?date={SNAP1}",
        f"/export/daily-report.xlsx?date={SNAP1}",
        f"/export/daily-report.xlsx?date={SNAP1}&detail=1",
        "/export/exemptions/mine.xlsx",
    ):
        resp = st_d1.get(exp_url)
        assert resp.status_code == 200, exp_url
        txt = _wb_text(resp)
        assert D2 not in txt, (exp_url, txt[:300])

    # /exemptions/mine 只读查看本店申请，不含 D2 申请且无提交/撤回按钮
    mine_html = st_d1.get("/exemptions/mine").text
    assert "D1测试申请" in mine_html
    assert "D2测试申请" not in mine_html
    assert '/withdraw"' not in mine_html and 'href="/exemptions/new"' not in mine_html

    # 写接口、申请提交页、管理与通知全部 403
    tok = _csrf(st_d1)
    for blocked in (
        "/exemptions/new",
        "/exclusions/new",
        "/admin/exemptions",
        "/settings/spare-parts",
        "/settings/exclusion-rules",
        "/api/quality",
        "/export/quality.xlsx",
        "/notifications",
        "/api/notifications/config",
        "/api/national-recipients",
    ):
        assert st_d1.get(blocked).status_code == 403, blocked
    assert st_d1.post("/exemptions/1/withdraw", data={"csrf": tok}).status_code == 403
    assert st_d1.post("/exemptions/request", data={"csrf": tok, "indicator": "first_service", "date": SNAP1}).status_code == 403

    # ---- 未绑定门店（store_codes=[]）：友好空态，绝不回退全国数据 ----
    empty_home = st_empty.get("/").text
    assert "当前账号尚未绑定门店" in empty_home
    assert D1 not in empty_home and D2 not in empty_home
    assert st_empty.get("/api/stores").json() == []
    assert st_empty.get("/api/data/first-service").json()["total"] == 0
    assert st_empty.get(f"/stores/{code_d1}").status_code == 403
    assert "当前账号尚未绑定门店" in st_empty.get("/stores").text
    assert "当前账号尚未绑定门店" in st_empty.get("/data/first-service").text
    assert "当前账号尚未绑定门店" in st_empty.get("/exemptions/mine").text


def test_user_summary_only_and_zero_details(rbac_env):
    u = rbac_env["clients"]["user1"]
    code_d1 = rbac_env["code_d1"]

    # 允许查看全国/区域/门店汇总与日报周报
    for ok_url in (
        "/",
        "/tables/summary",
        "/tables/region-indicators",
        "/tables/direct-stores",
        "/tables/spare-parts",
        "/stores",
        f"/stores/{code_d1}",
        "/reports/daily",
        "/reports/weekly",
        f"/export/home.xlsx?date={SNAP1}",
        f"/export/stores.xlsx?date={SNAP1}",
        f"/export/daily-report.xlsx?date={SNAP1}",
    ):
        assert u.get(ok_url).status_code == 200, ok_url

    # 单店页面仅汇总，不含车辆下钻、不含本店申请表、不含单店明细导出
    sd_html = u.get(f"/stores/{code_d1}").text
    assert D1 in sd_html
    assert "查看车辆明细" not in sd_html
    assert "本店的修正 / 剔除申请" not in sd_html
    assert f"/export/stores/{code_d1}.xlsx" not in sd_html

    # 导航：有门店指标，隐藏明细数据、督导申请、管理与通知管理
    nav_html = u.get("/").text
    assert 'href="/stores' in nav_html
    assert "明细数据" not in nav_html
    assert "督导申请" not in nav_html
    assert 'href="/notifications"' not in nav_html
    assert 'href="/admin/exemptions"' not in nav_html

    # 所有明细、申请、单店明细导出、含明细日报、管理与通知全部 403
    for blocked in (
        "/data/first-service",
        "/api/data/first-service",
        f"/export/data/first-service.xlsx?date={SNAP1}",
        "/exemptions/new",
        "/exemptions/mine",
        "/exclusions/new",
        f"/export/stores/{code_d1}.xlsx",
        f"/export/daily-report.xlsx?date={SNAP1}&detail=1",
        "/admin/exemptions",
        "/settings/spare-parts",
        "/settings/exclusion-rules",
        "/api/quality",
        "/export/quality.xlsx",
        "/notifications",
        "/api/notifications/config",
        "/api/national-recipients",
    ):
        assert u.get(blocked).status_code == 403, blocked


def test_dms_console_five_tier_rbac_and_layout_unification(tmp_path: Path, monkeypatch):
    import sys

    root = Path(__file__).resolve().parent.parent
    if str(root / "scripts") not in sys.path:
        sys.path.insert(0, str(root / "scripts"))
    import web_console

    # 布局统一校验：移除 980px 覆写，使用 .ds-nav 继承 1360px / 24px / 56px
    base_tpl = (root / "templates" / "base.html").read_text(encoding="utf-8")
    assert "980px" not in base_tpl
    assert 'class="menu ds-nav"' in base_tpl

    pol_path = tmp_path / "permissions-policy.json"
    pol_doc = mh_policy.default_policy_doc()
    pol_doc["accounts"] = {
        "sup_custom": {"regions": ["华东区"], "store_codes": [], "use_template_apps": False, "custom_apps": ["district"]},
        "store_custom": {"regions": [], "store_codes": ["MSCHUB002"], "use_template_apps": False, "custom_apps": ["district"]},
        "user_custom": {"regions": [], "store_codes": [], "use_template_apps": False, "custom_apps": ["district"]},
    }
    pol_path.write_text(json.dumps(pol_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    secret = "s" * 40
    live_auth = web_console.app.extensions["mhero_auth"]
    new_cfg = AuthConfig(
        app_name="district",
        mode="on",
        issuer="https://sso.example.test",
        client_id="cid",
        client_secret="csec",
        base_url="https://dms.example.test",
        session_secret=secret,
        cookie_name="mh_district",
        require_app=True,
        policy_file=str(pol_path),
        public_get_paths=list(live_auth.cfg.public_get_paths),
        admin_paths=list(live_auth.cfg.admin_paths),
        user_get_paths=list(live_auth.cfg.user_get_paths),
        write_role="admin",
    )
    monkeypatch.setattr(live_auth, "cfg", new_cfg)
    monkeypatch.setattr(web_console, "_browser_ok", lambda: (True, {"pid": 1, "port": 9222, "startedAt": "2026-12-30T08:00:00"}))
    monkeypatch.setattr(web_console, "_get_keepalive_info", lambda _b=None: {
        "running": True, "interval": 300, "started_at_epoch": 0, "last_action_at_epoch": 0,
        "next_refresh_at_epoch": 0, "seconds_left": 0, "last_result": "ok", "cycle": 1,
        "session_hint": "", "need_login": False, "session_monitor": {},
    })

    def _client_for(uname: str, role: str, *, ga: bool = False, gr: bool = False):
        c = web_console.app.test_client()
        now = time.time()
        payload = {
            "app": "district",
            "sub": uname,
            "name": uname,
            "dn": uname,
            "em": "",
            "role": role,
            "exp": now + 3600,
            "iat": now,
            "ap": ["district"],
            "ga": ga,
            "gr": gr,
        }
        tok = Authenticator(new_cfg)._sign(payload)
        c.set_cookie(new_cfg.cookie_name, tok)
        return c

    hdrs = {"Origin": "https://dms.example.test"}

    # 1) 默认模板下 supervisor / store / user 无 DMS 入口（403）
    for uname, role in (("sup_default", "supervisor"), ("store_default", "store"), ("user_default", "user")):
        c = _client_for(uname, role)
        assert c.get("/").status_code == 403, (uname, role)

    # 2) readonly_admin：页面与通知管理只读 200，所有写接口 403，前端隐藏写按钮
    ro = _client_for("ro_admin", "readonly_admin", gr=True)
    dash_ro = ro.get("/")
    assert dash_ro.status_code == 200
    dash_html = dash_ro.get_data(as_text=True)
    assert 'href="/notifications"' in dash_html
    assert 'id="btn-sync-all"' not in dash_html
    assert 'id="btn-save"' not in dash_html
    assert 'id="btn-run"' not in dash_html
    assert 'id="btn-browser-launch"' not in dash_html
    assert 'id="btn-open-owner-import"' not in dash_html
    assert ro.get("/notifications").status_code == 200
    assert ro.get("/api/notifications/config").status_code == 200
    for ep, body in (
        ("/api/v1/sync", {"dataset": "all"}),
        ("/api/settings", {"year": 2026, "quarter": 4}),
        ("/api/pipeline/run", {"year": 2026, "quarter": 4}),
        ("/api/browser/launch", {"browser": "chrome"}),
        ("/api/browser/disconnect", {}),
        ("/api/template", {}),
        ("/api/notifications/rules", {"name": "deny"}),
        ("/api/national-recipients", {"name": "deny", "phone": "13800001234"}),
    ):
        assert ro.post(ep, json=body, headers=hdrs).status_code == 403, ep

    # 3) 即便通过 custom_apps 单独授权 district，supervisor / store / user 依然零写且阻断/隐藏 /notifications*
    for uname, role in (("sup_custom", "supervisor"), ("store_custom", "store"), ("user_custom", "user")):
        c = _client_for(uname, role)
        r_home = c.get("/")
        assert r_home.status_code == 200, (uname, role)
        html = r_home.get_data(as_text=True)
        assert 'href="/notifications"' not in html
        assert 'id="btn-sync-all"' not in html
        assert c.get("/notifications").status_code == 403
        assert c.get("/api/notifications/config").status_code == 403
        assert c.get("/api/national-recipients").status_code == 403
        assert c.post("/api/v1/sync", json={"dataset": "all"}, headers=hdrs).status_code == 403
        assert c.post("/api/settings", json={"year": 2026, "quarter": 4}, headers=hdrs).status_code == 403

    # 4) admin 全可见：已全面取消手动同步 UI 按钮，保留周期配置、本地导入与通知管理入口
    adm = _client_for("boss", "admin", ga=True)
    adm_html = adm.get("/").get_data(as_text=True)
    assert 'id="btn-sync-all"' not in adm_html
    assert 'id="btn-run"' not in adm_html
    assert 'id="btn-skip"' not in adm_html
    assert "立即同步" not in adm_html
    assert 'id="btn-save"' in adm_html
    assert 'id="btn-open-owner-import"' in adm_html
    assert 'href="/notifications"' in adm_html
    assert adm.get("/notifications").status_code == 200
