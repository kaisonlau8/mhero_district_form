"""DMS 车主与车辆档案三表周度同步（车辆档案 / 客户信息 / 客户车辆关系）完整测试套件。

覆盖：
1. 三份 Excel 解析、0600 权限落盘、customer_vehicle_relations 向后兼容镜像、mhero_auth.store_groups 实时热重载；
2. Playwright 流程（导航 → 展开隐藏筛选 → Reset/重置 → 清空残留筛选 → Query/查询等待加载 → 导出捕获）mock 验证，及 DMS 10,000 行导出上限校验；
3. 周度组合同步（owner_archives）与同步后自动触发通知 m-hero-groups（POST /api/v1/owners/sync-from-dms，含鉴权头与失败不阻断落盘）；
4. Web 控制台导入接口（POST /api/v1/owners/import）、CLI 导入（sync_dms.py）、周度时刻表（MON@03:30）与 AGENTS.md 前端规范。
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import stat
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import openpyxl
import pytest

from mhero_auth import store_groups as sg


def _make_xlsx(path: Path, sheet_name: str, headers: list[str], rows: list[list[Any]]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name
    ws.append(headers)
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


def _make_vehicle_files_xlsx(path: Path, rows: list[list[Any]]) -> Path:
    headers = [
        "VIN", "车系", "售后车系", "车型", "基础车型名称", "车牌号",
        "车身颜色", "交付日期", "生产日期", "VIP属性", "VIP等级", "交付门店",
    ]
    return _make_xlsx(path, "车辆档案查询导出20261230", headers, rows)


def _make_customer_info_xlsx(path: Path, rows: list[list[Any]]) -> Path:
    headers = ["客户编号", "客户姓名", "联系电话", "客户类型", "性别", "客户属性", "证件类型", "客户地址"]
    return _make_xlsx(path, "客户档案20261230", headers, rows)


def _make_customer_vehicles_xlsx(path: Path, rows: list[list[Any]]) -> Path:
    headers = [
        "VIN", "车辆品牌", "售后车系", "车系名称", "车型名称", "销售车型", "车牌号",
        "用车人ID", "用车人姓名", "用车人电话", "所属门店编码", "所属门店名称",
        "交付门店编码", "交付门店名称", "车主姓名/企业名称", "车主电话", "车主ID",
        "数据类型", "VIP属性", "VIP等级", "异常车辆标签", "创建时间",
    ]
    return _make_xlsx(path, "客户车辆关系20261230", headers, rows)


def _write_groups(path: Path, payload: dict[str, Any]) -> None:
    time.sleep(0.02)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


@pytest.fixture(autouse=True)
def _reset_sg():
    sg.reset_cache()
    yield
    sg.reset_cache()


def test_parse_publish_permissions_and_live_store_groups_hotreload(tmp_path: Path, monkeypatch):
    """三表解析、0600 权限、向后兼容镜像及 store_groups 零重启热重载。"""
    import dms_hub
    import web_console

    monkeypatch.setenv("DMS_DISABLE_KEEPALIVE_WATCHDOG", "1")
    hub_dir = tmp_path / "hub"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    groups_file = tmp_path / "store_groups.json"
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(groups_file))

    c1, n1 = "MSCHUB002", "猛士汽车武汉光谷服务中心"
    c2, n2 = "MSCSHS012", "猛士汽车上海浦东零售中心"
    old_code, old_name = "MSDSHS002", "猛士上海交付服务中心（T）"
    v_code, v_name = "MSXN005", "猛士销售公司虚拟店"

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

    vf_xlsx = _make_vehicle_files_xlsx(
        tmp_path / "车辆档案20261230.xlsx",
        [
            ["ldp917owner000001", "M817", "M817", "猛士M817 Max(2025款)", "2025款PHEV", "鄂A00001", "格宗黑", "2026-12-20 00:00:00.0", "2026-12-01", "战略合作伙伴", "S", old_name],
            ["LDP917OWNER000002", "917", "917", "增程版", "2023款 REV", "", "秦岭绿", "", "2026-11-15", "", "", v_name],
        ],
    )
    ci_xlsx = _make_customer_info_xlsx(
        tmp_path / "客户信息20261230.xlsx",
        [
            ["100000000000000001", "测试个人", "138****0001", "个人", "男", "猛士客户", "身份证", "测试市测试区"],
            ["100000000000000002", "测试企业", "139****0002", "企业", "", "猛士客户", "", ""],
        ],
    )
    cv_xlsx = _make_customer_vehicles_xlsx(
        tmp_path / "客户车辆关系20261230.xlsx",
        [
            [
                "ldp917owner000001", "猛士", "M817", "M817", "2025款PHEV", "猛士M817 Max", "鄂A00001",
                "100000000000000001", "测试用车人", "138****0001", old_code, old_name,
                old_code, old_name, "测试个人", "13800000001", "100000000000000001",
                "客户", "战略合作伙伴", "S", "", "2026-12-20",
            ],
            [
                "LDP917OWNER000002", "猛士", "917", "917", "2023款 REV", "增程版", "",
                "", "", "", v_code, v_name,
                v_code, v_name, "测试试驾", "13900000002", "100000000000000002",
                "试驾车", "", "", "Beta车", "2026-11-20",
            ],
        ],
    )

    m_vf = dms_hub.publish_owner_vehicle_files_xlsx(vf_xlsx)
    m_ci = dms_hub.publish_owner_customer_info_xlsx(ci_xlsx)
    m_cv = dms_hub.publish_owner_customer_vehicles_xlsx(cv_xlsx)

    assert m_vf["record_count"] == 2
    assert m_ci["record_count"] == 2
    assert m_cv["record_count"] == 2

    # 所有 3 套 .xlsx / .json 与向后兼容镜像均已 0600 权限落盘
    for fname in (
        "owner_vehicle_files_latest.xlsx",
        "owner_vehicle_files.json",
        "owner_customer_info_latest.xlsx",
        "owner_customer_info.json",
        "owner_customer_vehicles_latest.xlsx",
        "owner_customer_vehicles.json",
        "customer_vehicle_relations_latest.xlsx",
    ):
        p = hub_dir / fname
        assert p.is_file(), f"missing {fname}"
        assert stat.S_IMODE(p.stat().st_mode) == 0o600, f"{fname} mode must be 0600"

    client = web_console.app.test_client()

    # 校验初始接口数据：old_name -> c1(华中区)，交付日期去尾 .0，non_store 标记准确
    vf_resp = client.get("/api/v1/datasets/owner_vehicle_files").get_json()
    assert vf_resp["ok"] is True and vf_resp["record_count"] == 2
    vf_by_vin = {r["vin"]: r for r in vf_resp["records"]}
    assert vf_by_vin["LDP917OWNER000001"]["delivery_date"] == "2026-12-20 00:00:00"
    assert vf_by_vin["LDP917OWNER000001"]["delivery_store_code"] == c1
    assert vf_by_vin["LDP917OWNER000001"]["delivery_store_name"] == n1
    assert vf_by_vin["LDP917OWNER000001"]["raw_delivery_store_name"] == old_name
    assert vf_by_vin["LDP917OWNER000001"]["region"] == "华中区"
    assert vf_by_vin["LDP917OWNER000002"]["store_mapping_status"] == "non_store"

    ci_resp = client.get("/api/v1/datasets/owner_customer_info").get_json()
    assert ci_resp["ok"] is True and ci_resp["record_count"] == 2
    assert ci_resp["records"][0]["customer_type"] == "个人"

    cv_resp = client.get("/api/v1/datasets/owner_customer_vehicles").get_json()
    cv_by_vin = {r["vin"]: r for r in cv_resp["records"]}
    assert cv_by_vin["LDP917OWNER000001"]["store_code"] == c1
    assert cv_by_vin["LDP917OWNER000001"]["store_name"] == n1
    assert cv_by_vin["LDP917OWNER000001"]["raw_store_code"] == old_code
    assert cv_by_vin["LDP917OWNER000001"]["region"] == "华中区"
    assert cv_by_vin["LDP917OWNER000002"]["store_mapping_status"] == "non_store"
    assert cv_by_vin["LDP917OWNER000002"]["abnormal_tag"] == "Beta车"

    # 隐私加固校验：落盘 JSON 与 API 返回绝不含任何 11 位明文手机号，仅输出 owner_phone_sha256
    plain_phone_re = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
    assert "owner_phone" not in cv_by_vin["LDP917OWNER000001"]
    assert cv_by_vin["LDP917OWNER000001"]["owner_phone_sha256"] == hashlib.sha256(b"13800000001").hexdigest()
    assert cv_by_vin["LDP917OWNER000002"]["owner_phone_sha256"] == hashlib.sha256(b"13900000002").hexdigest()
    for fname in ("owner_vehicle_files.json", "owner_customer_info.json", "owner_customer_vehicles.json"):
        raw_txt = (hub_dir / fname).read_text(encoding="utf-8")
        assert not plain_phone_re.search(raw_txt), f"发现明文手机号残留: {fname}"
    for ds_id in ("owner_vehicle_files", "owner_customer_info", "owner_customer_vehicles", "customer_vehicle_relations"):
        resp_txt = client.get(f"/api/v1/datasets/{ds_id}").get_data(as_text=True)
        assert not plain_phone_re.search(resp_txt), f"API 返回含明文手机号: {ds_id}"

    # 读取期兜底：即使磁盘上存在旧格式含明文 owner_phone 的 JSON，接口读取时也立即剥离并转为 SHA-256
    legacy_json_path = hub_dir / "owner_customer_vehicles.json"
    legacy_blob = json.loads(legacy_json_path.read_text(encoding="utf-8"))
    legacy_blob["records"][0]["owner_phone"] = "13800000001"
    legacy_blob["records"][0].pop("owner_phone_sha256", None)
    legacy_json_path.write_text(json.dumps(legacy_blob, ensure_ascii=False), encoding="utf-8")
    scrubbed_txt = client.get("/api/v1/datasets/owner_customer_vehicles").get_data(as_text=True)
    assert not plain_phone_re.search(scrubbed_txt)
    scrubbed_rec = next(r for r in json.loads(scrubbed_txt)["records"] if r["vin"] == "LDP917OWNER000001")
    assert "owner_phone" not in scrubbed_rec
    assert scrubbed_rec["owner_phone_sha256"] == hashlib.sha256(b"13800000001").hexdigest()
    # 恢复干净落盘
    dms_hub.publish_owner_customer_vehicles_xlsx(cv_xlsx)

    # 向后兼容 xlsx 下载入口
    for ds_id in ("owner_vehicle_files", "owner_customer_info", "owner_customer_vehicles", "customer_vehicle_relations"):
        dl = client.get(f"/api/v1/datasets/{ds_id}/xlsx")
        assert dl.status_code == 200 and dl.data[:2] == b"PK"

    # 热更新 store_groups.json：将 old_name 改绑到 c2（上海 / 华东区），零重启立即生效！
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
    vf_resp2 = client.get("/api/v1/datasets/owner_vehicle_files").get_json()
    rec_vf2 = next(r for r in vf_resp2["records"] if r["vin"] == "LDP917OWNER000001")
    assert rec_vf2["delivery_store_code"] == c2
    assert rec_vf2["delivery_store_name"] == n2
    assert rec_vf2["region"] == "华东区"

    cv_resp2 = client.get("/api/v1/datasets/owner_customer_vehicles").get_json()
    rec_cv2 = next(r for r in cv_resp2["records"] if r["vin"] == "LDP917OWNER000001")
    assert rec_cv2["store_code"] == c2
    assert rec_cv2["delivery_store_code"] == c2
    assert rec_cv2["region"] == "华东区"

    # 畸形文件不得破坏已有有效快照
    bad = _make_xlsx(tmp_path / "bad_vf.xlsx", "Sheet1", ["错误列"], [["x"]])
    with pytest.raises(ValueError, match="缺少必要列"):
        dms_hub.publish_owner_vehicle_files_xlsx(bad)
    assert dms_hub.read_dataset_json("owner_vehicle_files")["record_count"] == 2


def test_crawler_reset_clear_query_export_order_and_row_cap(tmp_path: Path, monkeypatch):
    """验证 Playwright 抓取器严格按「导航 → 展开 → 重置/清空筛选 → 查询等待 → 导出 → 校验」执行并兼容 10,000 行上限。"""
    import crawl_owner_archives as coa

    steps: list[str] = []
    out_dir = tmp_path / "dl"
    out_dir.mkdir()

    class _FakeLocator:
        def count(self):
            return 0

    class _FakePage:
        url = "https://m-dms.dfmc.com.cn/#/aftermarketMange/customerManagement/vehicleFileQuery"

        def locator(self, _sel):
            return _FakeLocator()

        def wait_for_timeout(self, _ms):
            return None

        def evaluate(self, script: str):
            if script == coa._EXPAND_MORE_JS:
                steps.append("expand_more")
                return "Open more"
            if script == coa._CLICK_RESET_JS:
                steps.append("reset")
                return "Reset"
            if script == coa._CLEAR_RESIDUAL_FILTERS_JS:
                steps.append("clear_filters")
                return {"cleared": 0, "residual": []}
            if script == coa._CLICK_QUERY_JS:
                steps.append("query")
                return "Query"
            if script == coa._READ_PAGE_STATE_JS:
                steps.append("wait_state")
                return {"totalText": "Total 2", "rows": 2, "loading": False}
            if script == coa._CLICK_EXPORT_JS:
                steps.append("export")
                # 模拟浏览器下载落盘
                _make_vehicle_files_xlsx(
                    out_dir / "raw_download.xlsx",
                    [
                        ["LDP917MOCK0000001", "M817", "M817", "Max", "PHEV", "", "黑", "2026-12-01", "2026-11-01", "", "", "武汉店"],
                        ["LDP917MOCK0000002", "917", "917", "增程版", "REV", "", "绿", "2026-12-02", "2026-11-02", "", "", "上海店"],
                    ],
                )
                return "导出"
            return ""

    class _FakeCDP:
        def send(self, method: str, params: dict[str, Any]):
            if method == "Browser.setDownloadBehavior":
                steps.append("cdp_download_dir")

    monkeypatch.setattr(coa, "goto_dms_route", lambda page, route, timeout_ms=60000: steps.append(f"goto:{route}"))
    # 缩短稳定文件等待时间让单测瞬时完成
    orig_sleep = coa.time.sleep
    monkeypatch.setattr(coa.time, "sleep", lambda _s: orig_sleep(0.01))
    # 模拟时间推进（避免 click_export_and_capture 等满 2 秒）
    real_mono = time.monotonic
    t_offset = [0.0]

    def _fast_mono():
        t_offset[0] += 1.2
        return real_mono() + t_offset[0]

    monkeypatch.setattr(coa.time, "monotonic", _fast_mono)

    res = coa._export_one_on_page(
        _FakePage(),
        _FakeCDP(),
        "owner_vehicle_files",
        out_dir,
        dry_run=False,
        timeout_seconds=60,
    )
    assert res["status"] == "ok"
    assert res["totalRows"] == 2
    assert res["verified"]["ok"] is True
    assert Path(res["file"]).is_file()
    assert stat.S_IMODE(Path(res["file"]).stat().st_mode) == 0o600
    # 严格顺序检查：goto -> expand -> reset -> clear_filters -> query -> wait_state -> cdp -> export
    assert steps[0] == "goto:/aftermarketMange/customerManagement/vehicleFileQuery"
    assert steps.index("reset") < steps.index("clear_filters") < steps.index("query") < steps.index("export")

    # 校验客户信息 10,000 行 DMS 导出上限逻辑
    ci_small = _make_customer_info_xlsx(
        tmp_path / "ci_cap.xlsx",
        [[f"10000000000000{i:04d}", f"客户{i}", "138****0000", "个人", "男", "猛士客户", "身份证", ""] for i in range(100)],
    )
    # 列表 19548 行但只导出了 100 行 (< min(19548, 10000)*0.95) -> 判定不完整
    v_bad = coa.verify_owner_dataset_xlsx("owner_customer_info", ci_small, expect_rows=19548)
    assert v_bad["ok"] is False
    assert v_bad["effective_expect"] == 10000
    # 列表 100 行导出了 100 行 -> 通过
    v_ok = coa.verify_owner_dataset_xlsx("owner_customer_info", ci_small, expect_rows=100)
    assert v_ok["ok"] is True


def test_owner_archives_bundle_sync_triggers_groups_callback_and_tolerates_failure(tmp_path: Path, monkeypatch):
    """三表周度组合同步成功后自动 POST /api/v1/owners/sync-from-dms（带鉴权头），回调失败不阻断 DMS 落盘。"""
    import dms_hub

    hub_dir = tmp_path / "hub_bundle"
    root = tmp_path / "plugin_bundle"
    root.mkdir()
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    received: list[dict[str, Any]] = []

    class _Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            received.append(
                {
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "x_token": self.headers.get("X-MHero-Token"),
                    "body": body,
                }
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": True, "owners_reset": True}).encode("utf-8"))

        def log_message(self, *_args):
            return None

    srv = HTTPServer(("127.0.0.1", 0), _Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    try:
        tok = "test-groups-sync-token-abc123"
        monkeypatch.setenv("MHERO_GROUPS_URL", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("MHERO_GROUPS_TOKEN", tok)
        monkeypatch.delenv("MHERO_GROUPS_NOTIFY_DISABLE", raising=False)

        def fake_crawl_owner(ds_id: str, *, output_dir=None, schedule_id=None, plugin_root=None):
            od = Path(output_dir)
            od.mkdir(parents=True, exist_ok=True)
            if ds_id == "owner_vehicle_files":
                f = _make_vehicle_files_xlsx(
                    od / "车辆档案_test.xlsx",
                    [["LDP917SYNC0000001", "M817", "M817", "Max", "PHEV", "鄂A11111", "黑", "2026-12-25", "2026-12-01", "", "", "武汉光谷店"]],
                )
            elif ds_id == "owner_customer_info":
                f = _make_customer_info_xlsx(
                    od / "客户信息_test.xlsx",
                    [["100000000000000010", "张测试", "138****1111", "个人", "男", "猛士客户", "身份证", "武汉"]],
                )
            else:
                f = _make_customer_vehicles_xlsx(
                    od / "客户车辆关系_test.xlsx",
                    [[
                        "LDP917SYNC0000001", "猛士", "M817", "M817", "PHEV", "Max", "鄂A11111",
                        "100000000000000010", "张测试", "138****1111", "MSCHUB002", "武汉光谷店",
                        "MSCHUB002", "武汉光谷店", "张测试", "13800138111", "100000000000000010",
                        "客户", "", "", "", "2026-12-25",
                    ]],
                )
            return {"status": "ok", "file": str(f), "dataset": ds_id}

        res = dms_hub.sync_dataset(
            "owner_archives",
            schedule_id="owner-archives-weekly",
            plugin_root=root,
            crawl_owner_fn=fake_crawl_owner,
            notify_groups=True,
        )
        assert res["ok"] is True
        assert res["groups_notify"]["ok"] is True
        assert len(received) == 1
        req_info = received[0]
        assert req_info["path"] == "/api/v1/owners/sync-from-dms"
        assert req_info["auth"] == f"Bearer {tok}"
        assert req_info["x_token"] == tok
        assert req_info["body"]["reset"] is True
        assert req_info["body"]["source"] == "dms-weekly"
        assert set(req_info["body"]["files"].keys()) == {"vehicle_files", "customer_info", "customer_vehicles"}
        for p in req_info["body"]["files"].values():
            assert Path(p).is_file()
    finally:
        srv.shutdown()

    # 回调目标不可达时：告警不阻断 DMS 落盘，sync_dataset 仍返回 ok=True 且三表文件完整
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:1")
    res_fail_notify = dms_hub.sync_dataset(
        "owner_archives",
        plugin_root=root,
        crawl_owner_fn=fake_crawl_owner,
        notify_groups=True,
    )
    assert res_fail_notify["ok"] is True
    assert res_fail_notify["groups_notify"]["ok"] is False
    assert (hub_dir / "owner_vehicle_files_latest.xlsx").is_file()
    assert (hub_dir / "owner_customer_info_latest.xlsx").is_file()
    assert (hub_dir / "owner_customer_vehicles_latest.xlsx").is_file()


def test_web_import_endpoint_cli_import_schedule_weekday_and_dashboard_copy(tmp_path: Path, monkeypatch):
    """验证 /api/v1/owners/import、sync_dms.py CLI 导入、周度时刻表仅周一触发及控制台界面规范。"""
    import dfmc_browser_utils as b_utils
    import dms_hub
    import sync_dms
    import web_console

    monkeypatch.setenv("DMS_DISABLE_KEEPALIVE_WATCHDOG", "1")
    hub_dir = tmp_path / "hub_web"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))
    monkeypatch.setenv("MHERO_GROUPS_NOTIFY_DISABLE", "1")

    vf_path = _make_vehicle_files_xlsx(
        tmp_path / "vf.xlsx",
        [["LDP917WEB00000001", "M817", "M817", "Max", "PHEV", "沪A00001", "黑", "2026-12-28", "2026-12-01", "", "", "上海店"]],
    )
    ci_path = _make_customer_info_xlsx(
        tmp_path / "ci.xlsx",
        [["200000000000000001", "李测试", "139****2222", "个人", "女", "猛士客户", "身份证", "上海"]],
    )
    cv_path = _make_customer_vehicles_xlsx(
        tmp_path / "cv.xlsx",
        [[
            "LDP917WEB00000001", "猛士", "M817", "M817", "PHEV", "Max", "沪A00001",
            "200000000000000001", "李测试", "139****2222", "MSCSHS012", "上海店",
            "MSCSHS012", "上海店", "李测试", "13900139222", "200000000000000001",
            "客户", "", "", "", "2026-12-28",
        ]],
    )

    # 1) CLI 导入
    rc = sync_dms.main([
        "--import-vehicle-files", str(vf_path),
        "--import-customer-info", str(ci_path),
        "--import-customer-vehicles", str(cv_path),
        "--no-notify-groups",
    ])
    assert rc == 0
    assert dms_hub.read_dataset_json("owner_vehicle_files")["record_count"] == 1
    assert dms_hub.read_dataset_json("owner_customer_info")["record_count"] == 1
    assert dms_hub.read_dataset_json("owner_customer_vehicles")["record_count"] == 1

    # 2) Web POST /api/v1/owners/import（含无效文件拦截与正常三表上传）
    client = web_console.app.test_client()
    assert client.post("/api/v1/owners/import").status_code == 400
    bad_resp = client.post(
        "/api/v1/owners/import",
        data={"vehicle_files": (io.BytesIO(b"not-an-xlsx"), "bad.xlsx")},
        content_type="multipart/form-data",
    )
    assert bad_resp.status_code == 400

    ok_resp = client.post(
        "/api/v1/owners/import",
        data={
            "vehicle_files": (io.BytesIO(vf_path.read_bytes()), "车辆档案.xlsx"),
            "customer_info": (io.BytesIO(ci_path.read_bytes()), "客户信息.xlsx"),
            "customer_vehicles": (io.BytesIO(cv_path.read_bytes()), "客户车辆关系.xlsx"),
            "notify_groups": "0",
        },
        content_type="multipart/form-data",
    )
    assert ok_resp.status_code == 200
    body = ok_resp.get_json()
    assert body["ok"] is True
    assert set(body["published"].keys()) == {"owner_vehicle_files", "owner_customer_info", "owner_customer_vehicles"}

    # 3) 周度时刻表仅周一 03:30 生效，周二 03:30 不误阻断保活
    sess_root = tmp_path / "sess_root"
    sess_root.mkdir()
    monkeypatch.setenv("DFMC_DMS_SESSION_HOME", str(sess_root))
    tz = ZoneInfo("Asia/Shanghai")
    mon_0328 = datetime(2026, 12, 28, 3, 28, 0, tzinfo=tz)  # Monday
    tue_0328 = datetime(2026, 12, 29, 3, 28, 0, tzinfo=tz)  # Tuesday
    assert "owner-archives-weekly" in (b_utils.refresh_block_reason(sess_root, now=mon_0328) or "")
    assert b_utils.refresh_block_reason(sess_root, now=tue_0328) is None

    # 4) 控制台页面文案与控件红线校验
    monkeypatch.setattr(web_console, "_browser_ok", lambda: (True, {"startedAt": "2026-12-30T08:00:00"}))
    monkeypatch.setattr(
        web_console,
        "_get_keepalive_info",
        lambda _b=None: {"running": True, "need_login": False, "next_refresh_at_epoch": 1999999999, "seconds_left": 200, "session_monitor": {}},
    )
    html = client.get("/").get_data(as_text=True)
    visible = html.split("<body", 1)[1].split("<script>", 1)[0]
    for required in ("车辆档案", "客户信息", "客户车辆关系", "每周一 03:30", "自动同步周期", "导入本地表格"):
        assert required in visible
    for forbidden in ("Playwright", "Chromium", "爬虫", "爬取", "JSON", "SQLite", "▼", "▾", "数据中台", "cron", "slug", "同步车主与车辆三表", "立即同步"):
        assert forbidden not in visible
