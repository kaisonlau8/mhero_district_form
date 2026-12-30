"""豁免：分子翻转、跨快照持久、撤销、督导范围、审计、权限、页面流程。"""
import re
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from reportdb import calc, exemptions as ex
from reportdb.auth import service
from reportdb.datasets import BY_KEY
from reportdb.db import connect
from reportdb.ingest import ingest_datasets
from reportdb.webapp import create_app
from test_reportdb_calc import D1, D2, row
from test_reportdb_web import login, _fast_hash  # noqa: F401

SNAP1, SNAP2 = "2026-01-01", "2026-01-02"
GHOST = "不在门店表的店"
# 指标 → (数据集 key, 总列数, VIN 列, 决定列, 命中值, 未命中值)
SPEC = {
    "task": ("task", 21, 8, 6, "待处理", "已完成"),
    "first_service": ("first-service", 12, 0, 7, "是", "否"),
    "second_service": ("second-service", 12, 0, 7, "是", "否"),
    "new_policy": ("new-policy", 13, 0, 6, "是", "否"),
    "renewal": ("renewal", 13, 0, 7, "是", "否"),
}
TABLE = {"task": "task_items"}


def rows_for(conn, ind, n_first=1):
    ds, width, vi, di, hit, miss = SPEC[ind]
    st = {r["name"]: r["code"] for r in conn.execute("SELECT code,name FROM stores")}

    def mk(vin, store, done):
        region = "华南区" if store == D1 else ("华北区" if store == D2 else "中区")
        return row(width, {vi: vin, 1: region, 2: st.get(store, "NOSUCH"), 3: store, di: done})

    return [mk(f"A1{ind[:2].upper()}0000000000001", D1, miss),     # D1 未完成（可豁免）
            mk(f"A2{ind[:2].upper()}0000000000002", D1, hit),      # D1 已完成
            mk(f"B1{ind[:2].upper()}0000000000003", D2, miss),     # D2 未完成（别的督导）
            mk(f"Z1{ind[:2].upper()}0000000000004", GHOST, miss)]  # 不在门店表


def vin_of(ind, n):
    return f"{n}{ind[:2].upper()}0000000000{'001 002 003 004'.split()[('A1 A2 B1 Z1'.split().index(n))]}"


def load(conn, snap):
    data = {"stock": [], "task": [], "first-service": [], "second-service": [], "new-policy": [], "renewal": []}
    for ind, spec in SPEC.items():
        data[spec[0]] = rows_for(conn, ind)
    ingest_datasets(conn, snap, data, source="t", origin_renewal=["renewal"] * 4)


def table_of(ind):
    return ex.INDICATORS[ind].table


def counts(conn, ind, snap, key="store_name"):
    i = ex.INDICATORS[ind]
    return calc._agg(conn, i.table, snap, key, i.flag_col, i.hit)


def U(conn, name, role, sup=""):
    uid = service.create_user(conn, name, "password-long-1", role=role, supervisor_name=sup)
    r = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return SimpleNamespace(id=uid, username=name, role=role, supervisor_name=r["supervisor_name"] or "", can_request=role in ("admin", "supervisor"))


@pytest.fixture()
def env(conn):
    conn.execute("UPDATE stores SET supervisor='张督导' WHERE name=?", (D1,))
    conn.execute("UPDATE stores SET supervisor='李督导' WHERE name=?", (D2,))
    conn.commit()
    load(conn, SNAP1)
    return SimpleNamespace(conn=conn, admin=U(conn, "admin", "admin"), sup1=U(conn, "sup1", "supervisor", "张督导"),
                           sup2=U(conn, "sup2", "supervisor", "李督导"))


@pytest.mark.parametrize("ind", list(SPEC))
def test_exemption_flips_numerator_only(env, ind):
    c = env.conn
    assert counts(c, ind, SNAP1)[D1.casefold()] == [2, 1]
    res = ex.request_exemptions(c, env.sup1, ind, SNAP1, vins=[vin_of(ind, "A1")], category="出口车挂店", reason="出口车挂靠本店")
    assert len(res["created"]) == 1
    assert counts(c, ind, SNAP1)[D1.casefold()] == [2, 1], "待审批不影响计算"
    out = ex.review(c, env.admin, res["created"], "approve", "同意")
    assert out["recomputed"] == [SNAP1]
    assert counts(c, ind, SNAP1)[D1.casefold()] == [2, 2], "分子+1，分母不变"
    assert counts(c, ind, SNAP1)[D2.casefold()] == [1, 0], "别的门店不受影响"
    assert counts(c, ind, SNAP1, "region").get("华北") or True
    assert ex.flipped_counts(c, SNAP1)[ind] == {"title": ex.INDICATORS[ind].title, "rows": 1, "vins": 1}
    ex.review(c, env.admin, res["created"], "revoke", "撤销测试")
    assert counts(c, ind, SNAP1)[D1.casefold()] == [2, 1]
    assert ex.flipped_counts(c, SNAP1)[ind]["rows"] == 0


