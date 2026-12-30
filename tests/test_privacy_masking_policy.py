"""验证区域报表（/report/）与 DMS 数据同步控制台（/dms/）统一脱敏规范：
仅对 11 位中国大陆手机号与 18 位身份证号脱敏，VIN/姓名/车牌/地址等所有其他数据均不做脱敏。
"""

from __future__ import annotations

import io
import json
import re
import sys
from pathlib import Path
from urllib.parse import unquote

import openpyxl
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

PLAIN_MOBILE_RE = re.compile(r"(?<![0-9A-Za-z])1[3-9]\d{9}(?![0-9A-Za-z])")
PLAIN_ID_RE = re.compile(
    r"(?<![0-9A-Za-z])[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?![0-9A-Za-z])"
)


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setenv("REPORTDB_PBKDF2_ITERS", "1000")


def _xlsx_text(blob: bytes) -> str:
    wb = openpyxl.load_workbook(io.BytesIO(blob), data_only=True)
    parts: list[str] = []
    for ws in wb.worksheets:
        for row in ws.iter_rows(values_only=True):
            for cell in row:
                if cell is not None:
                    parts.append(str(cell))
    wb.close()
    return "\n".join(parts)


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


def test_masking_module_only_masks_phone_and_id_card():
    from reportdb.datasets import BY_KEY
    from reportdb.masking import mask_id_card, mask_name, mask_phone, mask_row, mask_sensitive_text, mask_vin

    vin = "LDP91700000001234"
    assert mask_vin(vin) == vin
    assert mask_name("王晓华") == "王晓华"
    assert mask_phone("13812345678") == "138****5678"
    assert mask_phone("+86 139-8765-4321") == "139****4321"
    assert mask_phone("173****3111") == "173****3111"
    assert mask_id_card("42010119900101123X") == "420101********123X"
    assert mask_id_card("420101********123X") == "420101********123X"

    sample_text = f"客户王晓华 车架号{vin} 手机13812345678 身份证42010119900101123X 地址武汉市东湖高新区100号"
    masked_text = mask_sensitive_text(sample_text)
    assert vin in masked_text
    assert "王晓华" in masked_text
    assert "武汉市东湖高新区100号" in masked_text
    assert "138****5678" in masked_text
    assert "420101********123X" in masked_text
    assert not PLAIN_MOBILE_RE.search(masked_text)
    assert not PLAIN_ID_RE.search(masked_text)

    # 即使传入 full_detail=False，VIN 与姓名也绝不做脱敏，手机号与内嵌身份证强制脱敏
    ds_task = BY_KEY["task"]
    row = {
        "vin": vin,
        "user_name": "王晓华",
        "user_phone": "13812345678",
        "owner_name": "李明轩",
        "owner_phone": "+86 139-8765-4321",
        "task_status": "客户反馈身份证42010119900101123X联系13600001111",
    }
    out_false = mask_row(ds_task, row, full_detail=False)
    out_true = mask_row(ds_task, row, full_detail=True)
    assert out_false == out_true
    assert out_false["vin"] == vin
    assert out_false["user_name"] == "王晓华"
    assert out_false["owner_name"] == "李明轩"
    assert out_false["user_phone"] == "138****5678"
    assert out_false["owner_phone"] == "139****4321"
    assert "420101********123X" in out_false["task_status"]
    assert "136****1111" in out_false["task_status"]
    assert not PLAIN_MOBILE_RE.search(json.dumps(out_false, ensure_ascii=False))
    assert not PLAIN_ID_RE.search(json.dumps(out_false, ensure_ascii=False))


