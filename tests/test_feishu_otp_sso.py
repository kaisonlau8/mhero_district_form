"""飞书验证码统一 SSO（mh_sso 共享 Cookie / 一次性 ticket / 统一退出 / 实时策略热重载）验收测试（#395）。"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from mhero_auth import (
    SSO_COOKIE_DEFAULT,
    mint_sso_ticket,
    policy as mh_policy,
    sign_sso_token,
)
from reportdb.auth import service
from reportdb.db import connect
from reportdb.webapp import create_app
from test_reportdb_exemptions import D1, D2, SNAP1, load as load_all_inds

SSO_SECRET = "test-shared-feishu-otp-sso-secret-32chars+"


def _make_sso_payload(
    name: str,
    *,
    dn: str = "",
    role: str = "supervisor",
    ga: bool = False,
    gr: bool = False,
    apps: list[str] | None = None,
    iat: float | None = None,
    exp: float | None = None,
    nxt: str = "",
    npw: bool = False,
) -> dict:
    now = time.time()
    p = {
        "sub": name,
        "name": name,
        "dn": dn or name,
        "em": "",
        "role": role,
        "ga": ga,
        "gr": gr,
        "ap": list(apps if apps is not None else ["report", "hub"]),
        "iat": now if iat is None else iat,
        "exp": (now + 3600) if exp is None else exp,
        "rv": 0.0,
    }
    if nxt:
        p["next"] = nxt
    if npw:
        p["npw"] = True
    return p


@pytest.fixture()
def otp_env(tmp_path: Path, conn, monkeypatch):
    load_all_inds(conn, SNAP1)
    st_map = {
        r["name"]: (r["code"], r["region"])
        for r in conn.execute("SELECT code, name, region FROM stores")
    }
    code_d1, reg_d1 = st_map[D1]
    code_d2, reg_d2 = st_map[D2]
    conn.close()

    pol_file = tmp_path / "permissions-policy.json"
    doc = mh_policy.default_policy_doc()
    doc["accounts"] = {
        "13800001001": {
            "regions": [reg_d1],
            "store_codes": [],
            "use_template_apps": True,
            "custom_apps": [],
        },
        "13800001002": {
            "regions": [],
            "store_codes": [code_d1],
            "use_template_apps": True,
            "custom_apps": [],
        },
        "13800001003": {
            "regions": [],
            "store_codes": [],
            "use_template_apps": False,
            "custom_apps": ["contacts"],  # 无 report 权限
        },
    }
    pol_file.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    revoke_file = tmp_path / "revocations.json"

    monkeypatch.setenv("MHERO_AUTH_LOGIN_MODE", "feishu_otp")
    monkeypatch.setenv("MHERO_AUTH_SSO_SECRET", SSO_SECRET)
    monkeypatch.setenv("MHERO_AUTH_POLICY_FILE", str(pol_file))
    monkeypatch.setenv("MHERO_AUTH_REVOKE_FILE", str(revoke_file))
    monkeypatch.setenv("MHERO_HUB_URL", "https://oa-m-hero.41box.com")
    monkeypatch.setenv("MHERO_AUTH_HUB_URL", "https://oa-m-hero.41box.com")

    db_path = tmp_path / "t.sqlite3"
    app = create_app(db_path)
    return {
        "app": app,
        "db": db_path,
        "policy_file": pol_file,
        "revoke_file": revoke_file,
        "code_d1": code_d1,
        "code_d2": code_d2,
        "reg_d1": reg_d1,
        "reg_d2": reg_d2,
    }


def test_mh_sso_zero_redirect_entry_auto_provision_policy_and_csrf(otp_env):
    """携带有效 mh_sso Cookie 时零跳转直入区域报表，自动维护 users 映射，实时读取策略并支持表单 CSRF 写入。"""
    app = otp_env["app"]
    db = otp_env["db"]
    reg_d1 = otp_env["reg_d1"]

    c = TestClient(app)
    tok = sign_sso_token(SSO_SECRET, _make_sso_payload("13800001001", dn="张督导", role="supervisor"))
    c.cookies.set(SSO_COOKIE_DEFAULT, tok)

    # 1) 零跳转直入首页，自动在本地 users 建映射且无旧改密链接、账号设置指向统一网关 /account
    gw_hdr = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}
    r = c.get("/", headers=gw_hdr, follow_redirects=False)
    assert r.status_code == 200
    assert "张督导" in r.text and reg_d1 in r.text
    assert "/account/password" not in r.text
    assert 'id="sso-account-link" href="https://sso-after-sales.m-hero.com/account"' in r.text

    con = connect(db)
    try:
        u = service.get_user(con, "13800001001")
        assert u is not None and u["auth_source"] == "oidc" and u["display_name"] == "张督导"
        rn_d1 = con.execute("SELECT row_no FROM second_service WHERE store_name=? AND done='否' LIMIT 1", (D1,)).fetchone()[0]
    finally:
        con.close()

    # 2) mh_sso 派生 CSRF 支持 POST 提交本区域豁免申请，伪造 CSRF 仍 403
    ex_html = c.get("/exemptions/new?indicator=second_service", headers=gw_hdr).text
    csrf = re.search(r'name="csrf" value="([^"]+)"', ex_html).group(1)
    assert c.post(
        "/exemptions/request",
        data={"indicator": "second_service", "date": SNAP1, f"reason_{rn_d1}": "bad", "csrf": "wrong"},
        follow_redirects=False,
    ).status_code == 403
    ok_post = c.post(
        "/exemptions/request",
        data={"indicator": "second_service", "date": SNAP1, f"reason_{rn_d1}": "mh_sso直连提交", "csrf": csrf},
        follow_redirects=False,
    )
    assert ok_post.status_code == 303 and "msg=" in ok_post.headers["location"]

    # 3) 门店账号携带 mh_sso 直接受 store_codes 行级隔离约束
    c_store = TestClient(app)
    c_store.cookies.set(SSO_COOKIE_DEFAULT, sign_sso_token(SSO_SECRET, _make_sso_payload("13800001002", dn="赵店长", role="store")))
    assert c_store.get(f"/stores/{otp_env['code_d1']}", follow_redirects=False).status_code == 200
    assert c_store.get(f"/stores/{otp_env['code_d2']}", follow_redirects=False).status_code == 403

    # 4) 无 report 权限的账号返回友好 403 页（浏览器）与 403 JSON（API）
    c_noapp = TestClient(app)
    c_noapp.cookies.set(SSO_COOKIE_DEFAULT, sign_sso_token(SSO_SECRET, _make_sso_payload("13800001003", dn="无权限用户", role="user", apps=["contacts"])))
    r_403 = c_noapp.get("/", headers=gw_hdr, follow_redirects=False)
    assert r_403.status_code == 403 and "text/html" in r_403.headers["content-type"]
    assert "返回黄页" in r_403.text and "https://sso-after-sales.m-hero.com/" in r_403.text
    assert c_noapp.get("/api/tables").status_code == 403

    # 5) 黄页在 policy.json 中升级 global_role 后无需重签 mh_sso 即可实时生效
    c_up = TestClient(app)
    c_up.cookies.set(SSO_COOKIE_DEFAULT, sign_sso_token(SSO_SECRET, _make_sso_payload("13800001009", dn="升级用户", role="user")))
    assert c_up.get("/data/first-service").status_code == 403
    doc = json.loads(otp_env["policy_file"].read_text(encoding="utf-8"))
    doc["accounts"]["13800001009"] = {
        "regions": [reg_d1],
        "store_codes": [],
        "use_template_apps": True,
        "custom_apps": [],
        "global_role": "supervisor",
    }
    otp_env["policy_file"].write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    assert c_up.get("/data/first-service").status_code == 200


def test_mh_sso_expired_revoked_and_disabled_rejected_and_cleared(otp_env):
    app = otp_env["app"]
    db = otp_env["db"]
    gw_hdr = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}

    # 1) 过期 mh_sso 被拒绝并清理 mh_sso Cookie，跳转统一登录页
    c_exp = TestClient(app)
    exp_tok = sign_sso_token(SSO_SECRET, _make_sso_payload("13800001001", dn="张督导", exp=time.time() - 10))
    c_exp.cookies.set(SSO_COOKIE_DEFAULT, exp_tok)
    r = c_exp.get("/tables/summary", headers=gw_hdr, follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "https://sso-after-sales.m-hero.com/_auth/login?next=%2Freport%2Ftables%2Fsummary"
    sc = " ; ".join(r.headers.get_list("set-cookie"))
    assert f"{SSO_COOKIE_DEFAULT}=" in sc and "Max-Age=0" in sc

    # 2) MHERO_AUTH_REVOKE_FILE 强制下线拦截并清理 Cookie
    now = time.time()
    c_rev = TestClient(app)
    c_rev.cookies.set(SSO_COOKIE_DEFAULT, sign_sso_token(SSO_SECRET, _make_sso_payload("13800001001", dn="张督导", iat=now - 60)))
    assert c_rev.get("/tables/summary", headers=gw_hdr).status_code == 200
    otp_env["revoke_file"].write_text(json.dumps({"13800001001": now}), encoding="utf-8")
    r_rev = c_rev.get("/tables/summary", headers=gw_hdr, follow_redirects=False)
    assert r_rev.status_code == 302
    assert r_rev.headers["location"].startswith("https://sso-after-sales.m-hero.com/_auth/login?next=")
    assert "Max-Age=0" in " ; ".join(r_rev.headers.get_list("set-cookie"))
    r_api = c_rev.get("/api/tables", headers=gw_hdr)
    assert r_api.status_code == 401 and "Max-Age=0" in " ; ".join(r_api.headers.get_list("set-cookie"))

    # 3) 停用账号拦截 403 并清理 Cookie
    otp_env["revoke_file"].write_text("{}", encoding="utf-8")
    con = connect(db)
    with con:
        con.execute("UPDATE users SET disabled=1 WHERE username='13800001001'")
    con.close()
    c_dis = TestClient(app)
    c_dis.cookies.set(SSO_COOKIE_DEFAULT, sign_sso_token(SSO_SECRET, _make_sso_payload("13800001001", dn="张督导")))
    r_dis = c_dis.get("/", headers=gw_hdr, follow_redirects=False)
    assert r_dis.status_code == 403
    assert "Max-Age=0" in " ; ".join(r_dis.headers.get_list("set-cookie"))


def test_unauth_redirects_and_legacy_domain_ticket_callback(otp_env):
    app = otp_env["app"]
    anon = TestClient(app)

    # 1) 统一网关未登录：受保护页、/login、/auth/oidc/login 均跳统一网关 /_auth/login?next=/report/...，绝不跳 Casdoor
    gw_hdr = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}
    r1 = anon.get("/stores/S001?date=2026-01-01", headers=gw_hdr, follow_redirects=False)
    assert r1.status_code == 302
    assert r1.headers["location"] == (
        "https://sso-after-sales.m-hero.com/_auth/login?next="
        + quote("/report/stores/S001?date=2026-01-01", safe="")
    )
    assert "oauth/authorize" not in r1.headers["location"]

    r_login = anon.get("/login?next=/tables/summary", headers=gw_hdr, follow_redirects=False)
    assert r_login.status_code == 302
    assert r_login.headers["location"] == "https://sso-after-sales.m-hero.com/_auth/login?next=%2Freport%2Ftables%2Fsummary"

    r_oidc = anon.get("/auth/oidc/login?next=/", headers=gw_hdr, follow_redirects=False)
    assert r_oidc.status_code == 302
    assert r_oidc.headers["location"] == "https://sso-after-sales.m-hero.com/_auth/login?next=%2Freport%2F"

    # 2) 旧独立域名未登录：跳转 <hub_base>/_auth/login?next=<full_url>
    old_hdr = {"Host": "m-hero-report.41box.com", "X-Forwarded-Proto": "https"}
    r_old = anon.get("/tables/summary?date=2026-01-01", headers=old_hdr, follow_redirects=False)
    assert r_old.status_code == 302
    assert r_old.headers["location"] == (
        "https://oa-m-hero.41box.com/_auth/login?next="
        + quote("https://m-hero-report.41box.com/tables/summary?date=2026-01-01", safe="")
    )

    # 3) 旧域名 /_auth/callback?ticket=... 一次性换签 reportdb_session 并跳回目标页
    c_tkt = TestClient(app, base_url="https://m-hero-report.41box.com")
    tkt = mint_sso_ticket(
        SSO_SECRET,
        _make_sso_payload("13800001001", dn="张督导", role="supervisor", nxt="/tables/summary?date=2026-01-01"),
        ttl=60,
    )
    r_cb = c_tkt.get(f"/_auth/callback?ticket={quote(tkt, safe='')}", headers=old_hdr, follow_redirects=False)
    assert r_cb.status_code == 303
    assert r_cb.headers["location"] == "/tables/summary?date=2026-01-01"
    assert "reportdb_session=" in " ; ".join(r_cb.headers.get_list("set-cookie"))
    assert c_tkt.get("/tables/summary", headers=old_hdr, follow_redirects=False).status_code == 200

    # 重放同一 ticket 必须 401
    assert anon.get(f"/_auth/callback?ticket={quote(tkt, safe='')}", headers=old_hdr, follow_redirects=False).status_code == 401

    # /auth/oidc/callback?ticket=... 同样兼容
    c_tkt2 = TestClient(app, base_url="https://m-hero-report.41box.com")
    tkt2 = mint_sso_ticket(
        SSO_SECRET,
        _make_sso_payload("13800001001", dn="张督导", role="supervisor", nxt="/stores"),
        ttl=60,
    )
    r_cb2 = c_tkt2.get(f"/auth/oidc/callback?ticket={quote(tkt2, safe='')}", headers=old_hdr, follow_redirects=False)
    assert r_cb2.status_code == 303 and r_cb2.headers["location"] == "/stores"
    assert c_tkt2.get("/stores", headers=old_hdr, follow_redirects=False).status_code == 200


def test_feishu_otp_logout_clears_sso_and_redirects_to_hub_logout(otp_env):
    app = otp_env["app"]
    gw_hdr = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}
    old_hdr = {"Host": "m-hero-report.41box.com", "X-Forwarded-Proto": "https"}

    c = TestClient(app)
    c.cookies.set(SSO_COOKIE_DEFAULT, sign_sso_token(SSO_SECRET, _make_sso_payload("13800001001", dn="张督导")))
    home_html = c.get("/", headers=gw_hdr).text
    csrf = re.search(r'name="csrf" value="([^"]+)"', home_html).group(1)

    # /account/password 在飞书验证码模式下重定向黄页 /account 且禁止 POST 改密
    r_acc = c.get("/account/password", headers=gw_hdr, follow_redirects=False)
    assert r_acc.status_code == 302 and r_acc.headers["location"] == "https://sso-after-sales.m-hero.com/account"
    assert c.post("/account/password", data={"csrf": csrf, "old": "a", "new": "b", "new2": "b"}, headers=gw_hdr).status_code == 403

    # POST /logout 清理 reportdb_session + mh_sso 并跳统一网关 /_auth/logout
    r_out = c.post("/logout", data={"csrf": csrf}, headers=gw_hdr, follow_redirects=False)
    assert r_out.status_code == 303
    assert r_out.headers["location"] == "https://sso-after-sales.m-hero.com/_auth/logout"
    sc = " ; ".join(r_out.headers.get_list("set-cookie"))
    assert "reportdb_session=" in sc and f"{SSO_COOKIE_DEFAULT}=" in sc and "Max-Age=0" in sc

    # GET /auth/oidc/logout 与 GET /_auth/logout 在旧域名下跳 <hub_base>/_auth/logout 且不跳 Casdoor
    for path in ("/auth/oidc/logout", "/_auth/logout"):
        r_lo = c.get(path, headers=old_hdr, follow_redirects=False)
        assert r_lo.status_code == 303
        assert r_lo.headers["location"] == "https://oa-m-hero.41box.com/_auth/logout"
        sc_lo = " ; ".join(r_lo.headers.get_list("set-cookie"))
        assert f"{SSO_COOKIE_DEFAULT}=" in sc_lo and "Max-Age=0" in sc_lo


def test_mh_sso_npw_forces_password_setup_redirect_and_api_403(otp_env):
    """未完成首次设密的 mh_sso（npw=True）：浏览器请求 302 拦截至 /_auth/set-password，API 返回 403 password_setup_required。"""
    app = otp_env["app"]
    gw_hdr = {"X-Forwarded-Host": "sso-after-sales.m-hero.com"}
    old_hdr = {"Host": "m-hero-report.41box.com", "X-Forwarded-Proto": "https"}

    c = TestClient(app)
    c.cookies.set(SSO_COOKIE_DEFAULT, sign_sso_token(SSO_SECRET, _make_sso_payload("13800001001", dn="新用户", npw=True)))

    # 1) 统一网关页面访问 -> 302 至 https://sso-after-sales.m-hero.com/_auth/set-password?next=/report<path>
    r_home = c.get("/", headers=gw_hdr, follow_redirects=False)
    assert r_home.status_code == 302
    assert r_home.headers["location"] == "https://sso-after-sales.m-hero.com/_auth/set-password?next=%2Freport%2F"

    r_sub = c.get("/tables/summary?date=2026-01-01", headers=gw_hdr, follow_redirects=False)
    assert r_sub.status_code == 302
    assert r_sub.headers["location"] == (
        "https://sso-after-sales.m-hero.com/_auth/set-password?next="
        + quote("/report/tables/summary?date=2026-01-01", safe="")
    )

    # 2) 旧独立域名页面访问 -> 302 至 <hub_base>/_auth/set-password?next=<full_url>
    r_old = c.get("/tables/summary", headers=old_hdr, follow_redirects=False)
    assert r_old.status_code == 302
    assert r_old.headers["location"] == (
        "https://oa-m-hero.41box.com/_auth/set-password?next="
        + quote("https://m-hero-report.41box.com/tables/summary", safe="")
    )

    # 3) API 与导出请求 -> 403 {"error": "password_setup_required", "redirect": ...}
    r_api = c.get("/api/tables", headers=gw_hdr, follow_redirects=False)
    assert r_api.status_code == 403
    body = r_api.json()
    assert body["error"] == "password_setup_required"
    assert body["redirect"] == "https://sso-after-sales.m-hero.com/_auth/set-password?next=%2Freport%2Fapi%2Ftables"

    # 4) 含 npw=True 的旧域 ticket 回调同样拦截至 /_auth/set-password，不签发 reportdb_session
    tkt = mint_sso_ticket(
        SSO_SECRET,
        _make_sso_payload("13800001001", dn="新用户", nxt="/tables/summary", npw=True),
        ttl=60,
    )
    c_tkt = TestClient(app, base_url="https://m-hero-report.41box.com")
    r_tkt = c_tkt.get(f"/_auth/callback?ticket={quote(tkt, safe='')}", headers=old_hdr, follow_redirects=False)
    assert r_tkt.status_code == 302
    assert r_tkt.headers["location"] == (
        "https://oa-m-hero.41box.com/_auth/set-password?next="
        + quote("https://m-hero-report.41box.com/tables/summary", safe="")
    )
    assert "reportdb_session=" not in " ; ".join(r_tkt.headers.get_list("set-cookie"))

    # 5) 完成设密重签 npw=False 后立即放行
    c.cookies.set(SSO_COOKIE_DEFAULT, sign_sso_token(SSO_SECRET, _make_sso_payload("13800001001", dn="新用户", npw=False)))
    assert c.get("/", headers=gw_hdr, follow_redirects=False).status_code == 200
    assert c.get("/api/tables", headers=gw_hdr, follow_redirects=False).status_code == 200