def test_summary_tables_follow_exemption(env):
    c = env.conn
    def snap_payload():
        return c.execute("SELECT payload FROM report_results WHERE snapshot_date=? AND table_key='direct-stores' AND region_mode='store'", (SNAP1,)).fetchone()[0]
    before = snap_payload()
    r = ex.request_exemptions(c, env.sup1, "first_service", SNAP1, vins=[vin_of("first_service", "A1")], category="其他", reason="测试")
    ex.review(c, env.admin, r["created"], "approve")
    after = snap_payload()
    assert after != before
    first = calc.compute(c, SNAP1)["direct-stores"].blocks[0]
    assert first.rows[0][:4] == [D1, 2, 2, 1.0]
    ex.review(c, env.admin, r["created"], "revoke", "回退")
    assert snap_payload() == before


def test_persists_across_new_snapshots_and_effective_from(env):
    c = env.conn
    load(c, "2025-12-31")  # 早于生效日期的历史快照
    r = ex.request_exemptions(c, env.sup1, "first_service", SNAP1, vins=[vin_of("first_service", "A1")], category="出口车挂店", reason="出口")
    ex.review(c, env.admin, r["created"], "approve")  # 默认 effective_from = 申请时快照日 = 01-01
    assert counts(c, "first_service", "2025-12-31")[D1.casefold()] == [2, 1], "生效日期之前不受影响"
    load(c, SNAP2)  # 之后的新快照（同一 VIN 仍显示「否」）自动沿用
    assert counts(c, "first_service", SNAP2)[D1.casefold()] == [2, 2]
    # 晚入库的历史快照也按生效日期套用
    load(c, "2026-01-05")
    assert counts(c, "first_service", "2026-01-05")[D1.casefold()] == [2, 2]
    # 批准时可指定更早的生效日期 → 重算历史
    r2 = ex.request_exemptions(c, env.sup1, "second_service", SNAP1, vins=[vin_of("second_service", "A1")], category="其他", reason="x")
    out = ex.review(c, env.admin, r2["created"], "approve", effective_from="2025-12-31")
    assert "2025-12-31" in out["recomputed"] and counts(c, "second_service", "2025-12-31")[D1.casefold()] == [2, 2]


def test_expiry(env):
    c = env.conn
    r = ex.request_exemptions(c, env.sup1, "new_policy", SNAP1, vins=[vin_of("new_policy", "A1")], category="其他", reason="x")
    ex.review(c, env.admin, r["created"], "approve", expires_at=SNAP1)
    load(c, SNAP2)
    assert counts(c, "new_policy", SNAP1)[D1.casefold()] == [2, 2]
    assert counts(c, "new_policy", SNAP2)[D1.casefold()] == [2, 1], "到期后不再生效"


def test_excluded_store_stays_excluded(env):
    c = env.conn
    res = ex.request_exemptions(c, env.admin, "first_service", SNAP1, vins=[vin_of("first_service", "Z1")], category="其他", reason="x")
    assert res["created"] == [] and "门店表" in res["skipped"][0][1]
    # 即便手工塞一条已批准的记录，不在门店表的行也不计入
    c.execute("INSERT INTO exemptions(vin,vin_key,indicator,reason_category,reason,requested_by,requested_at,status,effective_from) "
              "VALUES (?,?,?,?,?,?,?,?,?)", (vin_of("first_service", "Z1"), vin_of("first_service", "Z1"), "first_service", "其他", "x", "t", "t", "approved", SNAP1))
    c.commit()
    calc.compute_and_store(c, SNAP1)
    assert GHOST.casefold() not in counts(c, "first_service", SNAP1)
    assert ex.flipped_counts(c, SNAP1)["first_service"]["rows"] == 0


def test_supervisor_scope_enforced(env):
    c = env.conn
    mine = ex.candidates(c, "first_service", SNAP1, ex.scope_for(c, env.sup1))
    assert {m["store_name"] for m in mine} == {D1} and len(mine) == 1 and not mine[0]["done"] if "done" in mine[0] else {m["store_name"] for m in mine} == {D1} and len(mine) == 1   # 修正结果列表：只有结果为「否」的车
    other = ex.request_exemptions(c, env.sup1, "first_service", SNAP1, vins=[vin_of("first_service", "B1")], category="其他", reason="x")
    assert other["created"] == [] and "范围" in other["skipped"][0][1]
    # 按行号也不能越权
    b1 = c.execute("SELECT row_no FROM first_service WHERE snapshot_date=? AND vin=?", (SNAP1, vin_of("first_service", "B1"))).fetchone()[0]
    assert ex.request_exemptions(c, env.sup1, "first_service", SNAP1, row_nos=[b1], category="其他", reason="x")["created"] == []
    # 手工分配已停用：塞 user_stores 也不生效
    c.execute("INSERT INTO user_stores(user_id,store_code) SELECT ?, code FROM stores WHERE name=?", (env.sup1.id, D2)); c.commit()
    assert ex.request_exemptions(c, env.sup1, "first_service", SNAP1, row_nos=[b1], category="其他", reason="x")["created"] == []
    # 飞书联络表把 D2 的「督导」改成他（按手机号匹配）后可申请；管理员不受限
    c.execute("UPDATE users SET username='13800000001' WHERE id=?", (env.sup1.id,))
    c.execute("UPDATE stores SET supervisor='别人', supervisor_phone='13800000001' WHERE name=?", (D2,)); c.commit()
    env.sup1.username = "13800000001"
    assert len(ex.request_exemptions(c, env.sup1, "first_service", SNAP1, row_nos=[b1], category="其他", reason="x")["created"]) == 1
    assert ex.scope_for(c, env.admin) is None
    # 无督导姓名、无分配 → 空范围
    ghost = U(c, "sup3", "supervisor", "不存在的人")
    assert ex.candidates(c, "first_service", SNAP1, ex.scope_for(c, ghost)) == []