def test_reportdb_pages_apis_exports_and_daily_report_privacy_policy(tmp_path):
    from reportdb import daily_report
    from reportdb.auth import service as auth_svc
    from reportdb.db import connect, migrate
    from reportdb.ingest import ingest_datasets
    from reportdb.webapp import create_app

    db = tmp_path / "report_privacy.sqlite3"
    conn = connect(db)
    migrate(conn)
    now = "2026-12-30 10:00:00"
    vin = "LDP91700000001234"
    with conn:
        conn.execute(
            "INSERT INTO stores(code,name,region,seq,active,supervisor,supervisor_phone)"
            " VALUES ('S001','武汉测试中心','华中',1,1,'测试督导','13700001001')"
        )
    data = {
        "stock": [],
        "task": [
            [
                "1", "华中", "S001", "武汉测试中心", "T20261230001", "首保提醒",
                "待回访 身份证42010119900101123X", "917", vin, "王晓华", "13812345678",
                "李明轩", "13987654321", "", "", "2026-12-01", "2026-12-30", "", "", "未完成", "",
            ],
        ],
        "first-service": [
            [vin, "华中", "S001", "武汉测试中心", "2026-06-01", "2026-12-01", "2026-12", "否", "", "", "", ""],
        ],
        "second-service": [],
        "new-policy": [],
        "renewal": [],
    }
    ingest_datasets(conn, "2026-12-30", data, source="test")
    # 故意创建 full_detail=0 的督导与手机号用户名管理员，验证所有角色均不脱敏 VIN/姓名、且强制脱敏手机/身份证
    auth_svc.create_user(conn, "13800008881", "Admin123456!", role="admin", full_detail=True, display_name="超级管理员")
    auth_svc.create_user(conn, "13700001001", "Sup12345678!", role="supervisor", full_detail=False, supervisor_name="测试督导", display_name="测试督导")
    with conn:
        conn.execute("UPDATE users SET full_detail=0 WHERE username='13700001001'")
        conn.execute(
            "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,evidence,requested_by,requested_at,request_snapshot,status,kind,reviewed_by,reviewed_at,review_comment)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                vin,
                vin,
                "first_service",
                "S001",
                "武汉测试中心",
                "华中",
                "其他",
                "客户王晓华电话13812345678身份证42010119900101123X要求豁免",
                "回访凭证13987654321",
                "13700001001",
                now,
                "2026-12-30",
                "approved",
                "exempt",
                "13800008881",
                now,
                "已核实42010119900101123X及13611112222",
            ),
        )
        conn.execute(
            "INSERT INTO exemption_log(exemption_id,at,actor,action,from_status,to_status,comment)"
            " VALUES (1, ?, '13800008881', 'approve', 'pending', 'approved', '审批备注13812345678 42010119900101123X')",
            (now,),
        )
        conn.execute(
            "INSERT INTO audit_log(at,actor,action,detail,ip) VALUES (?, '13800008881', 'user.update', '变更13700001001证件42010119900101123X', '127.0.0.1')",
            (now,),
        )

    # 1) build_daily_report(full_detail=False) 也不得脱敏 VIN 与姓名，但必须脱敏手机与身份证
    daily_blob = daily_report.build_daily_report(conn, "2026-12-30", include_detail=True, full_detail=False)
    daily_txt = _xlsx_text(daily_blob)
    assert vin in daily_txt
    assert "王晓华" in daily_txt and "李明轩" in daily_txt
    assert "138****5678" in daily_txt and "139****4321" in daily_txt
    assert "420101********123X" in daily_txt
    assert not PLAIN_MOBILE_RE.search(daily_txt)
    assert not PLAIN_ID_RE.search(daily_txt)
    conn.close()

    app = create_app(db)

    # 2) 督导视角（full_detail=0）：页面、API、明细导出均完整展示 VIN 与姓名 + 正常展示直链 + 强制脱敏手机与身份证
    sup = TestClient(app)
    _login_report(sup, "13700001001", "Sup12345678!")

    r_task = sup.get("/data/task")
    assert r_task.status_code == 200
    assert vin in r_task.text and "王晓华" in r_task.text and "李明轩" in r_task.text
    assert f'/segments/vehicles/{vin}' in r_task.text
    assert "138****5678" in r_task.text and "139****4321" in r_task.text and "420101********123X" in r_task.text
    assert not PLAIN_MOBILE_RE.search(r_task.text)
    assert not PLAIN_ID_RE.search(r_task.text)

    r_api = sup.get("/api/data/task")
    assert r_api.status_code == 200
    api_j = r_api.json()
    assert api_j["masked"] is False
    assert api_j["rows"][0]["vin"] == vin
    assert api_j["rows"][0]["user_name"] == "王晓华"
    assert api_j["rows"][0]["owner_name"] == "李明轩"
    assert api_j["rows"][0]["user_phone"] == "138****5678"
    assert api_j["rows"][0]["owner_phone"] == "139****4321"
    assert not PLAIN_MOBILE_RE.search(r_api.text)
    assert not PLAIN_ID_RE.search(r_api.text)

    r_exp = sup.get("/export/data/task.xlsx")
    assert r_exp.status_code == 200
    assert "已脱敏" not in unquote(r_exp.headers.get("content-disposition", ""))
    exp_txt = _xlsx_text(r_exp.content)
    assert vin in exp_txt and "王晓华" in exp_txt and "李明轩" in exp_txt
    assert "138****5678" in exp_txt and "139****4321" in exp_txt and "420101********123X" in exp_txt
    assert not PLAIN_MOBILE_RE.search(exp_txt)
    assert not PLAIN_ID_RE.search(exp_txt)

    # 3) 管理员视角：门店页、豁免审批列表/详情、所有 Excel 导出（含日报、申请导出）均 0 明文手机/身份证，且保留完整 VIN
    adm = TestClient(app)
    _login_report(adm, "13800008881", "Admin123456!")

    for page_url in ("/stores/S001", "/admin/exemptions?status=", "/admin/exemptions/1"):
        resp = adm.get(page_url)
        assert resp.status_code == 200, page_url
        assert not PLAIN_MOBILE_RE.search(resp.text), f"页面泄露明文手机号: {page_url}"
        assert not PLAIN_ID_RE.search(resp.text), f"页面泄露明文身份证号: {page_url}"
        assert vin in resp.text, page_url

    # 本地 /admin/users 已停用并统一 302 跳转黄页权限管理中心，/export/admin/users.xlsx 返回 403
    assert adm.get("/admin/users", follow_redirects=False).status_code == 302
    assert adm.get("/export/admin/users.xlsx").status_code == 403

    for xlsx_url in (
        "/export/daily-report.xlsx?detail=1",
        "/export/stores/S001.xlsx",
        "/admin/exemptions.xlsx?status=",
        "/export/admin/exemptions/1.xlsx",
    ):
        resp = adm.get(xlsx_url)
        assert resp.status_code == 200, xlsx_url
        x_txt = _xlsx_text(resp.content)
        assert not PLAIN_MOBILE_RE.search(x_txt), f"Excel 泄露明文手机号: {xlsx_url}"
        assert not PLAIN_ID_RE.search(x_txt), f"Excel 泄露明文身份证号: {xlsx_url}"
        assert vin in x_txt, xlsx_url


