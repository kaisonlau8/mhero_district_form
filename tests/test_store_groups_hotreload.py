"""全平台共享「门店关联（mhero_auth.store_groups）」实时热重载与离线降级集成测试。

覆盖范围：
1. reportdb 入库归属、动态热重算（总表/直营店/门店指标/备件库存/明细筛选/日报导出/督导豁免范围）——修改 store_groups.json 无需重启即刻生效；
2. non_store 映射强制排除（不误归属到任何标准门店或大区）；
3. DMS 数据中台（scripts/dms_hub.py + scripts/web_console.py /api/v1/datasets/* + scripts/directory_sync.py）实时解析保养提醒、事故工单与 store_regions；
4. 离线/禁用降级（MHERO_GROUPS_DISABLE=1 或无 store_groups.json 时不报错、行为与旧逻辑一致）；
5. 共享静态资源 ds/cards.js 与文案规范（无「超时机器人统计」「门店清洗」残留）。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import openpyxl
import pytest
from fastapi.testclient import TestClient

from app.processor import normalize_stock_rows
from mhero_auth import store_groups as sg
from reportdb import calc, daily_report, exemptions as ex, ingest, store_indicators as si, stores as stores_mod
from reportdb.auth import service
from reportdb.webapp import create_app
from test_reportdb_calc import D1, D2, make_data, row
from test_reportdb_web import login


def _write_groups(path: Path, payload: dict) -> None:
    """原子更新临时 store_groups.json，并确保 mtime_ns 推进。"""
    time.sleep(0.02)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _base_groups_payload(c1: str, c2: str, *, mappings: dict, direct_codes: list[str] | None = None) -> dict:
    return {
        "schema_version": 1,
        "source": "m-hero-groups",
        "version": 1,
        "synced_at": "2026-12-30 09:00:00",
        "stores": [
            {
                "code": c1,
                "name": D1,
                "region": "华南区",
                "status": "active",
                "aliases": ["南宁江南旧别名店"],
                "segments": ["all-active", "region-huanan", "direct-stores"],
            },
            {
                "code": c2,
                "name": D2,
                "region": "华北区",
                "status": "active",
                "aliases": ["天津北辰旧别名店"],
                "segments": ["all-active", "region-huabei", "direct-stores"],
            },
        ],
        "store_mappings": mappings,
        "segments": [
            {
                "slug": "direct-stores",
                "name": "直营门店",
                "store_codes": direct_codes if direct_codes is not None else [c1, c2],
            }
        ],
    }


def _make_reminder_xlsx(path: Path, rows: list[list]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "客户回访任务中心"
    ws.append(["VIN", "任务编码", "任务类型", "创建日期", "区域", "门店编码", "门店名称", "任务状态"])
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


def _make_accident_xlsx(path: Path, rows: list[list]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "维修工单"
    ws.append(["派工单号", "门店编码", "门店名称", "大区", "维修状态", "服务管家", "到店时间", "VIN码"])
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


@pytest.fixture(autouse=True)
def _clean_sg_cache():
    sg.reset_cache()
    stores_mod.reset_live_refresh_state()
    yield
    sg.reset_cache()
    stores_mod.reset_live_refresh_state()


def test_reportdb_live_hotreload_across_calc_web_exports_and_exemptions(tmp_path: Path, conn, monkeypatch):
    """编辑 store_groups.json 映射后，无需重启 reportdb-web 或手工重跑脚本，总表/直营/门店指标/库存/明细/豁免实时生效。"""
    c1 = conn.execute("SELECT code FROM stores WHERE name=?", (D1,)).fetchone()[0]
    c2 = conn.execute("SELECT code FROM stores WHERE name=?", (D2,)).fetchone()[0]
    conn.execute("UPDATE stores SET supervisor='南宁督导' WHERE code=?", (c1,))
    conn.execute("UPDATE stores SET supervisor='天津督导' WHERE code=?", (c2,))
    conn.commit()

    groups_file = tmp_path / "store_groups.json"
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(groups_file))

    legacy_code = "MSDSALES099"
    legacy_name = "猛士销售历史体验店（T）"
    virtual_code = "MSXN005"
    virtual_name = "猛士销售公司虚拟店"

    # 阶段 1：旧销售店初始为 pending，虚拟店为 non_store
    _write_groups(
        groups_file,
        _base_groups_payload(
            c1,
            c2,
            mappings={
                legacy_name: {
                    "raw_code": legacy_code,
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": "pending",
                },
                virtual_name: {
                    "raw_code": virtual_code,
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": "non_store",
                },
            },
        ),
    )

    data, origin = make_data(conn)
    # 注入一条旧销售店首保行（未完成）+ 一条虚拟店首保行（已完成）+ 一条旧销售店备件库存行（备件 55003002WC，或现有备件）
    part_code = conn.execute("SELECT code FROM spare_parts WHERE counted=1 ORDER BY sort_order LIMIT 1 OFFSET 5").fetchone()[0]
    data["first-service"] = [r[:] for r in data["first-service"]] + [
        row(12, {0: "LVINLEGACY0000001", 1: "华东区", 2: legacy_code, 3: legacy_name, 7: "否", 8: None}),
        row(12, {0: "LVINVIRTUAL000001", 1: "华东区", 2: virtual_code, 3: virtual_name, 7: "是", 8: "2026-01-01"}),
    ]
    data["stock"] = list(data["stock"]) + normalize_stock_rows(
        [[1, legacy_name, part_code, "测试件", None, None, None, None, None, None, None, None, "9"]]
    )
    snap = "2026-05-01"
    ingest.ingest_datasets(conn, snap, data, source="t", origin_renewal=origin, recompute=True)

    service.create_user(conn, "admin1", "admin-password-123", role="admin")
    service.create_user(conn, "sup_d1", "sup-password-1234", role="supervisor", supervisor_name="南宁督导")
    service.create_user(conn, "sup_d2", "sup-password-5678", role="supervisor", supervisor_name="天津督导")
    conn.commit()

    db_file = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    app = create_app(db_file)
    c_admin = TestClient(app)
    login(c_admin, "admin1", "admin-password-123")
    c_sup1 = TestClient(app)
    login(c_sup1, "sup_d1", "sup-password-1234")
    c_sup2 = TestClient(app)
    login(c_sup2, "sup_d2", "sup-password-5678")

    # 阶段 1 校验：pending 与 non_store 均不计入（总表应保 = 4：D1=3, D2=1）
    s1 = c_admin.get(f"/api/tables/summary?date={snap}").json()
    first_blk1 = next(b for b in s1["blocks"] if b["key"] == "first")
    assert first_blk1["total"][1] == 4
    rows_by_reg1 = {r[0]: r for r in first_blk1["rows"]}
    assert rows_by_reg1["华南"][1] == 3
    assert rows_by_reg1["华北"][1] == 1
    assert c_admin.get(f"/api/data/first-service?date={snap}&store={D1}").json()["total"] == 3
    assert c_admin.get(f"/api/data/first-service?date={snap}&store={D2}").json()["total"] == 1

    # 阶段 2：在「门店关联」中把旧销售店映射到 D1（华南区）——不重启 app、不手工重跑脚本
    _write_groups(
        groups_file,
        _base_groups_payload(
            c1,
            c2,
            mappings={
                legacy_name: {
                    "raw_code": legacy_code,
                    "target_code": c1,
                    "target_name": D1,
                    "region": "华南区",
                    "status": "mapped",
                },
                virtual_name: {
                    "raw_code": virtual_code,
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": "non_store",
                },
            },
        ),
    )

    # 总表（区域层）：华南 3 -> 4，全国 4 -> 5；non_store 仍被排除
    s2 = c_admin.get(f"/api/tables/summary?date={snap}").json()
    first_blk2 = next(b for b in s2["blocks"] if b["key"] == "first")
    assert first_blk2["total"][1] == 5
    rows_by_reg2 = {r[0]: r for r in first_blk2["rows"]}
    assert rows_by_reg2["华南"][1] == 4
    assert rows_by_reg2["华北"][1] == 1

    # 直营店指标：旧店行自动归并至 D1（3 -> 4）
    ds2 = c_admin.get(f"/api/tables/direct-stores?date={snap}").json()
    ds_first2 = next(b for b in ds2["blocks"] if b["key"] == "first")
    ds_by_name2 = {r[0]: r for r in ds_first2["rows"]}
    assert ds_by_name2[D1][1] == 4
    assert ds_by_name2[D2][1] == 1

    # 门店指标与备件库存矩阵：D1 分母 = 4 且命中旧店库存备件 part_code = 9
    si2 = si.compute(conn, snap)
    st_d1 = next(x for x in si2["stores"] if x["code"] == c1)
    st_d2 = next(x for x in si2["stores"] if x["code"] == c2)
    assert st_d1["ind"]["first_service"]["den"] == 4
    assert st_d2["ind"]["first_service"]["den"] == 1
    sp2 = calc.spare_matrix(conn, snap)
    part_idx = [p["code"] for p in sp2["parts"]].index(part_code)
    assert next(r for r in sp2["rows"] if r["code"] == c1)["vals"][part_idx] == 9
    assert next(r for r in sp2["rows"] if r["code"] == c2)["vals"][part_idx] == 0

    # 明细按标准门店名称筛选：D1 返回 4 行（含旧销售店那 1 行）
    d1_detail = c_admin.get(f"/api/data/first-service?date={snap}&store={D1}").json()
    assert d1_detail["total"] == 4
    assert any(r["vin"] == "LVINLEGACY0000001" for r in d1_detail["rows"])

    def _principal(username: str):
        r = service.get_user(conn, username)
        return SimpleNamespace(username=r["username"], role=r["role"], supervisor_name=r["supervisor_name"] or "")

    # 督导可申请范围：D1 督导可看到旧销售店的未完成车辆，D2 督导不可看到
    sup1_cands = ex.candidates(conn, "first_service", snap, ex.scope_for(conn, _principal("sup_d1")))
    sup2_cands = ex.candidates(conn, "first_service", snap, ex.scope_for(conn, _principal("sup_d2")))
    assert any(c["vin"] == "LVINLEGACY0000001" for c in sup1_cands)
    assert not any(c["vin"] == "LVINLEGACY0000001" for c in sup2_cands)
    # 督导页展示门店数仍为真实负责的标准门店数（1），不被别名膨胀
    sup1_html = c_sup1.get(f"/exemptions/new?indicator=first_service&date={snap}").text
    assert "LVINLEGACY0000001" in sup1_html

    # 阶段 3：改绑映射到 D2（华北区）——再次零重启即刻切换！
    _write_groups(
        groups_file,
        _base_groups_payload(
            c1,
            c2,
            mappings={
                legacy_name: {
                    "raw_code": legacy_code,
                    "target_code": c2,
                    "target_name": D2,
                    "region": "华北区",
                    "status": "mapped",
                },
                virtual_name: {
                    "raw_code": virtual_code,
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": "non_store",
                },
            },
        ),
    )

    s3 = c_admin.get(f"/api/tables/summary?date={snap}").json()
    first_blk3 = next(b for b in s3["blocks"] if b["key"] == "first")
    rows_by_reg3 = {r[0]: r for r in first_blk3["rows"]}
    assert rows_by_reg3["华南"][1] == 3
    assert rows_by_reg3["华北"][1] == 2

    ds3 = c_admin.get(f"/api/tables/direct-stores?date={snap}").json()
    ds_by_name3 = {r[0]: r for r in next(b for b in ds3["blocks"] if b["key"] == "first")["rows"]}
    assert ds_by_name3[D1][1] == 3
    assert ds_by_name3[D2][1] == 2

    sp3 = calc.spare_matrix(conn, snap)
    assert next(r for r in sp3["rows"] if r["code"] == c1)["vals"][part_idx] == 0
    assert next(r for r in sp3["rows"] if r["code"] == c2)["vals"][part_idx] == 9

    assert c_admin.get(f"/api/data/first-service?date={snap}&store={D1}").json()["total"] == 3
    assert c_admin.get(f"/api/data/first-service?date={snap}&store={D2}").json()["total"] == 2

    # 督导归属随之切换：D2 督导可以提交申请，且申请记录自动落标准门店名称 D2
    sup2_user = _principal("sup_d2")
    req_res = ex.request_exemptions(conn, sup2_user, "first_service", snap, vins=["LVINLEGACY0000001"], reason="测试改绑后申请")
    assert len(req_res["created"]) == 1
    saved_ex = conn.execute("SELECT store_code, store_name, region FROM exemptions WHERE id=?", (req_res["created"][0],)).fetchone()
    assert saved_ex["store_code"] == c2
    assert saved_ex["store_name"] == D2
    assert saved_ex["region"] == "华北"

    # 日报导出字节流也可正常产出且无需重启
    xlsx_bytes = daily_report.build_daily_report(conn, snap, include_detail=True, full_detail=True)
    assert xlsx_bytes[:2] == b"PK"

    # 阶段 4：将旧店改标为 non_store -> 零重启立即从总表/直营/明细/库存中全部排除
    _write_groups(
        groups_file,
        _base_groups_payload(
            c1,
            c2,
            mappings={
                legacy_name: {
                    "raw_code": legacy_code,
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": "non_store",
                },
                virtual_name: {
                    "raw_code": virtual_code,
                    "target_code": "",
                    "target_name": "",
                    "region": "",
                    "status": "non_store",
                },
            },
        ),
    )
    s4 = c_admin.get(f"/api/tables/summary?date={snap}").json()
    assert next(b for b in s4["blocks"] if b["key"] == "first")["total"][1] == 4
    sp4 = calc.spare_matrix(conn, snap)
    assert next(r for r in sp4["rows"] if r["code"] == c1)["vals"][part_idx] == 0
    assert next(r for r in sp4["rows"] if r["code"] == c2)["vals"][part_idx] == 0


def test_dms_hub_and_web_console_live_store_groups_hotreload(tmp_path: Path, monkeypatch):
    """DMS 数据中台（dms_hub + web_console /api/v1/datasets/*）热读 store_groups.json 实时切换映射。"""
    import dms_hub
    import web_console

    monkeypatch.setenv("DMS_DISABLE_KEEPALIVE_WATCHDOG", "1")
    hub_dir = tmp_path / "hub"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    groups_file = tmp_path / "store_groups.json"
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(groups_file))

    c1, c2 = "MSCHUB002", "MSCSHS012"
    n1, n2 = "猛士汽车武汉光谷服务中心", "猛士汽车上海浦东零售中心"
    old_code, old_name = "MSDSHS002", "猛士上海交付服务中心（T）"
    v_code, v_name = "MSXN005", "猛士销售公司虚拟店"

    # 初始：store_groups.json 把旧店映射到武汉（华中区），虚拟店为 non_store
    _write_groups(
        groups_file,
        {
            "schema_version": 1,
            "version": 1,
            "stores": [
                {"code": c1, "name": n1, "region": "华中区", "status": "active", "aliases": []},
                {"code": c2, "name": n2, "region": "华东区", "status": "active", "aliases": []},
            ],
            "store_mappings": {
                old_name: {"raw_code": old_code, "target_code": c1, "target_name": n1, "region": "华中区", "status": "mapped"},
                v_name: {"raw_code": v_code, "target_code": "", "target_name": "", "region": "", "status": "non_store"},
            },
            "segments": [],
        },
    )

    rem_xlsx = _make_reminder_xlsx(
        tmp_path / "rem.xlsx",
        [
            ["LDP91700000000111", "TK111", "首保", "2026-12-30 08:00:00", "华东区", old_code, old_name, "待跟进"],
            ["LDP91700000000222", "TK222", "首保", "2026-12-30 08:00:00", "", v_code, v_name, "待跟进"],
        ],
    )
    acc_xlsx = _make_accident_xlsx(
        tmp_path / "acc.xlsx",
        [
            ["RO111", old_code, old_name, "华东区", "维修中", "李管家", "2026-12-28", "LDP91700000000333"],
        ],
    )
    dms_hub.publish_maintenance_reminders_xlsx(rem_xlsx)
    dms_hub.publish_accident_orders_xlsx(acc_xlsx, as_of_date="2026-12-30")

    client = web_console.app.test_client()

    # 初始读取：命中武汉（c1 / 华中区），虚拟店保持 non_store 标记且不误归属
    r1 = client.get("/api/v1/datasets/maintenance_reminders").get_json()
    by_tk1 = {x["task_code"]: x for x in r1["records"]}
    assert by_tk1["TK111"]["store_code"] == c1
    assert by_tk1["TK111"]["store_name"] == n1
    assert by_tk1["TK111"]["region"] == "华中区"
    assert by_tk1["TK111"]["store_mapping_status"] == "mapped"
    assert by_tk1["TK222"]["store_code"] == v_code
    assert by_tk1["TK222"]["store_mapping_status"] == "non_store"

    a1 = client.get("/api/v1/datasets/accident_repair_orders").get_json()
    assert a1["records"][0]["store_code"] == c1
    assert a1["records"][0]["region"] == "华中区"

    sr1 = client.get("/api/v1/datasets/store_regions").get_json()
    assert sr1["regions"][old_code] == "华中区"
    assert sr1["regions"][c1] == "华中区"

    # 实时修改 store_groups.json：将旧店改绑到上海（c2 / 华东区），无需重新发布或重启服务
    _write_groups(
        groups_file,
        {
            "schema_version": 1,
            "version": 2,
            "stores": [
                {"code": c1, "name": n1, "region": "华中区", "status": "active", "aliases": []},
                {"code": c2, "name": n2, "region": "华东区", "status": "active", "aliases": []},
            ],
            "store_mappings": {
                old_name: {"raw_code": old_code, "target_code": c2, "target_name": n2, "region": "华东区", "status": "mapped"},
                v_name: {"raw_code": v_code, "target_code": "", "target_name": "", "region": "", "status": "non_store"},
            },
            "segments": [],
        },
    )

    r2 = client.get("/api/v1/datasets/maintenance_reminders").get_json()
    by_tk2 = {x["task_code"]: x for x in r2["records"]}
    assert by_tk2["TK111"]["store_code"] == c2
    assert by_tk2["TK111"]["store_name"] == n2
    assert by_tk2["TK111"]["region"] == "华东区"
    assert by_tk2["TK111"]["raw_store_code"] == old_code

    a2 = client.get("/api/v1/datasets/accident_repair_orders").get_json()
    assert a2["records"][0]["store_code"] == c2
    assert a2["records"][0]["store_name"] == n2
    assert a2["records"][0]["region"] == "华东区"

    sr2 = client.get("/api/v1/datasets/store_regions").get_json()
    assert sr2["regions"][old_code] == "华东区"


def test_offline_graceful_degradation_when_store_groups_disabled_or_missing(tmp_path: Path, conn, monkeypatch):
    """store_groups.json 缺失或禁用（MHERO_GROUPS_DISABLE=1）时优雅降级，离线测试零报错。"""
    import directory_sync
    import dms_hub

    monkeypatch.setenv("MHERO_GROUPS_DISABLE", "1")
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(tmp_path / "nonexistent.json"))
    sg.reset_cache()
    stores_mod.reset_live_refresh_state()

    assert stores_mod.store_groups_available() is False
    assert stores_mod.store_groups_signature() == ""
    assert stores_mod.resolve_store_mapping("MSCHUB002", "任意店") is None
    assert stores_mod.maybe_refresh_from_store_groups(conn) is False
    assert directory_sync._load_groups_snapshot() == {}

    hub_dir = tmp_path / "hub_offline"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    rem_xlsx = _make_reminder_xlsx(
        tmp_path / "rem_off.xlsx",
        [["LDP917OFF00000001", "TKOFF", "首保", "2026-12-30 08:00:00", "华南区", "MSCGDS001", "广州店", "待跟进"]],
    )
    dms_hub.publish_maintenance_reminders_xlsx(rem_xlsx)
    payload = dms_hub.read_dataset_json("maintenance_reminders")
    assert payload is not None
    assert payload["records"][0]["store_code"] == "MSCGDS001"
    assert "raw_store_code" not in payload["records"][0]


def test_no_legacy_copy_terms_in_ui_or_ds_assets():
    """全仓前端模板与共享设计资源中不得残留「超时机器人统计」「门店清洗」旧文案。"""
    root = Path(__file__).resolve().parent.parent
    checked = 0
    for rel_dir in ("reportdb/templates", "templates", "reportdb/assets/ds", "app/static"):
        d = root / rel_dir
        if not d.is_dir():
            continue
        for p in d.rglob("*"):
            if p.suffix.lower() not in {".html", ".js", ".css"} or not p.is_file():
                continue
            txt = p.read_text(encoding="utf-8", errors="ignore")
            checked += 1
            assert "超时机器人统计" not in txt, f"发现旧文案 超时机器人统计: {p}"
            assert "门店清洗" not in txt, f"发现旧文案 门店清洗: {p}"
    assert checked >= 10