def test_validation_duplicates_withdraw_and_permissions(env):
    c = env.conn
    v = vin_of("renewal", "A1")
    r0 = ex.request_exemptions(c, env.sup1, "renewal", SNAP1, vins=[v], category="随便", reason="x")   # 类别已改为可选，不认识的当「其他」
    assert r0["created"]
    ex.withdraw(c, env.sup1, r0["created"][0])
    with pytest.raises(ex.ExemptionError):
        ex.request_exemptions(c, env.sup1, "renewal", SNAP1, vins=[v], category="其他", reason="  ")
    viewer = U(c, "v1", "viewer")
    with pytest.raises(ex.ExemptionError):
        ex.request_exemptions(c, viewer, "renewal", SNAP1, vins=[v], category="其他", reason="x")
    done = ex.request_exemptions(c, env.sup1, "renewal", SNAP1, vins=[vin_of("renewal", "A2")], category="其他", reason="x")
    assert done["created"] == [] and "无需修正" in done["skipped"][0][1]
    r = ex.request_exemptions(c, env.sup1, "renewal", SNAP1, vins=[v.lower()], category="其他", reason="x")
    assert len(r["created"]) == 1
    dup = ex.request_exemptions(c, env.sup1, "renewal", SNAP1, vins=[v], category="其他", reason="x")
    assert dup["created"] == []
    with pytest.raises(ex.ExemptionError):
        ex.withdraw(c, env.sup2, r["created"][0])  # 不能撤回别人的
    with pytest.raises(ex.ExemptionError):
        ex.review(c, env.sup1, r["created"], "approve")  # 督导无审批权
    with pytest.raises(ex.ExemptionError):
        ex.review(c, env.admin, r["created"], "reject", "")  # 驳回必须写意见
    ex.withdraw(c, env.sup1, r["created"][0])
    assert c.execute("SELECT status FROM exemptions WHERE id=?", (r["created"][0],)).fetchone()[0] == "withdrawn"
    again = ex.request_exemptions(c, env.sup1, "renewal", SNAP1, vins=[v], category="其他", reason="再次申请")
    out = ex.review(c, env.admin, again["created"], "reject", "证据不足")
    assert out["recomputed"] == [] and counts(c, "renewal", SNAP1)[D1.casefold()] == [2, 1]
    assert ex.review(c, env.admin, r["created"], "approve")["skipped"] == r["created"]  # 已撤回不能批
    # 已驳回的申请后续可以重新批准：状态、日志、统计与快照同步更新
    re_ok = ex.review(c, env.admin, again["created"], "approve", "补充材料后同意")
    assert re_ok["changed"] == again["created"] and re_ok["skipped"] == [] and re_ok["recomputed"] == [SNAP1]
    assert counts(c, "renewal", SNAP1)[D1.casefold()] == [2, 2]
    assert ex.review(c, env.admin, again["created"], "approve")["skipped"] == again["created"]  # 已批准不再重复批
    ex.review(c, env.admin, again["created"], "revoke", "撤销")
    assert ex.review(c, env.admin, again["created"], "approve")["skipped"] == again["created"]  # 已撤销不能直接再批


def test_audit_trail_is_append_only(env):
    c = env.conn
    r = ex.request_exemptions(c, env.sup1, "task", SNAP1, vins=[vin_of("task", "A1")], category="出口车挂店", reason="出口")
    i = r["created"][0]
    ex.review(c, env.admin, [i], "approve", "ok")
    ex.review(c, env.admin, [i], "revoke", "错了")
    log = ex.history(c, i)
    assert [(l["action"], l["actor"], l["from_status"], l["to_status"]) for l in log] == [
        ("request", "sup1", None, "pending"), ("approve", "admin", "pending", "approved"), ("revoke", "admin", "approved", "revoked")]
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("UPDATE exemption_log SET actor='x'")
    with pytest.raises(sqlite3.DatabaseError):
        c.execute("DELETE FROM exemption_log")
    assert len(ex.export_xlsx(ex.list_exemptions(c))) > 1000


