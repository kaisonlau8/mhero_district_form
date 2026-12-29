"""验证区域报表 reportdb 在 MHERO_CONTACTS_EXPORT_PATH 更新时自动增量刷新门店表（并保留安全闸）。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from reportdb import db as rdb, stores as stores_mod


def test_reportdb_maybe_refresh_from_contacts_export(tmp_path: Path, monkeypatch):
    conn = rdb.connect(tmp_path / "reportdb.sqlite3")
    rdb.migrate(conn)
    with conn:
        conn.execute("DELETE FROM stores")

    c_file = tmp_path / "store_directory.json"
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 09:00:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "猛士汽车武汉光谷服务中心",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "district": "洪山区",
                        "supervisor": {"name": "张督导", "phone": "13800000001"},
                    },
                    {
                        "code": "MSCHUB009",
                        "name": "猛士汽车武汉龙阳用户中心",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "district": "汉阳区",
                        "supervisor": {"name": "张督导", "phone": "13800000001"},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MHERO_CONTACTS_EXPORT_PATH", str(c_file))
    monkeypatch.delenv("MHERO_GROUPS_EXPORT_PATH", raising=False)
    stores_mod._LIVE_CONTACTS_STATE.update({"checked_at": 0.0, "sig": ""})

    assert stores_mod.maybe_refresh_from_contacts_export(conn, min_interval=0.0) is True
    assert stores_mod.maybe_refresh_from_contacts_export(conn, min_interval=0.0) is False
    codes1 = {r["code"] for r in conn.execute("SELECT code FROM stores WHERE active=1")}
    assert codes1 == {"MSCHUB002", "MSCHUB009"}

    # 新增第 3 家门店 -> 立即增量刷新
    time.sleep(0.02)
    c_file.write_text(
        json.dumps(
            {
                "synced_at": "2026-12-29 09:05:00",
                "stores": [
                    {
                        "code": "MSCHUB002",
                        "name": "猛士汽车武汉光谷服务中心",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "district": "洪山区",
                        "supervisor": {"name": "张督导", "phone": "13800000001"},
                    },
                    {
                        "code": "MSCHUB009",
                        "name": "猛士汽车武汉龙阳用户中心",
                        "region": "华中区",
                        "province": "湖北省",
                        "city": "武汉市",
                        "district": "汉阳区",
                        "supervisor": {"name": "张督导", "phone": "13800000001"},
                    },
                    {
                        "code": "MSCSCS099",
                        "name": "猛士汽车成都新开用户中心",
                        "region": "西南区",
                        "province": "四川省",
                        "city": "成都市",
                        "district": "武侯区",
                        "supervisor": {"name": "王督导", "phone": "13800000003"},
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    assert stores_mod.maybe_refresh_from_contacts_export(conn, min_interval=0.0) is True
    codes2 = {r["code"] for r in conn.execute("SELECT code FROM stores WHERE active=1")}
    assert codes2 == {"MSCHUB002", "MSCHUB009", "MSCSCS099"}

    # 异常截断（3家骤降至1家 < 50%）-> 安全闸拦截，返回 False 且保留原有 3 家门店
    time.sleep(0.02)
    c_file.write_text(
        json.dumps({"synced_at": "2026-12-29 09:06:00", "stores": [{"code": "MSCHUB002", "name": "仅剩1家"}]}, ensure_ascii=False),
        encoding="utf-8",
    )
    assert stores_mod.maybe_refresh_from_contacts_export(conn, min_interval=0.0) is False
    codes3 = {r["code"] for r in conn.execute("SELECT code FROM stores WHERE active=1")}
    assert codes3 == {"MSCHUB002", "MSCHUB009", "MSCSCS099"}
    conn.close()
