"""验证区域报表（reportdb）与 DMS 数据同步控制台（/dms/）全页面人/车专属档案直链闭环。"""

from __future__ import annotations

import re
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


@pytest.fixture(autouse=True)
def _fast_hash(monkeypatch):
    monkeypatch.setenv("REPORTDB_PBKDF2_ITERS", "1000")


def _make_synthetic_groups_db(db_path: Path) -> Path:
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executescript(
            """
            CREATE TABLE canonical_stores (
                code TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                region TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE owner_profiles (
                owner_id TEXT PRIMARY KEY,
                customer_name TEXT NOT NULL DEFAULT '',
                name_masked TEXT NOT NULL DEFAULT '',
                phone TEXT NOT NULL DEFAULT '',
                primary_store_code TEXT NOT NULL DEFAULT '',
                primary_store_name TEXT NOT NULL DEFAULT '',
                primary_region TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE vehicle_attribution (
                vin TEXT PRIMARY KEY,
                plate TEXT NOT NULL DEFAULT '',
                owner_id TEXT NOT NULL DEFAULT '',
                owner_name TEXT NOT NULL DEFAULT '',
                user_id TEXT NOT NULL DEFAULT '',
                user_name TEXT NOT NULL DEFAULT '',
                aftersales_series TEXT NOT NULL DEFAULT '',
                series TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                target_code TEXT NOT NULL DEFAULT '',
                own_store_name TEXT NOT NULL DEFAULT ''
            );
            """
        )
        conn.execute("INSERT INTO canonical_stores VALUES ('S001', '武汉测试中心', '华中')")
        conn.executemany(
            "INSERT INTO owner_profiles VALUES (?,?,?,?,?,?,?)",
            [
                ("CUST-0001", "测试车主甲", "测**", "13800001001", "S001", "武汉测试中心", "华中"),
                ("CUST-0002", "测试车主乙", "测**", "13800001002", "S001", "武汉测试中心", "华中"),
                ("USER-0002", "测试用车人乙", "测**", "13800001003", "S001", "武汉测试中心", "华中"),
            ],
        )
        conn.executemany(
            "INSERT INTO vehicle_attribution VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "LDP91700000000001",
                    "鄂A00001",
                    "CUST-0001",
                    "测试车主甲",
                    "CUST-0001",
                    "测试车主甲",
                    "917",
                    "猛士917",
                    "增程版",
                    "S001",
                    "武汉测试中心",
                ),
                (
                    "LDP91700000000002",
                    "鄂A00002",
                    "CUST-0002",
                    "测试车主乙",
                    "USER-0002",
                    "测试用车人乙",
                    "M817",
                    "猛士M817",
                    "旗舰版",
                    "S001",
                    "武汉测试中心",
                ),
            ],
        )
    conn.close()
    return db_path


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


def _seed_report_db(tmp_path: Path):
    from reportdb import exemptions as ex_mod
    from reportdb.auth import service as auth_svc
    from reportdb.db import connect, migrate
    from reportdb.ingest import ingest_datasets
    from reportdb.webapp import create_app

    db = tmp_path / "report_entities.sqlite3"
    conn = connect(db)
    migrate(conn)
    now = "2026-12-30 10:00:00"
    with conn:
        conn.execute(
            "INSERT INTO stores(code,name,region,seq,active,supervisor,supervisor_phone)"
            " VALUES ('S001','武汉测试中心','华中',1,1,'测试督导','13700001001')"
        )
    # 构造合成快照数据（招揽任务 + 首保明细，包含匹配档案与未匹配档案两类 VIN）
    data = {
        "stock": [],
        "task": [
            [
                "1", "华中", "S001", "武汉测试中心", "T001", "首保提醒", "待回访", "917",
                "LDP91700000000001", "测试车主甲", "", "测试车主甲", "", "", "", "2026-12-01",
                "2026-12-30", "", "", "未完成", "",
            ],
            [
                "2", "华中", "S001", "武汉测试中心", "T002", "二保提醒", "待回访", "M817",
                "LDP91700000000002", "测试用车人乙", "", "测试车主乙", "", "", "", "2026-12-01",
                "2026-12-30", "", "", "未完成", "",
            ],
        ],
        "first-service": [
            [
                "LDP91700000000001", "华中", "S001", "武汉测试中心", "2026-06-01", "2026-12-01",
                "2026-12", "否", "", "", "", "",
            ],
            [
                "LDP91700000009999", "华中", "S001", "武汉测试中心", "2026-06-02", "2026-12-02",
                "2026-12", "否", "", "", "", "",
            ],
        ],
        "second-service": [],
        "new-policy": [],
        "renewal": [],
    }
    ingest_datasets(conn, "2026-12-30", data, source="test")
    auth_svc.create_user(conn, "boss", "boss-password-1", role="admin", full_detail=True)
    with conn:
        conn.execute(
            "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,requested_by,requested_at,request_snapshot,status,kind)"
            " VALUES ('LDP91700000000001','LDP91700000000001','first_service','S001','武汉测试中心','华中','其他','待核实','boss',?,'2026-12-30','pending','exempt')",
            (now,),
        )
        conn.execute(
            "INSERT INTO exemptions(vin,vin_key,indicator,store_code,store_name,region,reason_category,reason,requested_by,requested_at,request_snapshot,status,kind)"
            " VALUES ('LDP91700000000002','LDP91700000000002',?,'S001','武汉测试中心','华中','其他','整车剔除测试','boss',?,'2026-12-30','pending','exclude')",
            (ex_mod.EXCLUDE_ALL, now),
        )
    conn.close()
    return create_app(db)