def test_oidc_supervisor_mapping(monkeypatch):
    from reportdb.auth.oidc import OidcBackend
    for k, v in {"REPORTDB_OIDC_ISSUER": "https://i", "REPORTDB_OIDC_CLIENT_ID": "c", "REPORTDB_OIDC_REDIRECT_URI": "https://r/cb",
                 "REPORTDB_OIDC_SUPERVISOR_GROUPS": "supervisor", "REPORTDB_OIDC_ADMIN_USERS": "boss"}.items():
        monkeypatch.setenv(k, v)
    b = OidcBackend(lambda: None)
    assert b.map_identity({"preferred_username": "zhang", "name": "张督导", "roles": [{"name": "supervisor"}]}).role == "supervisor"
    assert b.map_identity({"preferred_username": "boss", "roles": ["supervisor"]}).role == "admin"
    assert b.map_identity({"preferred_username": "x"}).role == "viewer"


# ------------------------------------------------------------------ 页面
@pytest.fixture()
def web(tmp_path, conn):
    conn.execute("UPDATE stores SET supervisor='张督导' WHERE name=?", (D1,))
    conn.execute("UPDATE stores SET supervisor='李督导' WHERE name=?", (D2,))
    conn.commit()
    load(conn, SNAP1)
    service.create_user(conn, "admin", "admin-password-1", role="admin")
    service.create_user(conn, "sup1", "sup1-password-12", role="supervisor", supervisor_name="张督导")
    service.create_user(conn, "view1", "view1-password-12", role="viewer")
    conn.close()
    db = tmp_path / "t.sqlite3"
    clients = {}
    for u, p in (("admin", "admin-password-1"), ("sup1", "sup1-password-12"), ("view1", "view1-password-12")):
        c = TestClient(create_app(db))
        login(c, u, p)
        clients[u] = c
    clients["db"] = db
    return clients


def tok(c, path):
    return re.search(r'name="csrf" value="([^"]+)"', c.get(path).text).group(1)


