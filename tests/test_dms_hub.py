"""DMS 数据中台（DMS 数据同步控制台）核心功能、接口鉴权、边界条件与 UI 文案测试。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

import openpyxl
import pytest


def _make_reminder_xlsx(path: Path, rows: list[list]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "客户回访任务中心"
    ws.append(
        [
            "VIN",
            "任务编码",
            "任务类型",
            "创建日期",
            "区域",
            "门店编码",
            "门店名称",
            "任务状态",
            "用车人名称",
            "用车人电话",
            "车主名称",
            "车主电话",
        ]
    )
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


def _make_accident_xlsx(path: Path, rows: list[list]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "维修工单"
    ws.append(
        [
            "派工单号",
            "门店编码",
            "门店名称",
            "大区",
            "维修状态",
            "服务管家",
            "到店时间",
            "预计交车时间",
            "质检时间",
            "结算时间",
            "收款时间",
            "离店时间",
            "车牌号",
            "VIN码",
            "车系名称",
            "送修人",
            "送修人电话",
        ]
    )
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


def _make_simple_xlsx(path: Path, headers: list[str], rows: list[list]) -> Path:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(headers)
    for r in rows:
        ws.append(r)
    wb.save(path)
    return path


def test_parse_and_publish_maintenance_reminders_and_edge_cases(tmp_path: Path, monkeypatch):
    import dms_hub

    hub_dir = tmp_path / "hub"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    xlsx = _make_reminder_xlsx(
        tmp_path / "保养提醒任务列表20261229_083000.xlsx",
        [
            [
                "ldp91700000000001",
                "TK001",
                "首保招揽",
                datetime(2026, 12, 28, 10, 30, 0),
                "华中区",
                "MSCHUB002",
                "武汉光谷店",
                "待跟进",
                "张三",
                13800138001.0,
                "张三",
                "13800138001",
            ],
            ["", "TK_SKIP_EMPTY_VIN", "首保招揽", "2026-12-28", "", "", "", "", "", "", "", ""],
        ],
    )
    meta = dms_hub.publish_maintenance_reminders_xlsx(xlsx)
    assert meta["status"] == "ok"
    assert meta["record_count"] == 1
    assert (hub_dir / "maintenance_reminders_latest.xlsx").is_file()

    payload = dms_hub.read_dataset_json("maintenance_reminders")
    assert payload is not None
    assert payload["record_count"] == 1
    rec = payload["records"][0]
    assert rec["vin"] == "LDP91700000000001"
    assert rec["driver_name"] == "张三"
    assert rec["owner_name"] == "张三"
    assert rec["driver_phone"] == "138****8001"
    assert rec["owner_phone"] == "138****8001"
    assert rec["created_at"] == "2026-12-28 10:30:00"

    # 畸形文件（缺少必填列）不得覆盖中台既有有效数据
    bad_xlsx = _make_simple_xlsx(tmp_path / "bad.xlsx", ["错误列A", "错误列B"], [["1", "2"]])
    with pytest.raises(ValueError, match="缺少必要列"):
        dms_hub.publish_maintenance_reminders_xlsx(bad_xlsx)
    still_good = dms_hub.read_dataset_json("maintenance_reminders")
    assert still_good["record_count"] == 1


def test_parse_and_publish_accident_orders_filters_cancelled_and_handles_empty(tmp_path: Path, monkeypatch):
    import dms_hub

    hub_dir = tmp_path / "hub"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    xlsx = _make_accident_xlsx(
        tmp_path / "maintenance_orders_2026-12-29.xlsx",
        [
            [
                "RO001",
                "MSCHUB002",
                "武汉光谷店",
                "华中区",
                "维修中",
                "李管家",
                "2026-12-20 09:00:00",
                "2026-12-30",
                None,
                None,
                None,
                None,
                "鄂A12345",
                "LDP917ACC00000001",
                "M817",
                "王先生",
                13900139000.0,
            ],
            [
                "RO002_CANCEL",
                "MSCHUB002",
                "武汉光谷店",
                "华中区",
                "已作废",
                "李管家",
                "2026-12-19",
                None,
                None,
                None,
                None,
                None,
                "",
                "LDP917ACC00000002",
                "M817",
                "",
                "",
            ],
            [
                "RO003_DONE",
                "MSCGDS001",
                "广州店",
                "华南区",
                "已交车",
                "赵管家",
                "2026-12-25",
                "2026-12-27",
                "2026-12-27",
                "2026-12-27",
                "2026-12-27",
                "2026-12-27",
                "粤A88888",
                "LDP917ACC00000003",
                "917",
                "刘女士",
                "13700137000",
            ],
        ],
    )
    meta = dms_hub.publish_accident_orders_xlsx(xlsx, as_of_date="2026-12-29")
    assert meta["record_count"] == 2
    data = dms_hub.read_dataset_json("accident_repair_orders")
    assert data["total_records"] == 2
    by_no = {r["repair_order_no"]: r for r in data["records"]}
    assert "RO002_CANCEL" not in by_no
    assert by_no["RO001"]["days_in_shop"] == 9
    assert by_no["RO001"]["is_qc_completed"] is False
    assert by_no["RO001"]["sender_name"] == "王先生"
    assert by_no["RO001"]["sender_phone"] == "139****9000"
    assert by_no["RO003_DONE"]["sender_phone"] == "137****7000"
    assert by_no["RO003_DONE"]["current_stage"] == "维修完成"
    assert by_no["RO003_DONE"]["is_qc_completed"] is True

    # 空工单表（表头合法，0 条数据行）
    empty_xlsx = _make_accident_xlsx(tmp_path / "maintenance_orders_empty.xlsx", [])
    meta_empty = dms_hub.publish_accident_orders_xlsx(empty_xlsx, as_of_date="2026-12-29")
    assert meta_empty["record_count"] == 0
    assert dms_hub.read_dataset_json("accident_repair_orders")["records"] == []


def test_publish_from_district_download_and_store_regions(tmp_path: Path, monkeypatch):
    import dms_hub

    hub_dir = tmp_path / "hub"
    dl_dir = tmp_path / "download"
    dl_dir.mkdir()
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    _make_reminder_xlsx(
        dl_dir / "保养提醒任务列表20261229_083009.xlsx",
        [["LDP91700000000009", "TK900", "首保", "2026-12-29 08:00:00", "华东区", "MSCSHS001", "上海店", "待回访", "", "", "", ""]],
    )
    for prefix in ("门店备件库存导出", "首保实施率", "二保实施率", "新保投保率", "去年同期交付未新保车辆", "续保投保率"):
        _make_simple_xlsx(dl_dir / f"{prefix}20261229_083020.xlsx", ["门店编码", "数值"], [["MSCSHS001", 100]])

    rdb_path = tmp_path / "reportdb.sqlite3"
    monkeypatch.setenv("REPORTDB_PATH", str(rdb_path))
    conn = sqlite3.connect(rdb_path)
    conn.execute("CREATE TABLE stores (code TEXT PRIMARY KEY, region TEXT, active INTEGER)")
    conn.execute("INSERT INTO stores VALUES ('MSCSHS001', '华东区', 1)")
    conn.commit()
    conn.close()

    res = dms_hub.publish_from_district_download(dl_dir, plugin_root=tmp_path)
    assert res["ok"] is True
    cat = dms_hub.load_catalog()
    for ds_id in (
        "maintenance_reminders",
        "spare_parts_stock",
        "first_maintenance",
        "second_maintenance",
        "new_insurance",
        "uninsured_last_year",
        "renewal_insurance",
        "store_regions",
    ):
        assert cat["datasets"][ds_id]["ready"] is True

    sr = dms_hub.read_dataset_json("store_regions")
    assert sr["regions"] == {"MSCSHS001": "华东区"}


def test_sync_dataset_retries_recoverable_failure_and_reuses_fresh(tmp_path: Path, monkeypatch):
    import dms_hub

    hub_dir = tmp_path / "hub"
    root = tmp_path / "plugin"
    root.mkdir()
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    calls = {"accident": 0, "recover": 0}

    def fake_crawl_accident(*, days=30, output_dir=None, schedule_id=None, plugin_root=None):
        calls["accident"] += 1
        if calls["accident"] == 1:
            return {"status": "fatal_error", "error": "TimeoutError: waiting for section.mixButton"}
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        f = _make_accident_xlsx(
            out / "maintenance_orders_2026-12-29.xlsx",
            [["RO100", "MSCHUB002", "武汉店", "华中区", "接车", "张", "2026-12-26", "", "", "", "", "", "", "VIN100", "917", "", ""]],
        )
        return {"status": "ok", "file": str(f)}

    def fake_recover(_root):
        calls["recover"] += 1
        return {"ok": True, "action": "refresh_dashboard", "status": "logged_in", "detail": "ok"}

    res1 = dms_hub.sync_dataset(
        "accident_repair_orders",
        plugin_root=root,
        max_attempts=2,
        retry_backoff_seconds=0,
        recover=fake_recover,
        crawl_accident_fn=fake_crawl_accident,
    )
    assert res1["ok"] is True
    assert calls == {"accident": 2, "recover": 1}

    # 在新鲜期（60 分钟）内再次请求，应直接复用而不重复访问 DMS
    res2 = dms_hub.sync_dataset(
        "accident_repair_orders",
        if_stale_minutes=60.0,
        plugin_root=root,
        crawl_accident_fn=lambda **kw: (_ for _ in ()).throw(AssertionError("should reuse fresh")),
    )
    assert res2["ok"] is True
    assert res2["reused_fresh"] is True


def test_web_console_v1_api_auth_and_clean_ui_copy(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("DMS_DISABLE_KEEPALIVE_WATCHDOG", "1")
    hub_dir = tmp_path / "hub"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    import dms_hub
    import web_console

    _make_reminder_xlsx(
        tmp_path / "rem.xlsx",
        [["LDP91700000000088", "TK888", "首保", "2026-12-29 08:30:00", "华南区", "MSCGDS001", "深圳店", "待跟进", "", "", "", ""]],
    )
    dms_hub.publish_maintenance_reminders_xlsx(tmp_path / "rem.xlsx")

    monkeypatch.setattr(web_console, "_browser_ok", lambda: (True, {"pid": 999, "port": 9222, "startedAt": "2026-12-29T08:00:00"}))
    monkeypatch.setattr(
        web_console,
        "_get_keepalive_info",
        lambda _b=None: {
            "running": True,
            "need_login": False,
            "next_refresh_at_epoch": 1999999999,
            "seconds_left": 240,
            "session_monitor": {"current": {"status": "logged_in"}, "today": {"logoutEvents": 0}, "recent": []},
        },
    )

    client = web_console.app.test_client()

    # 1. /healthz 公开探活
    hz = client.get("/healthz")
    assert hz.status_code == 200
    hz_json = hz.get_json()
    assert hz_json["ok"] is True
    assert hz_json["service"] == "dms-data-hub"
    assert hz_json["datasets"]["maintenance_reminders"]["ready"] is True

    # 2. /api/v1/* 数据读取与工作簿下载
    cat = client.get("/api/v1/catalog").get_json()
    assert cat["ok"] is True
    assert cat["datasets"]["maintenance_reminders"]["record_count"] == 1

    ds_resp = client.get("/api/v1/datasets/maintenance_reminders")
    assert ds_resp.status_code == 200
    assert ds_resp.get_json()["records"][0]["task_code"] == "TK888"

    xlsx_resp = client.get("/api/v1/datasets/maintenance_reminders/xlsx")
    assert xlsx_resp.status_code == 200
    assert xlsx_resp.data[:2] == b"PK"

    assert client.get("/api/v1/datasets/nonexistent").status_code == 404
    assert client.post("/api/v1/sync", json={"dataset": "invalid_ds"}).status_code == 400

    # 3. 同步接口（wait=True）
    monkeypatch.setattr(
        web_console,
        "sync_dataset",
        lambda ds, **kw: {"ok": True, "dataset": ds, "meta": {"record_count": 5}},
    )
    sync_resp = client.post("/api/v1/sync", json={"dataset": "accident_repair_orders", "wait": True, "days": 30})
    assert sync_resp.status_code == 200
    assert sync_resp.get_json()["ok"] is True

    # 4. 页面 UI 文案与控件规范校验（AGENTS.md 硬约束）
    html = client.get("/").get_data(as_text=True)
    visible = html.split("<body", 1)[1].split("<script>", 1)[0]
    for forbidden in (
        "Playwright",
        "Chromium",
        "Google Chrome for Testing",
        "爬虫",
        "爬取",
        "JSON",
        "SQLite",
        "<td>PID</td>",
        "连接端口",
        "（系统自动同步）",
        "数据中台",
        "供 VIP",
        "供各系统",
        "▼",
        "▾",
    ):
        assert forbidden not in visible
    assert "DMS 数据同步控制台" in visible
    assert "保养提醒任务" in visible
    assert "事故维修工单" in visible
    assert "客户车辆关系" in visible
    assert 'class="ant-select"' in visible

    # 5. 开启 SSO 鉴权后，未携带凭证拒绝访问 /api/v1/*，携带服务令牌正常放行
    from mhero_auth.core import AuthConfig

    tok = "svc-secret-token-for-dms-hub-test-123456"
    live_auth = web_console.app.extensions["mhero_auth"]
    strict_cfg = AuthConfig(
        app_name="district",
        mode="on",
        issuer="https://idp.example.test",
        client_id="cid",
        client_secret="csec",
        base_url="http://127.0.0.1:9003",
        session_secret="s" * 40,
        public_get_paths=["/healthz", "/static/brand/*", "/favicon.ico"],
        service_tokens={tok: ("vip-client", "admin")},
    )
    monkeypatch.setattr(live_auth, "cfg", strict_cfg)
    assert client.get("/healthz").status_code == 200
    assert client.get("/api/v1/datasets/maintenance_reminders", headers={"Accept": "application/json"}).status_code == 401
    authed = client.get(
        "/api/v1/datasets/maintenance_reminders",
        headers={"Accept": "application/json", "X-MHero-Token": tok},
    )
    assert authed.status_code == 200
    assert authed.get_json()["record_count"] == 1
    authed_sync = client.post(
        "/api/v1/sync",
        json={"dataset": "maintenance_reminders", "wait": True},
        headers={"X-MHero-Token": tok},
    )
    assert authed_sync.status_code == 200


def test_real_http_end_to_end_midplatform_distribution(tmp_path: Path, monkeypatch):
    """启动真实 Werkzeug HTTP 服务，验证下游仅通过 HTTP + 服务令牌也能触发同步并拉取中台数据。"""
    import socket
    import threading
    import urllib.error
    import urllib.request
    from werkzeug.serving import make_server

    monkeypatch.setenv("DMS_DISABLE_KEEPALIVE_WATCHDOG", "1")
    hub_dir = tmp_path / "hub_e2e"
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    import dms_hub
    import web_console
    from mhero_auth.core import AuthConfig

    tok = "e2e-dms-midplatform-service-token-987654321"
    live_auth = web_console.app.extensions["mhero_auth"]
    strict_cfg = AuthConfig(
        app_name="district",
        mode="on",
        issuer="https://idp.example.test",
        client_id="cid",
        client_secret="csec",
        base_url="http://127.0.0.1:9003",
        session_secret="k" * 40,
        public_get_paths=["/healthz", "/static/brand/*", "/favicon.ico"],
        service_tokens={tok: ("downstream-client", "admin")},
    )
    monkeypatch.setattr(live_auth, "cfg", strict_cfg)

    def fake_crawl_reminders(*, output_dir=None, schedule_id=None, plugin_root=None):
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        f = _make_reminder_xlsx(
            out / "保养提醒任务列表_e2e.xlsx",
            [["LDP917E2E00000001", "TK_E2E_1", "首保", "2026-12-29 09:00:00", "华中区", "MSCHUB002", "武汉店", "待回访", "", "", "", ""]],
        )
        return {"status": "ok", "file": str(f)}

    def fake_crawl_accident(*, days=30, output_dir=None, schedule_id=None, plugin_root=None):
        out = Path(output_dir)
        out.mkdir(parents=True, exist_ok=True)
        f = _make_accident_xlsx(
            out / "maintenance_orders_e2e.xlsx",
            [["RO_E2E_1", "MSCHUB002", "武汉店", "华中区", "维修中", "张", "2026-12-20", "", "", "", "", "", "", "LDP917E2E00000002", "917", "", ""]],
        )
        return {"status": "ok", "file": str(f)}

    real_sync = dms_hub.sync_dataset

    def injected_sync(ds, **kw):
        return real_sync(
            ds,
            crawl_reminders_fn=fake_crawl_reminders,
            crawl_accident_fn=fake_crawl_accident,
            **kw,
        )

    monkeypatch.setattr(web_console, "sync_dataset", injected_sync)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    srv = make_server("127.0.0.1", port, web_console.app)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 未鉴权请求被拦截
        req_unauth = urllib.request.Request(f"{base}/api/v1/catalog", headers={"Accept": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(req_unauth, timeout=5)
        assert exc_info.value.code == 401

        # 携带令牌远程触发同步 + 拉取保养提醒与事故工单数据
        for ds_name in ("maintenance_reminders", "accident_repair_orders"):
            sync_req = urllib.request.Request(
                f"{base}/api/v1/sync",
                data=json.dumps({"dataset": ds_name, "wait": True}).encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept": "application/json", "X-MHero-Token": tok},
                method="POST",
            )
            with urllib.request.urlopen(sync_req, timeout=10) as resp:
                assert resp.status == 200
                assert json.loads(resp.read().decode("utf-8"))["ok"] is True

        rem_req = urllib.request.Request(
            f"{base}/api/v1/datasets/maintenance_reminders",
            headers={"Accept": "application/json", "X-MHero-Token": tok},
        )
        with urllib.request.urlopen(rem_req, timeout=5) as resp:
            rem_data = json.loads(resp.read().decode("utf-8"))
            assert rem_data["record_count"] == 1
            assert rem_data["records"][0]["task_code"] == "TK_E2E_1"

        acc_req = urllib.request.Request(
            f"{base}/api/v1/datasets/accident_repair_orders",
            headers={"Accept": "application/json", "X-MHero-Token": tok},
        )
        with urllib.request.urlopen(acc_req, timeout=5) as resp:
            acc_data = json.loads(resp.read().decode("utf-8"))
            assert acc_data["total_records"] == 1
            assert acc_data["records"][0]["repair_order_no"] == "RO_E2E_1"
    finally:
        srv.shutdown()


def test_customer_vehicle_relations_publish_and_sync(tmp_path: Path, monkeypatch):
    import dms_hub

    hub_dir = tmp_path / "hub_cv"
    root = tmp_path / "plugin_cv"
    root.mkdir()
    monkeypatch.setenv("MHERO_DMS_DATA_DIR", str(hub_dir))

    def _make_cv_xlsx(path: Path) -> Path:
        return _make_simple_xlsx(
            path,
            ["VIN", "所属门店编码", "交付门店编码", "车主电话", "数据类型"],
            [
                ["LDP91700000000101", "MSCHUB002", "MSCHUB007", "13800138001", "个人"],
                ["LDP91700000000102", "MSCSHS001", "MSCSHS001", "13900139002", "个人"],
            ],
        )

    res = dms_hub.sync_dataset(
        "customer_vehicle_relations",
        plugin_root=root,
        crawl_customer_vehicles_fn=lambda *, output_dir=None, schedule_id=None, plugin_root=None: {
            "status": "ok",
            "file": str(_make_cv_xlsx(Path(output_dir) / "客户车辆关系_20261229.xlsx")),
        },
    )
    assert res["ok"] is True
    assert res["meta"]["record_count"] == 2
    xlsx_out = dms_hub.get_dataset_xlsx_path("customer_vehicle_relations")
    assert xlsx_out is not None and xlsx_out.is_file()

    # 缺列文件必须拒绝，且保留已发布快照
    bad_cv = _make_simple_xlsx(tmp_path / "bad_cv.xlsx", ["VIN", "错误列"], [["LDP91700000000999", "X"]])
    with pytest.raises(ValueError, match="缺少必要列"):
        dms_hub.publish_customer_vehicles_xlsx(bad_cv)
    assert dms_hub.load_catalog()["datasets"]["customer_vehicle_relations"]["record_count"] == 2


def test_export_lock_pid_isolation_and_close_owned_session_order(tmp_path: Path, monkeypatch):
    import os
    import dfmc_browser_utils as utils
    import dms_hub

    monkeypatch.setenv("DFMC_DMS_SESSION_HOME", str(tmp_path / "session"))
    root = tmp_path / "plugin"
    root.mkdir()

    # 1. 未持有锁（lock_file=None）时绝不调用 hard_refresh_dms，也不误删他人锁
    refresh_calls = []
    monkeypatch.setattr(
        utils,
        "hard_refresh_dms",
        lambda plugin_root, port=0, *, label="": refresh_calls.append((label, utils.get_export_lock_path(plugin_root).exists())) or "refreshed:ok",
    )
    lock_path = utils.get_export_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    # 模拟父进程（另一个存活的真实 PID，且同名 owner）正在持锁采集
    other_live_pid = os.getppid()
    assert other_live_pid != os.getpid()
    lock_path.write_text(json.dumps({"owner": "dms_data_hub", "pid": other_live_pid}), encoding="utf-8")
    utils.save_crawl_registry(
        root,
        {
            "active": {"owner": "dms_data_hub", "pid": other_live_pid, "scheduleId": "district-form", "startedAt": "now"},
            "completedToday": {"date": "2026-12-29", "ids": []},
        },
    )

    utils.close_owned_export_session(None, owner="dms_data_hub", plugin_root=root, refresh_label="rejected")
    assert refresh_calls == []
    assert lock_path.exists()
    # 即使显式调用 release_export_lock 且 owner 相同，因 PID 不同也不得误删存活进程的锁或登记
    utils.release_export_lock(lock_path, owner="dms_data_hub", plugin_root=root)
    assert lock_path.exists()
    assert utils.load_crawl_registry(root)["active"]["pid"] == other_live_pid

    # 2. 自己持锁时，必须先完成 hard_refresh_dms（期间锁仍在），最后才释放锁
    lock_path.unlink()
    my_lock = utils.acquire_export_lock(root, "dms_data_hub")
    assert my_lock.exists()
    utils.close_owned_export_session(my_lock, owner="dms_data_hub", plugin_root=root, refresh_label="owned")
    # 刷新执行瞬间，exporting.lock 必须仍然存在（True），刷新结束后已被清理（False）
    assert refresh_calls == [("owned", True)]
    assert not my_lock.exists()

    # 3. acquire_hub_sync_lock 同线程可重入，跨线程互斥
    hub_dir = tmp_path / "hub_reentrant"
    with dms_hub.acquire_hub_sync_lock(hub_dir, timeout_seconds=2.0):
        with dms_hub.acquire_hub_sync_lock(hub_dir, timeout_seconds=2.0):
            assert (hub_dir / ".sync.lock").exists()


def test_auto_login_allows_pipeline_retry_during_quiet_window_but_blocks_keepalive(tmp_path: Path, monkeypatch):
    import os
    import dfmc_browser_utils as utils
    import dms_auto_login

    monkeypatch.setenv("DFMC_DMS_SESSION_HOME", str(tmp_path / "session"))
    root = tmp_path / "plugin"
    root.mkdir()

    env_file = tmp_path / "dms-login.env"
    env_file.write_text("DMS_AUTO_LOGIN=1\nDMS_LOGIN_USERNAME=u1\nDMS_LOGIN_PASSWORD=secretpw\n", encoding="utf-8")
    monkeypatch.setattr(dms_auto_login, "ENV_FILE", env_file)
    # 强制处于 08:25-09:15 静默窗口 + 时刻表阻塞期
    monkeypatch.setattr(dms_auto_login, "_in_hard_quiet", lambda: True)
    monkeypatch.setattr(utils, "refresh_block_reason", lambda _root: "schedule:district-form")

    # 后台保活触发时必须避让
    assert dms_auto_login.ensure_logged_in(root, 9222, reason="origin-refresh").startswith("auto_login:skipped:")

    # 流水线重试（district pipeline retry）本身就是定时任务恢复会话，不得被静默窗拦截
    statuses = iter([{"status": "logged_out"}, {"status": "logged_in"}])
    monkeypatch.setattr(utils, "inspect_dms_login", lambda _port: next(statuses))
    monkeypatch.setattr(dms_auto_login, "_main_login_page", lambda _port: (None, object()))
    monkeypatch.setattr(dms_auto_login, "login_on_page", lambda _page, _u, _p: {"ok": True, "stage": "done", "detail": "ok"})
    assert dms_auto_login.ensure_logged_in(root, 9222, reason="district pipeline retry") == "auto_login:ok"

    # 但如果另一个存活进程正持有 exporting.lock，则即使是 retry 也必须避让
    lock_path = utils.get_export_lock_path(root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path.write_text(json.dumps({"owner": "other", "pid": os.getppid()}), encoding="utf-8")
    res_busy = dms_auto_login.ensure_logged_in(root, 9222, reason="district pipeline retry")
    assert res_busy == "auto_login:skipped:export_lock:other"