def test_dms_console_redact_api_and_xlsx_privacy(tmp_path, monkeypatch):
    import dms_hub
    import pipeline_fallback as pf
    import web_console

    # 1) redact_text 同时隐藏口令、脱敏 11 位手机号与 18 位身份证号，保留 17 位 VIN
    monkeypatch.setenv("DMS_LOGIN_PASSWORD", "MySecretPass99")
    vin = "LDP91700000001234"
    red = pf.redact_text(
        f"pwd=MySecretPass99 客户王晓华 手机13812345678 身份证42010119900101123X VIN {vin}"
    )
    assert "MySecretPass99" not in red
    assert "***" in red
    assert "138****5678" in red
    assert "420101********123X" in red
    assert vin in red and "王晓华" in red
    assert not PLAIN_MOBILE_RE.search(red)
    assert not PLAIN_ID_RE.search(red)

    # 2) dms_hub 数据集：保养提醒 + 事故维修工单 + 客户信息 + 客户车辆关系（JSON API 与浏览器 xlsx 下载）
    hub_dir = tmp_path / "dms_hub"
    hub_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    monkeypatch.setenv("MHERO_STORE_GROUPS_OFF", "1")

    def _make_wb(path: Path, headers: list[str], rows: list[list], sheet_name: str = "Sheet1") -> Path:
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = sheet_name
        ws.append(headers)
        for r in rows:
            ws.append(r)
        wb.save(path)
        return path

    rem_xlsx = _make_wb(
        tmp_path / "rem.xlsx",
        ["VIN", "任务编码", "任务类型", "创建日期", "门店编码", "门店名称", "用车人名称", "用车人电话", "车主名称", "车主电话", "任务状态"],
        [[vin, "TK01", "首保提醒", "2026-12-30", "S001", "武汉测试中心", "王晓华", "13812345678", "李明轩", "13987654321", "待处理42010119900101123X"]],
        sheet_name="客户回访任务中心",
    )
    acc_xlsx = _make_wb(
        tmp_path / "acc.xlsx",
        ["派工单号", "维修状态", "门店编码", "门店名称", "大区", "进厂时间", "车牌号", "VIN码", "车系名称", "送修人", "送修人电话", "服务管家"],
        [["WO001", "维修中", "S001", "武汉测试中心", "华中", "2026-12-20 10:00:00", "鄂A00001", vin, "917", "王晓华", "13812345678", "张顾问"]],
    )
    ci_xlsx = _make_wb(
        tmp_path / "ci.xlsx",
        ["客户编号", "客户姓名", "联系电话", "客户类型", "性别", "客户属性", "证件类型", "客户地址"],
        [["CUST-0001", "王晓华", "13812345678", "个人", "男", "个人", "身份证", "武汉市东湖高新区 备联13987654321 证42010119900101123X"]],
    )

    dms_hub.publish_maintenance_reminders_xlsx(rem_xlsx, data_dir=hub_dir)
    dms_hub.publish_accident_orders_xlsx(acc_xlsx, data_dir=hub_dir)
    dms_hub.publish_owner_customer_info_xlsx(ci_xlsx, data_dir=hub_dir)
    dms_hub.update_catalog_entry(
        "maintenance_reminders",
        {"last_error": "同步失败 手机13812345678 身份证42010119900101123X"},
        data_dir=hub_dir,
    )

    cli = web_console.app.test_client()

    # JSON 预览接口 0 明文手机/身份证，且完整保留 VIN、姓名、车牌、地址主体
    for ds_id in ("maintenance_reminders", "accident_repair_orders", "owner_customer_info"):
        r = cli.get(f"/api/v1/datasets/{ds_id}")
        assert r.status_code == 200, ds_id
        txt = json.dumps(r.get_json(), ensure_ascii=False)
        assert not PLAIN_MOBILE_RE.search(txt), f"JSON 接口泄露明文手机: {ds_id}"
        assert not PLAIN_ID_RE.search(txt), f"JSON 接口泄露明文身份证: {ds_id}"
        assert "王晓华" in txt
        if ds_id != "owner_customer_info":
            assert vin in txt
        if ds_id == "owner_customer_info":
            assert "武汉市东湖高新区" in txt and "420101********123X" in txt and "139****4321" in txt

    # /api/status 与 /api/v1/catalog 的 last_error 同样强制脱敏
    for ep in ("/api/status", "/api/v1/catalog"):
        txt = json.dumps(cli.get(ep).get_json(), ensure_ascii=False)
        assert not PLAIN_MOBILE_RE.search(txt), ep
        assert not PLAIN_ID_RE.search(txt), ep
        assert "138****5678" in txt and "420101********123X" in txt

    # 浏览器下载 xlsx（无 service token）：脱敏手机号与身份证号，完整保留 VIN 与姓名
    dl_browser = cli.get("/api/v1/datasets/owner_customer_info/xlsx")
    assert dl_browser.status_code == 200
    dl_txt = _xlsx_text(dl_browser.data)
    assert "王晓华" in dl_txt and "武汉市东湖高新区" in dl_txt
    assert "138****5678" in dl_txt and "139****4321" in dl_txt and "420101********123X" in dl_txt
    assert not PLAIN_MOBILE_RE.search(dl_txt)
    assert not PLAIN_ID_RE.search(dl_txt)

    # 内部服务携带 X-MHero-Token 同步下载原表（供 m-hero-groups 计算 phone_hash）：保留原值
    dl_internal = cli.get("/api/v1/datasets/owner_customer_info/xlsx", headers={"X-MHero-Token": "internal-sync-token"})
    assert dl_internal.status_code == 200
    assert "13812345678" in _xlsx_text(dl_internal.data)