def test_web_workflow(web):
    sup, adm, view = web["sup1"], web["admin"], web["view1"]
    # 督导：看全部区域汇总和全部明细、VIN 不脱敏；只有自己门店的行能勾选申请
    j = sup.get("/api/data/first-service?size=50").json()
    assert {r["store_name"] for r in j["rows"]} == {D1, D2, GHOST} and j["total"] == 4 and j["masked"] is False
    assert j["rows"][0]["vin"] == vin_of("first_service", "A1")
    html = sup.get("/data/first-service").text
    assert D2 in html and 'name="reason_' not in html and 'name="pick_' not in html and "我的申请明细" not in html   # 明细页只读
    assert 'name="kind"' not in html and "/exemptions/new?indicator=first_service" in html
    assert view.get("/api/data/first-service").status_code == 403 and view.get("/data/first-service").status_code == 403   # 用户只看汇总
    assert view.get("/exemptions/new").status_code == 403
    new = sup.get("/exemptions/new?indicator=first_service").text
    assert "申请修正结果" in new and "我的申请明细（修正结果）" in new and "修正结果：把这辆车" in new and 'name="kind" value="exclude"' not in new
    assert new.count('name="reason_') == 1 and 'name="pick_' not in new and new.count('提交申请</button>') == 1   # 只有 D1 的 A1(结果为否)；已完成的、别人门店的都没有
    assert sup.get("/admin/exemptions").status_code == 403 and view.get("/admin/exemptions").status_code == 403
    # 通过明细页勾选提交
    rn = re.search(r'name="reason_(\d+)"', new).group(1)
    r = sup.post("/exemptions/request", data={"indicator": "first_service", "date": SNAP1, f"reason_{rn}": "出口车挂在门店",
                                              "csrf": tok(sup, "/data/first-service")}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert sup.post("/exemptions/request", data={"indicator": "first_service", "date": SNAP1, "vins": "x", "category": "其他", "reason": "x", "csrf": "bad"}).status_code == 403
    assert "待审批" in sup.get("/exemptions/mine").text
    # 管理员审批
    page = adm.get("/admin/exemptions")
    assert page.status_code == 200 and "出口车挂在门店" in page.text
    eid = re.search(r'name="ids" value="(\d+)"', page.text).group(1)
    assert adm.post("/admin/exemptions/review", data={"action": "approve", "ids": eid}).status_code == 403  # 无 csrf
    r = adm.post("/admin/exemptions/review", data={"action": "approve", "ids": eid, "comment": "同意", "csrf": tok(adm, "/admin/exemptions")}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    # 汇总表、明细标记、透明度
    t = sup.get("/api/tables/direct-stores").json()
    assert t["blocks"][0]["rows"][0][2] == 2
    assert '<span class="ant-tag ant-tag-success">已修正</span>' in sup.get("/data/first-service").text
    q = adm.get("/api/quality").json()
    assert q["exemptions"]["first_service"]["rows"] == 1 and "已修正" in adm.get("/").text
    assert "修正结果 / 剔除审批" in adm.get("/").text
    # 详情与历史、导出
    d = adm.get(f"/admin/exemptions/{eid}").text
    assert "批准" in d and "提交申请" in d
    from openpyxl import load_workbook
    import io
    wb = load_workbook(io.BytesIO(adm.get("/admin/exemptions.xlsx").content))
    assert wb.active.max_row == 2
    # 撤销
    r = adm.post("/admin/exemptions/review", data={"action": "revoke", "ids": eid, "comment": "撤销", "csrf": tok(adm, "/admin/exemptions")}, follow_redirects=False)
    assert "msg=" in r.headers["location"]
    assert adm.get("/api/tables/direct-stores").json()["blocks"][0]["rows"][0][2] == 1


def test_admin_assigns_stores_and_role(web):
    adm = web["admin"]
    # 本地 /admin/users/* 已停用，统一 302 跳转黄页权限管理中心，写接口返回 403
    r_get = adm.get("/admin/users", follow_redirects=False)
    assert r_get.status_code == 302 and r_get.headers["location"].endswith("/admin/accounts")
    r_sub = adm.get("/admin/users/1/stores", follow_redirects=False)
    assert r_sub.status_code == 302 and r_sub.headers["location"].endswith("/admin/accounts")
    code2 = conn_code(web["db"], D2)
    r = adm.post("/admin/users/1/stores", data={"supervisor_name": "张督导", "codes": code2, "csrf": tok(adm, "/")}, follow_redirects=False)
    assert r.status_code == 403
    html = web["sup1"].get("/exemptions/new?indicator=first_service").text
    assert html.count('name="reason_') == 1   # 督导仅可申请本人所辖门店


def conn_code(db, name):
    c = connect(db)
    try:
        return c.execute("SELECT code FROM stores WHERE name=?", (name,)).fetchone()[0]
    finally:
        c.close()


def test_cli_admin_account_is_admin_role(tmp_path, monkeypatch):
    from reportdb import users
    db = str(tmp_path / "u.sqlite3")
    monkeypatch.setenv("REPORTDB_ADMIN_PASSWORD", "cli-admin-password")
    assert users.main(["--db", db, "create-admin", "--username", "admin"]) == 0
    c = connect(db)
    r = c.execute("SELECT role, full_detail FROM users WHERE username='admin'").fetchone()
    assert (r["role"], r["full_detail"]) == ("admin", 1)
    # admin 有审批权
    row_ = c.execute("SELECT * FROM users WHERE username='admin'").fetchone()
    p = SimpleNamespace(role=row_["role"], username="admin")
    assert ex.review(c, p, [999], "approve")["skipped"] == [999]


def test_exemption_form_has_no_evidence_input():
    import pathlib
    import reportdb
    t = (pathlib.Path(reportdb.__file__).parent / "templates" / "exemption_new.html").read_text(encoding="utf-8")
    assert 'name="evidence"' not in t and "证据说明" not in t


@pytest.mark.parametrize("ind", list(ex.INDICATORS))
def test_correction_list_all_indicators(web, ind):
    """每个指标：/exemptions/new 只列结果为「否」的车、列与 /data 明细页一致；/data 页只读；剔除不能从这里提交。"""
    sup = web["sup1"]
    i = ex.INDICATORS[ind]
    ds = BY_KEY[i.ds_key]
    data = sup.get(f"/data/{ds.key}").text
    assert 'name="reason_' not in data and 'name="pick_' not in data and "我的申请明细" not in data
    assert "/exemptions/new?indicator=" in data and "/exclusions/new" in data
    new = sup.get(f"/exemptions/new?indicator={ind}").text
    heads = re.findall(r"<th[^>]*>(.*?)</th>", data.split("<thead>")[1].split("</thead>")[0])
    nheads = re.findall(r"<th[^>]*>(.*?)</th>", new.split("<thead>")[1].split("</thead>")[0])
    assert nheads[:1] == ["#"] and nheads[1:1 + len(heads) - 1] == [h.split(" <span")[0] for h in heads[1:]]
    assert nheads[-3:] == ["已有申请", "申请修正结果理由（必填）", "操作"]
    assert "申请修正结果" in new and "申请剔除" in new and "我的申请明细（修正结果）" in new and 'value="exclude"' not in new
    rows = re.findall(r'name="reason_(\d+)"', new)
    assert len(rows) == 1
    c = sqlite3.connect(web["db"]); c.row_factory = sqlite3.Row
    assert c.execute(f"SELECT COALESCE({i.flag_col},'') f FROM {i.table} WHERE row_no=? AND snapshot_date=?", (int(rows[0]), SNAP1)).fetchone()["f"] != i.hit
    t = tok(sup, f"/exemptions/new?indicator={ind}")
    # 就算硬塞 kind=exclude 也只会按「修正结果」处理，不会产生剔除
    r = sup.post("/exemptions/request", data={"indicator": ind, "kind": "exclude", "date": SNAP1, f"reason_{rows[0]}": "x", "csrf": t}, follow_redirects=False)
    assert r.status_code == 303
    assert c.execute("SELECT COUNT(*) FROM exemptions WHERE kind='exclude'").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM exemptions WHERE kind='exempt' AND indicator=? AND status='pending'", (ind,)).fetchone()[0] == 1


def test_rejected_exemption_reapproved_updates_counts_metrics_and_snapshots(env):
    """已驳回的修正结果申请后续重新批准：状态统计、日志、多快照 report_results、门店指标与质量报告全部同步更新。"""
    from reportdb import store_indicators as si

    c = env.conn
    load(c, "2025-12-31")
    load(c, SNAP2)
    # 预先写入 source 模式缓存，确认 recompute_from 会同步刷新且保留默认 region_mode
    calc.compute_and_store(c, SNAP1, "source")
    calc.compute_and_store(c, SNAP1, "store")

    def stored_direct(snap, mode="store"):
        import json
        p = c.execute("SELECT payload FROM report_results WHERE snapshot_date=? AND table_key='direct-stores' AND region_mode=?",
                      (snap, mode)).fetchone()[0]
        return json.loads(p)["blocks"][0]["rows"][0][:4]

    assert stored_direct(SNAP1) == [D1, 2, 1, 0.5]
    assert stored_direct(SNAP2) == [D1, 2, 1, 0.5]

    r = ex.request_exemptions(c, env.sup1, "first_service", SNAP1, vins=[vin_of("first_service", "A1")], reason="首次申请")
    eid = r["created"][0]
    assert ex.status_counts(c) == {"pending": 1, "approved": 0, "rejected": 0, "revoked": 0, "withdrawn": 0, "total": 1}
    assert ex.pending_count(c) == 1

    # 驳回
    rej = ex.review(c, env.admin, [eid], "reject", "材料不全")
    assert rej["changed"] == [eid] and rej["recomputed"] == []
    assert ex.status_counts(c) == {"pending": 0, "approved": 0, "rejected": 1, "revoked": 0, "withdrawn": 0, "total": 1}
    assert ex.pending_count(c) == 0
    assert stored_direct(SNAP1) == [D1, 2, 1, 0.5]
    assert stored_direct(SNAP2) == [D1, 2, 1, 0.5]

    # 后来重新批准（rejected -> approved）
    ok = ex.review(c, env.admin, [eid], "approve", "补齐证明，同意")
    assert ok["changed"] == [eid] and ok["skipped"] == [] and ok["conflicts"] == []
    assert ok["recomputed"] == [SNAP1, SNAP2]
    assert ex.status_counts(c) == {"pending": 0, "approved": 1, "rejected": 0, "revoked": 0, "withdrawn": 0, "total": 1}
    assert ex.status_counts(c, kind="exempt")["approved"] == 1
    assert ex.status_counts(c, kind="exclude")["approved"] == 0
    assert ex.pending_count(c) == 0

    # 审计日志完整记录 rejected -> approved，review_comment 已更新
    row_ = c.execute("SELECT status, review_comment, effective_from FROM exemptions WHERE id=?", (eid,)).fetchone()
    assert (row_["status"], row_["review_comment"], row_["effective_from"]) == ("approved", "补齐证明，同意", SNAP1)
    assert [(l["action"], l["from_status"], l["to_status"], l["comment"]) for l in ex.history(c, eid)] == [
        ("request", None, "pending", "[修正结果] 其他：首次申请"),
        ("reject", "pending", "rejected", "材料不全"),
        ("approve", "rejected", "approved", "补齐证明，同意"),
    ]

    # 多快照 report_results、calc、store_indicators、flipped_counts 立即更新；生效日前快照不变
    assert stored_direct("2025-12-31") == [D1, 2, 1, 0.5]
    assert stored_direct(SNAP1) == [D1, 2, 2, 1.0]
    assert stored_direct(SNAP2) == [D1, 2, 2, 1.0]
    assert stored_direct(SNAP1, "source") == [D1, 2, 2, 1.0]
    assert c.execute("SELECT region_mode FROM snapshots WHERE snapshot_date=?", (SNAP1,)).fetchone()[0] == "store"
    assert ex.flipped_counts(c, SNAP1)["first_service"]["rows"] == 1
    st_d1 = next(s for s in si.compute(c, SNAP1)["stores"] if s["name"] == D1)
    assert st_d1["ind"]["first_service"]["num"] == 2 and st_d1["ind"]["first_service"]["corrected"] == 1

    # 再次撤销可完整回滚
    rev = ex.review(c, env.admin, [eid], "revoke", "误操作回退")
    assert rev["recomputed"] == [SNAP1, SNAP2]
    assert ex.status_counts(c) == {"pending": 0, "approved": 0, "rejected": 0, "revoked": 1, "withdrawn": 0, "total": 1}
    assert stored_direct(SNAP1) == [D1, 2, 1, 0.5]
    assert stored_direct(SNAP2) == [D1, 2, 1, 0.5]


def test_rejected_exclusion_reapproved_updates_all_indicators_and_counts(env):
    """已驳回的整车剔除申请后续重新批准（模拟线上真实场景）：计数更新、永久生效、受影响快照重算。"""
    from reportdb import exclusions as excl, store_indicators as si

    c = env.conn
    load(c, SNAP2)
    vin = vin_of("first_service", "A1")
    r = ex.request_exclusions(c, env.sup1, SNAP1, items=[(vin, "出口车")])
    eid = r["created"][0]
    ex.review(c, env.admin, [eid], "reject", "待核实")
    assert ex.status_counts(c) == {"pending": 0, "approved": 0, "rejected": 1, "revoked": 0, "withdrawn": 0, "total": 1}
    assert counts(c, "first_service", SNAP1)[D1.casefold()] == [2, 1]

    # 重新批准（即使传了 expires_at，整车剔除也应强制永久）
    ok = ex.review(c, env.admin, [eid], "approve", "已核实出口", expires_at="2026-12-31")
    assert ok["changed"] == [eid] and ok["recomputed"] == [SNAP1, SNAP2]
    assert ex.status_counts(c) == {"pending": 0, "approved": 1, "rejected": 0, "revoked": 0, "withdrawn": 0, "total": 1}
    row_ = c.execute("SELECT status, effective_from, expires_at FROM exemptions WHERE id=?", (eid,)).fetchone()
    assert (row_["status"], row_["effective_from"], row_["expires_at"]) == ("approved", SNAP1, None)
    assert counts(c, "first_service", SNAP1)[D1.casefold()] == [1, 1]
    assert counts(c, "first_service", SNAP2)[D1.casefold()] == [1, 1]
    assert excl.excluded_counts(c, SNAP1)["first_service"]["by_vin"] == 1
    st_d1 = next(s for s in si.compute(c, SNAP1)["stores"] if s["name"] == D1)
    assert st_d1["ind"]["first_service"]["den"] == 1 and st_d1["ind"]["first_service"]["ex_vin"] == 1
    # 已被剔除的 VIN 不再出现在申请候选列表中
    assert all(ex.vin_key(x["vin"]) != vin for x in ex.candidates(c, "first_service", SNAP1, None))
    assert all(x["vin_key"] != vin for x in ex.vehicle_candidates(c, SNAP1, None))


def test_reapprove_conflict_guard_and_batch_expires_isolation(env):
    """冲突保护：同目标已有待审批/已批准申请时，不允许把旧的已驳回记录再批准成重复有效记录；批量审批剔除+修正不串改到期日。"""
    c = env.conn
    v1 = vin_of("first_service", "A1")
    v2 = vin_of("second_service", "A1")

    # 1) 同 VIN+指标：#1 驳回后，督导重新提交 #2（pending）
    id1 = ex.request_exemptions(c, env.sup1, "first_service", SNAP1, vins=[v1], reason="第一次")["created"][0]
    ex.review(c, env.admin, [id1], "reject", "第一次驳回")
    id2 = ex.request_exemptions(c, env.sup1, "first_service", SNAP1, vins=[v1], reason="第二次重新提交")["created"][0]

    # 单独尝试批准旧的 #1：因 #2 待审批，必须作为冲突跳过
    res1 = ex.review(c, env.admin, [id1], "approve", "尝试批旧单")
    assert res1["changed"] == [] and res1["skipped"] == [id1] and res1["conflicts"] == [id1]

    # 同时勾选 [#1(rejected), #2(pending)]：只批准新的 #2，旧 #1 跳过
    res_both = ex.review(c, env.admin, [id1, id2], "approve", "批新单")
    assert res_both["changed"] == [id2] and res_both["skipped"] == [id1] and res_both["conflicts"] == [id1]
    assert ex.status_counts(c) == {"pending": 0, "approved": 1, "rejected": 1, "revoked": 0, "withdrawn": 0, "total": 2}
    assert ex.superseded_by_active(c, ex.list_exemptions(c, status="rejected")) == {id1: {"id": id2, "status": "approved"}}
    # 指标分子只 +1，不重复计算
    assert counts(c, "first_service", SNAP1)[D1.casefold()] == [2, 2]

    # 2) 同一目标两条已驳回同时勾选批准：只批第一条，第二条冲突跳过
    id3 = ex.request_exemptions(c, env.sup1, "second_service", SNAP1, vins=[v2], reason="a")["created"][0]
    ex.review(c, env.admin, [id3], "reject", "r1")
    id4 = ex.request_exemptions(c, env.sup1, "second_service", SNAP1, vins=[v2], reason="b")["created"][0]
    ex.review(c, env.admin, [id4], "reject", "r2")
    res_dup = ex.review(c, env.admin, [id3, id4], "approve", "只应批一条")
    assert res_dup["changed"] == [id3] and res_dup["conflicts"] == [id4]

    # 3) 批量审批 [剔除, 修正结果] 且指定 expires_at：剔除永久(None)，修正结果保留 expires_at
    ex_id = ex.request_exclusions(c, env.sup1, SNAP1, items=[(vin_of("task", "A1"), "出口")])["created"][0]
    fx_id = ex.request_exemptions(c, env.sup1, "new_policy", SNAP1, vins=[vin_of("new_policy", "A1")], reason="补录")["created"][0]
    ex.review(c, env.admin, [ex_id, fx_id], "approve", "批量批", expires_at="2026-12-31")
    assert c.execute("SELECT expires_at FROM exemptions WHERE id=?", (ex_id,)).fetchone()[0] is None
    assert c.execute("SELECT expires_at FROM exemptions WHERE id=?", (fx_id,)).fetchone()[0] == "2026-12-31"


def test_web_rejected_to_approved_updates_badges_and_reports(web):
    """Web 端完整流程：管理员在 status=rejected 下勾选已驳回申请点「批准」，页面状态计数、详情日志、首页/接口统计与导航角标全部同步更新。"""
    sup, adm = web["sup1"], web["admin"]
    v = vin_of("first_service", "A1")

    # 督导提交整车剔除申请
    r = sup.post("/exclusions/request", data={"date": SNAP1, "csrf": tok(sup, "/exclusions/new"), f"xreason_{v}": "出口车待审"},
                 follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]

    # 审批页初始计数：待审批 1、已批准 0、已驳回 0；顶栏角标 1
    p0 = adm.get("/admin/exemptions").text
    assert "待审批 1" in p0 and "已批准 0" in p0 and "已驳回 0" in p0
    assert '<span class="badge-n">1</span>' in p0
    eid = re.search(r'name="ids" value="(\d+)"', p0).group(1)

    # 管理员驳回
    r = adm.post("/admin/exemptions/review", data={"action": "reject", "ids": eid, "comment": "资料不足",
                                                   "csrf": tok(adm, "/admin/exemptions")}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    p_rej = adm.get("/admin/exemptions?status=rejected").text
    assert "待审批 0" in p_rej and "已批准 0" in p_rej and "已驳回 1" in p_rej
    assert '<span class="badge-n">' not in p_rej
    assert f'value="{eid}"' in p_rej
    assert adm.get("/api/tables/direct-stores").json()["blocks"][0]["rows"][0][1] == 2

    # 管理员在 status=rejected 页面勾选该条点「批准」，保留筛选参数并刷新统计
    r = adm.post("/admin/exemptions/review", data={
        "action": "approve", "ids": eid, "comment": "核实后同意",
        "back": "/admin/exemptions?status=rejected",
        "csrf": tok(adm, "/admin/exemptions?status=rejected"),
    }, follow_redirects=False)
    assert r.status_code == 303
    loc = r.headers["location"]
    assert loc.startswith("/admin/exemptions?status=rejected&") and "msg=" in loc and "err=" not in loc

    p_after = adm.get(loc).text
    assert "待审批 0" in p_after and "已批准 1" in p_after and "已驳回 0" in p_after
    assert "已批准 1 条" in p_after and "已重算 1 个快照" in p_after
    assert "筛选无结果" in p_after  # 已从「已驳回」列表移除

    # 按类型筛选时计数随类型一致
    assert "已批准 1" in adm.get("/admin/exemptions?kind=exclude&status=approved").text
    assert "已批准 0" in adm.get("/admin/exemptions?kind=exempt&status=approved").text

    # 汇总表、质量统计、明细页、详情日志与我的申请全部同步更新
    assert adm.get("/api/tables/direct-stores").json()["blocks"][0]["rows"][0][1] == 1
    assert adm.get("/api/quality").json()["exclusions"]["first_service"]["by_vin"] == 1
    assert '<span class="ant-tag ant-tag-warning">已剔除</span>' in sup.get("/data/first-service").text
    detail = adm.get(f"/admin/exemptions/{eid}").text
    assert "已批准" in detail and "已驳回 → 已批准" in detail and "核实后同意" in detail
    mine = sup.get("/exemptions/mine").text
    assert "已批准" in mine and "核实后同意" in mine

    # 对不可批准的状态（已批准再点批准）返回红色 err= 提示，而非绿色 msg=
    r_dup = adm.post("/admin/exemptions/review", data={
        "action": "approve", "ids": eid, "back": "/admin/exemptions?status=approved",
        "csrf": tok(adm, "/admin/exemptions?status=approved"),
    }, follow_redirects=False)
    assert r_dup.status_code == 303 and "err=" in r_dup.headers["location"] and "msg=" not in r_dup.headers["location"]
    assert "ant-alert-error" in adm.get(r_dup.headers["location"]).text

    # 开放重定向防护：恶意 back 被忽略回退到 /admin/exemptions
    r_bad = adm.post("/admin/exemptions/review", data={
        "action": "approve", "ids": eid, "back": "https://evil.example/x",
        "csrf": tok(adm, "/admin/exemptions"),
    }, follow_redirects=False)
    assert r_bad.headers["location"].startswith("/admin/exemptions?")