def test_reportdb_all_pages_render_vehicle_and_owner_deep_links(tmp_path, monkeypatch):
    groups_db = _make_synthetic_groups_db(tmp_path / "store_groups.sqlite3")
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(groups_db))
    monkeypatch.delenv("MHERO_GROUPS_URL", raising=False)
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)
    monkeypatch.delenv("MHERO_STORE_GROUPS_OFF", raising=False)

    app = _seed_report_db(tmp_path)
    cli = TestClient(app)
    _login_report(cli, "boss", "boss-password-1")

    base = "https://sso-after-sales.m-hero.com/segments"

    # 1) /data/task（有 VIN、车主名称、用车人名称三列，严守人车分离；门店名称直链 /stores/S001）
    r_task = cli.get("/data/task")
    assert r_task.status_code == 200
    html_task = r_task.text
    assert f'href="{base}/vehicles/LDP91700000000001" target="_blank" rel="noopener" data-ds-link="off">LDP91700000000001</a>' in html_task
    assert f'href="{base}/owners/CUST-0001" target="_blank" rel="noopener" data-ds-link="off">测试车主甲</a>' in html_task
    assert f'href="{base}/vehicles/LDP91700000000002" target="_blank" rel="noopener" data-ds-link="off">LDP91700000000002</a>' in html_task
    assert f'href="{base}/owners/CUST-0002" target="_blank" rel="noopener" data-ds-link="off">测试车主乙</a>' in html_task
    assert f'href="{base}/owners/USER-0002" target="_blank" rel="noopener" data-ds-link="off">测试用车人乙</a>' in html_task
    assert 'href="/stores/S001?date=2026-12-30" data-ds-link="off">武汉测试中心</a>' in html_task
    assert 'class="entity-owner-chip"' not in html_task, "有独立车主/用车人列时不重复渲染 VIN 旁车主芯片"

    # 2) /data/first-service（仅 VIN 列：命中档案时展示 VIN 直链 + 紧凑车主芯片；未命中仅展示 VIN 直链；门店名直链 /stores/S001）
    r_fs = cli.get("/data/first-service")
    assert r_fs.status_code == 200
    html_fs = r_fs.text
    assert f'href="{base}/vehicles/LDP91700000000001" target="_blank" rel="noopener" data-ds-link="off">LDP91700000000001</a>' in html_fs
    assert f'class="entity-owner-chip" href="{base}/owners/CUST-0001" target="_blank" rel="noopener" data-ds-link="off" title="查看车主档案">测试车主甲</a>' in html_fs
    assert f'href="{base}/vehicles/LDP91700000009999" target="_blank" rel="noopener" data-ds-link="off">LDP91700000009999</a>' in html_fs
    assert 'href="/stores/S001?date=2026-12-30" data-ds-link="off">武汉测试中心</a>' in html_fs

    # 3) /stores/S001（store_detail.html）：含 7 系统单店切换栏 + VIN/车主直链
    r_st = cli.get("/stores/S001", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
    assert r_st.status_code == 200
    assert "<th data-card-title>VIN</th>" in r_st.text
    assert 'class="store-cross-nav"' in r_st.text
    for expected_cross in (
        "https://sso-after-sales.m-hero.com/segments/stores/S001",
        "https://sso-after-sales.m-hero.com/contacts/stores/S001",
        "https://sso-after-sales.m-hero.com/timeout/stores/S001",
        "https://sso-after-sales.m-hero.com/nss/stores/S001",
        "https://sso-after-sales.m-hero.com/accident/stores/S001",
        "https://sso-after-sales.m-hero.com/vip/stores/S001",
    ):
        assert f'href="{expected_cross}"' in r_st.text, expected_cross
    assert '<span class="store-cross-item is-active" aria-current="page">区域报表</span>' in r_st.text
    assert f'href="{base}/vehicles/LDP91700000000001"' in r_st.text
    assert f'href="{base}/owners/CUST-0001"' in r_st.text

    # 3b) 未知/新开/已退网门店返回 HTTP 200 友好空态页并保留 7 系统切换栏
    r_empty_st = cli.get("/stores/NEW999", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
    assert r_empty_st.status_code == 200
    assert "当前快照暂无本店指标数据" in r_empty_st.text
    assert 'href="https://sso-after-sales.m-hero.com/segments/stores/NEW999"' in r_empty_st.text
    assert 'href="https://sso-after-sales.m-hero.com/contacts/stores/NEW999"' in r_empty_st.text

    # 4) /exemptions/new（exemption_new.html + _my_requests.html）— 严格保护 <th>VIN</th> 纯文本供冻结列脚本匹配，同时门店名直链 /stores/S001
    r_en = cli.get("/exemptions/new?indicator=first_service")
    assert r_en.status_code == 200
    assert '<th class="nosort" data-card-title>VIN</th>' in r_en.text
    assert "h.textContent.trim()" in r_en.text
    assert f'href="{base}/vehicles/LDP91700000000001"' in r_en.text
    assert f'href="{base}/owners/CUST-0001"' in r_en.text
    assert 'href="/stores/S001?date=2026-12-30" data-ds-link="off">武汉测试中心</a>' in r_en.text

    # 5) /exclusions/new（exclusion_new.html + _my_requests.html）
    r_xn = cli.get("/exclusions/new")
    assert r_xn.status_code == 200
    assert '<th class="nosort" data-card-title>VIN</th>' in r_xn.text
    assert f'href="{base}/vehicles/LDP91700000000001"' in r_xn.text
    assert f'href="{base}/owners/CUST-0001"' in r_xn.text
    assert f'href="{base}/vehicles/LDP91700000000002"' in r_xn.text
    assert f'href="{base}/owners/CUST-0002"' in r_xn.text
    assert 'href="/stores/S001?date=2026-12-30" data-ds-link="off">武汉测试中心</a>' in r_xn.text

    # 6) /exemptions/mine（exemption_mine.html）
    r_em = cli.get("/exemptions/mine")
    assert r_em.status_code == 200
    assert f'href="{base}/vehicles/LDP91700000000001"' in r_em.text
    assert f'href="{base}/owners/CUST-0001"' in r_em.text
    assert 'href="/stores/S001" data-ds-link="off">武汉测试中心</a>' in r_em.text

    # 7) /admin/exemptions（admin_exemptions.html）
    r_ae = cli.get("/admin/exemptions")
    assert r_ae.status_code == 200
    assert f'href="{base}/vehicles/LDP91700000000001"' in r_ae.text
    assert f'href="{base}/owners/CUST-0001"' in r_ae.text
    assert 'href="/stores/S001" data-ds-link="off">武汉测试中心</a>' in r_ae.text

    # 8) /admin/exemptions/1（admin_exemption_detail.html）
    r_ad = cli.get("/admin/exemptions/1")
    assert r_ad.status_code == 200
    assert f'href="{base}/vehicles/LDP91700000000001" target="_blank" rel="noopener" data-ds-link="off"><b>LDP91700000000001</b></a>' in r_ad.text
    assert "车主档案" in r_ad.text
    assert f'href="{base}/owners/CUST-0001" target="_blank" rel="noopener" data-ds-link="off">测试车主甲</a>' in r_ad.text
    assert 'href="/stores/S001" data-ds-link="off">武汉测试中心</a>' in r_ad.text
    assert "鄂A00001" in r_ad.text


def test_reportdb_entity_links_local_host_and_offline_degradation(tmp_path, monkeypatch):
    from reportdb import entity_links

    # 脱敏值与空值绝不生成死链
    assert entity_links.vehicle_profile_url("LDP**********0001") == ""
    assert entity_links.vehicle_profile_url("") == ""
    assert entity_links.owner_profile_url("测**") == ""

    # 离线缺失 store_groups.sqlite3 时优雅降级：页面仍 HTTP 200，VIN 仍可直链
    monkeypatch.setenv("MHERO_GROUPS_DB_PATH", str(tmp_path / "nonexistent.sqlite3"))
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")

    app = _seed_report_db(tmp_path)
    cli = TestClient(app)
    _login_report(cli, "boss", "boss-password-1")

    # testserver + MHERO_GROUPS_URL 走本地开发地址
    r_local = cli.get("/data/first-service")
    assert r_local.status_code == 200
    assert 'href="http://127.0.0.1:9016/vehicles/LDP91700000000001"' in r_local.text
    assert 'class="entity-owner-chip"' not in r_local.text

    # 公网 X-Forwarded-Host 始终走公网网关 /segments
    r_pub = cli.get("/data/first-service", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
    assert r_pub.status_code == 200
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles/LDP91700000000001"' in r_pub.text


def test_dms_console_catalog_has_owner_and_vehicle_archive_links(monkeypatch):
    import scripts.web_console as dms_wc

    monkeypatch.delenv("MHERO_GROUPS_URL", raising=False)
    monkeypatch.delenv("MHERO_PUBLIC_BASE_URL", raising=False)

    client = dms_wc.app.test_client()

    # 1) 公网默认路径（SSR + /api/status + /api/v1/catalog）
    r_home = client.get("/", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
    assert r_home.status_code == 200
    html = r_home.get_data(as_text=True)
    assert 'href="https://sso-after-sales.m-hero.com/segments/stores" target="_blank" rel="noopener" data-ds-link="off">门店档案底表</a>' in html
    assert 'href="https://sso-after-sales.m-hero.com/segments/vehicles" target="_blank" rel="noopener" data-ds-link="off">车辆档案底表</a>' in html
    assert 'href="https://sso-after-sales.m-hero.com/segments/owners" target="_blank" rel="noopener" data-ds-link="off">车主档案底表</a>' in html
    assert 'class="ant-page-header-sub"' not in html

    for endpoint in ("/api/status", "/api/v1/catalog"):
        resp = client.get(endpoint, headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
        assert resp.status_code == 200
        payload = resp.get_json()
        cat_obj = payload["catalog"] if endpoint == "/api/status" else payload
        items = cat_obj["items"]
        assert any(
            s["label"] == "门店档案底表" and s["url"] == "https://sso-after-sales.m-hero.com/segments/stores"
            for s in (cat_obj.get("archive_shortcuts") or [])
        )
        by_id = {it["id"]: it for it in items}
        assert by_id["owner_vehicle_files"]["archive_links"] == [
            {"label": "车辆档案底表", "url": "https://sso-after-sales.m-hero.com/segments/vehicles"}
        ]
        assert by_id["owner_customer_info"]["archive_links"] == [
            {"label": "车主档案底表", "url": "https://sso-after-sales.m-hero.com/segments/owners"}
        ]
        assert by_id["owner_customer_vehicles"]["archive_links"] == [
            {"label": "车主档案底表", "url": "https://sso-after-sales.m-hero.com/segments/owners"},
            {"label": "车辆档案底表", "url": "https://sso-after-sales.m-hero.com/segments/vehicles"},
        ]

    # 2) 本地开发 Host + MHERO_GROUPS_URL 自动切本地网关路径
    monkeypatch.setenv("MHERO_GROUPS_URL", "http://127.0.0.1:9016")
    r_local = client.get("/api/status", headers={"Host": "127.0.0.1:9003"})
    assert r_local.status_code == 200
    cat_local = r_local.get_json()["catalog"]
    by_id_local = {it["id"]: it for it in cat_local["items"]}
    assert by_id_local["owner_vehicle_files"]["archive_links"][0]["url"] == "http://127.0.0.1:9016/vehicles"
    assert by_id_local["owner_customer_info"]["archive_links"][0]["url"] == "http://127.0.0.1:9016/owners"
    assert any(
        s["label"] == "门店档案底表" and s["url"] == "http://127.0.0.1:9016/stores"
        for s in (cat_local.get("archive_shortcuts") or [])
    )


def test_store_detail_tags_and_alias_store_name_resolution(tmp_path, monkeypatch):
    import json
    from reportdb import entity_links

    # 1) 通过 store_groups 快照注入门店类型（直营店/代理店）、门店功能与旧店别名
    sg_path = tmp_path / "store_groups.json"
    sg_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "version": 1,
                "stores": [
                    {
                        "code": "S001",
                        "name": "武汉测试中心",
                        "region": "华中",
                        "status": "active",
                        "store_type": "代理店",
                        "store_func": "用户中心",
                        "aliases": ["武汉旧别名店"],
                    }
                ],
                "store_mappings": {
                    "武汉旧别名店": {
                        "raw_code": "OLD001",
                        "target_code": "S001",
                        "target_name": "武汉测试中心",
                        "region": "华中",
                        "status": "mapped",
                    }
                },
                "segments": [],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_GROUPS_EXPORT_PATH", str(sg_path))
    monkeypatch.delenv("MHERO_GROUPS_DISABLE", raising=False)
    monkeypatch.delenv("MHERO_GROUPS_DB_PATH", raising=False)
    import mhero_auth.store_groups as sg_mod
    sg_mod.reset_cache()

    # 通过旧店名（无 store_code）反查标准编码 S001
    assert entity_links.resolve_canonical_store_code("", "武汉旧别名店") == "S001"

    app = _seed_report_db(tmp_path)
    cli = TestClient(app)
    _login_report(cli, "boss", "boss-password-1")

    r = cli.get("/stores/S001", headers={"X-Forwarded-Host": "sso-after-sales.m-hero.com"})
    assert r.status_code == 200
    assert "代理店" in r.text
    assert "用户中心" in r.text
    assert 'class="store-cross-nav"' in r.text

