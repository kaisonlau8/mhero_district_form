"""猛士周报：经营/KPI 解析、同环比、不可覆盖的周快照。"""
import io
import json
import os
import re
from datetime import date, datetime
from decimal import Decimal
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from reportdb.auth import service
from reportdb.db import connect, migrate

OP_HEADERS = [
    "区域名称", "门店编码", "门店名称", "工单数量", "车辆数", "业务类型", "总产值",
    "工时产值", "备件产值", "其他项目产值", "备件成本", "备件利润", "毛利", "毛利率",
    "平均每车产值", "平均每单产值", "入场频次",
]
KPI_HEADERS = [
    "区域", "门店编码", "门店名称", "周期", "总达成率",
    "首保实施率-应保", "首保实施率-实保", "首保实施率",
    "二保实施率-应保", "二保实施率-实保", "二保实施率",
    "新保实施率-交付量", "新保实施率-投保量", "新保实施率",
    "续保实施率-应续保", "续保实施率-实续保", "去年同期交付未新保车辆数量", "续保实施率",
    "品情活动-入场车辆数", "品情活动-无漏做车辆数", "品情活动实施及时率",
    "投诉单量", "投诉-分钟响应量", "投诉-小时方案量", "投诉响应及时率",
    "咨询单量", "咨询-分钟响应量", "咨询-小时方案量", "咨询响应及时率",
    "综合响应及时率", "巡检得分",
]


def xlsx(headers, rows, sheet="数据"):
    wb = Workbook()
    fixed = datetime(2026, 1, 1, 0, 0, 0)
    wb.properties.created = fixed
    wb.properties.modified = fixed
    ws = wb.active
    ws.title = sheet
    ws.append(headers)
    for row in rows:
        ws.append(list(row))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def op_row(region, code, name, orders, vehicles, biz, output, labor, parts, other):
    return [region, code, name, orders, vehicles, biz, output, labor, parts, other,
            "0", "0", "0", "0%", "0", "0", "1"]


def kpi_row(region, code, name, *, first=(0, 0), second=(0, 0), new=(0, 0),
            renewal=(0, 0, 0), campaign=(0, 0), complaint=(0, 0, 0), consult=(0, 0, 0),
            period="2026年Q4", total="0%", inspect="0%"):
    def pct(n, d):
        return "0%" if not d else f"{round(100 * n / d)}%"

    f_den, f_num = first
    s_den, s_num = second
    n_den, n_num = new
    r_den, r_num, r_back = renewal
    c_den, c_num = campaign
    p_den, p_min, p_hour = complaint
    z_den, z_min, z_hour = consult
    r_base = r_den + r_back
    p_rate = "0%" if not p_den else f"{round(100 * (p_min + p_hour) / (2 * p_den))}%"
    z_rate = "0%" if not z_den else f"{round(100 * (z_min + z_hour) / (2 * z_den))}%"
    both = p_den + z_den
    resp = "0%" if not both else f"{round(100 * (p_min + p_hour + z_min + z_hour) / (2 * both))}%"
    return [
        region, code, name, period, total,
        str(f_den), str(f_num), pct(f_num, f_den),
        str(s_den), str(s_num), pct(s_num, s_den),
        str(n_den), str(n_num), pct(n_num, n_den),
        str(r_den), str(r_num), str(r_back), pct(r_num, r_base),
        str(c_den), str(c_num), pct(c_num, c_den),
        str(p_den), str(p_min), str(p_hour), p_rate,
        str(z_den), str(z_min), str(z_hour), z_rate,
        resp, inspect,
    ]


def national_blob():
    rows = [
        op_row("全国", "全国", "全国", "10", "8", "定期保养", "100.00", "40.00", "50.00", "10.00"),
        op_row("全国", "全国", "全国", "5", "5", "仅备件销售", "20.00", "0.00", "20.00", "0.00"),
        op_row("汇总", "", "", "15", "9", "", "120.00", "40.00", "70.00", "10.00"),
    ]
    return xlsx(OP_HEADERS, rows, "经营报表导出20261120")


def east_blob():
    rows = [
        op_row("华东区", "S1", "店一", "4", "3", "定期保养", "30.00", "10.00", "20.00", "0.00"),
        op_row("华东区", "S1", "店一", "2", "2", "仅备件销售", "10.00", "0.00", "10.00", "0.00"),
        op_row("汇总", "", "", "6", "4", "", "40.00", "10.00", "30.00", "0.00"),
    ]
    return xlsx(OP_HEADERS, rows, "经营报表导出20261120")


def kpi_blob():
    """华南 9/20=45%，华东 50/100=50%，全国 59/120。百分比平均不是 59/120。"""
    rows = [
        kpi_row("华南区", "A", "甲店", first=(10, 8), renewal=(10, 4, 10), campaign=(10, 9),
                complaint=(5, 5, 4), total="12.00%"),
        kpi_row("华南区", "B", "乙店", first=(10, 1)),
        kpi_row("华东区", "C", "丙店", first=(100, 50)),
        kpi_row("", "S-BLANK", "未分区店", first=(0, 0), new=(0, 0)),
        kpi_row("", "S-ZERO", "分母空率", new=(0, 0)),
    ]
    # 新保分母 0 时源表写成 100%，加权必须忽略这个百分数。
    rows[-1][KPI_HEADERS.index("新保实施率")] = "100%"
    return xlsx(KPI_HEADERS, rows, "门店考核指标报表导出20261120")


def test_operation_uses_summary_and_does_not_add_vehicles():
    from reportdb.weekly_parse import parse_operation_xlsx

    got = parse_operation_xlsx(national_blob())
    assert got["grain"] == "national"
    assert got["scope"] == "全国"
    assert got["summary"]["orders"] == Decimal("15")
    assert got["summary"]["vehicles"] == Decimal("9")
    assert got["summary"]["output"] == Decimal("120.00")
    assert got["detail_sums"]["vehicles"] == Decimal("13")
    assert got["detail_sums"]["orders"] == Decimal("15")
    assert got["summary"]["labor"] + got["summary"]["parts"] + got["summary"]["other"] == got["summary"]["output"]
    assert "仅备件销售" in got["business_types"]
    assert "regions" not in got


def test_output_thousand_display_does_not_change_rate():
    from reportdb.weekly_parse import change
    from reportdb.weekly_report import _fmt, _fmt_change

    assert _fmt(Decimal("6402712.72"), money=True) == "6,402.71"
    assert _fmt(Decimal("631854.40"), money=True) == "631.85"
    raw = _fmt_change(change(Decimal("1500.49"), Decimal("1000")))
    rounded = _fmt_change(change(Decimal("1.50") * 1000, Decimal("1.00") * 1000))
    assert raw == "+50.05%"
    assert rounded == "+50.00%"


def test_region_operation_normalizes_name():
    from reportdb.weekly_parse import parse_operation_xlsx

    got = parse_operation_xlsx(east_blob())
    assert got["grain"] == "region"
    assert got["scope"] == "华东"
    assert got["summary"]["orders"] == Decimal("6")
    assert got["summary"]["vehicles"] == Decimal("4")
    assert got["detail_sums"]["vehicles"] == Decimal("5")


def test_mixed_region_operation_is_rejected():
    from reportdb.weekly_parse import WeeklyParseError, parse_operation_xlsx

    rows = [
        op_row("华东区", "S1", "店一", "1", "1", "定期保养", "1.00", "1.00", "0.00", "0.00"),
        op_row("华南区", "S2", "店二", "1", "1", "定期保养", "1.00", "1.00", "0.00", "0.00"),
        op_row("汇总", "", "", "2", "2", "", "2.00", "2.00", "0.00", "0.00"),
    ]
    with pytest.raises(WeeklyParseError, match="多个区域"):
        parse_operation_xlsx(xlsx(OP_HEADERS, rows))


def test_kpi_weighted_rate_blank_region_and_zero_denominator():
    from reportdb.weekly_parse import parse_kpi_xlsx

    got = parse_kpi_xlsx(kpi_blob())
    assert got["row_count"] == 5
    assert got["unique_stores"] == 5
    assert got["duplicate_groups"] == 0
    assert got["blank_region_rows"] == 2
    assert got["rollup_ok"] is True
    assert got["periods"] == ["2026年Q4"]
    first = got["national"]["first"]
    assert first["num"] == Decimal("59")
    assert first["den"] == Decimal("120")
    assert first["rate"] == Decimal("59") / Decimal("120")
    # 三店百分比 80、10、50 的平均是 46.666…，加权不是这个数。
    assert first["rate"] != (Decimal("80") + Decimal("10") + Decimal("50")) / Decimal("300")
    assert got["regions"]["华南"]["first"]["rate"] == Decimal("9") / Decimal("20")
    assert got["regions"]["华东"]["first"]["num"] == Decimal("50")
    assert got["regions"]["无区域"]["first"]["den"] == Decimal("0")
    assert got["regions"]["无区域"]["first"]["rate"] is None
    renewal = got["national"]["renewal"]
    assert renewal["den"] == Decimal("20")
    assert renewal["num"] == Decimal("4")
    assert got["national"]["new"]["den"] == Decimal("0")
    assert got["national"]["new"]["rate"] is None
    assert "总达成率" in got["unverified_columns"]
    assert "巡检得分" in got["unverified_columns"]


def test_kpi_duplicate_store_period_refuses_rollup():
    from reportdb.weekly_parse import parse_kpi_xlsx

    rows = [
        kpi_row("华南区", "A", "甲", first=(1, 1)),
        kpi_row("华南区", "A", "甲重复", first=(4, 1)),
    ]
    got = parse_kpi_xlsx(xlsx(KPI_HEADERS, rows))
    assert got["duplicate_groups"] == 1
    assert got["rollup_ok"] is False
    assert got["national"] == {}


def test_change_missing_and_zero_base():
    from reportdb.weekly_parse import change

    assert change(None, Decimal("3"))["status"] == "missing"
    assert change(Decimal("3"), None)["rate"] is None
    zero = change(Decimal("5"), Decimal("0"))
    assert zero["status"] == "zero_base"
    assert zero["rate"] is None
    assert zero["amount"] == Decimal("5")
    ok = change(Decimal("15"), Decimal("10"))
    assert ok["status"] == "ok"
    assert ok["rate"] == Decimal("0.5")


def test_quarter_and_year_windows():
    from reportdb.weekly_parse import align_progress, quarter_compare, year_compare

    q1 = quarter_compare(date(2026, 2, 15))
    assert q1["current"] == {"start": date(2026, 1, 1), "end": date(2026, 2, 15)}
    assert q1["base"] == {"start": date(2025, 10, 1), "end": date(2025, 11, 15)}
    assert q1["label_base"] == "2025Q4"
    assert "实现默认" in q1["progress_note"]
    q2 = quarter_compare(date(2026, 5, 20))
    assert q2["current"] == {"start": date(2026, 4, 1), "end": date(2026, 5, 20)}
    assert q2["base"] == {"start": date(2026, 1, 1), "end": date(2026, 2, 19)}
    assert q2["label_base"] == "2026Q1"
    done = quarter_compare(date(2026, 6, 30))
    assert done["complete"] is True and done["capped"] is False
    assert done["current"] == {"start": date(2026, 4, 1), "end": date(2026, 6, 30)}
    assert done["base"] == {"start": date(2026, 1, 1), "end": date(2026, 3, 31)}
    assert align_progress(date(2026, 1, 1), date(2026, 3, 31), 90) == (date(2026, 3, 31), True)
    year = year_compare(date(2026, 11, 20))
    assert year["current"] == {"start": date(2026, 1, 1), "end": date(2026, 11, 20)}
    assert year["base"] == {"start": date(2025, 1, 1), "end": date(2025, 11, 20)}
    leap = year_compare(date(2024, 2, 29))
    assert leap["base"]["end"] == date(2023, 2, 28)
    assert "2月28日" in leap["progress_note"]
    march = year_compare(date(2024, 3, 1))
    assert march["base"]["end"] == date(2023, 3, 1)


def _day_payload(start, end, area, **replace):
    fields = [
        ("statisticalType", "2"),
        ("reportType", "1"),
        ("bigAreaId", area),
        ("dateStart", start),
        ("dateEnd", end),
        ("dateStart1", start),
        ("dateEnd1", end),
        ("dateStart1,dateEnd1", ["2026-11-01", "2026-11-30"]),
        ("monthStart,monthEnd", []),
        ("dirCode", ""),
        ("retRepairType", ""),
        ("month", ""),
        ("monthEnd", ""),
        ("monthStart", ""),
        ("year", ""),
        ("monthStartEnd", []),
    ]
    fields = [(key, replace.get(key, value)) for key, value in fields]
    parts = []
    for key, value in fields:
        piece = json.dumps(key, ensure_ascii=False) + ":" + json.dumps(value, ensure_ascii=False)
        parts.extend([piece, piece])
    return "{" + ",".join(parts) + "}"


def _total_body(orders, vehicles, output):
    return {
        "result": "1",
        "msg": "查询成功",
        "rows": {
            "bigAreaName": "汇总",
            "repairOrderNum": int(orders),
            "vinNum": int(vehicles),
            "totalAmount": output,
        },
    }


def _op_meta(**over):
    meta = dict(week_start="2026-11-16", span="quarter", period_start="2026-10-01", period_end="2026-11-20",
                exported_at="2026-11-20 14:25:35", timezone="+08:00", filename="op.xlsx", actor="test")
    meta.update(over)
    return meta


def test_week_shaped_and_november_sample_are_rejected(conn):
    from reportdb.weekly_report import WeeklyImportError, import_operation

    for span, start, end in (
        ("quarter", "2026-11-01", "2026-11-19"),
        ("year", "2026-11-01", "2026-11-19"),
        ("quarter", "2026-11-16", "2026-11-19"),
        ("quarter_base", "2026-11-09", "2026-11-12"),
    ):
        with pytest.raises(WeeklyImportError, match="都不能当作"):
            extra = {"as_of": "2026-11-20"} if span.endswith("_base") else {}
            import_operation(conn, national_blob(), **_op_meta(span=span, period_start=start, period_end=end, **extra))
    assert conn.execute("SELECT COUNT(*) FROM weekly_imports").fetchone()[0] == 0


def test_snapshot_idempotent_conflict_and_revision(conn):
    from reportdb.weekly_report import SnapshotConflict, import_operation

    first = import_operation(conn, national_blob(), **_op_meta())
    again = import_operation(conn, national_blob(), **_op_meta())
    assert again["idempotent"] is True
    assert again["id"] == first["id"]
    assert conn.execute("SELECT COUNT(*) FROM weekly_imports").fetchone()[0] == 1
    other = national_blob() + b" "
    # 尾部空字节会改变 xlsx，openpyxl 仍可读；若读失败则改一个明细数字。
    try:
        from reportdb.weekly_parse import parse_operation_xlsx
        parse_operation_xlsx(other)
        changed = other
    except Exception:
        changed = xlsx(OP_HEADERS, [
            op_row("全国", "全国", "全国", "11", "8", "定期保养", "100.00", "40.00", "50.00", "10.00"),
            op_row("全国", "全国", "全国", "5", "5", "仅备件销售", "20.00", "0.00", "20.00", "0.00"),
            op_row("汇总", "", "", "16", "9", "", "120.00", "40.00", "70.00", "10.00"),
        ])
    with pytest.raises(SnapshotConflict):
        import_operation(conn, changed, **_op_meta())
    saved = import_operation(conn, changed, **_op_meta(), allow_revision=True)
    assert saved["revision"] == 2
    rows = conn.execute("SELECT status, revision FROM weekly_imports ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [("superseded", 1), ("active", 2)]


def test_region_gap_is_kept(conn):
    from reportdb.weekly_report import build_weekly_page, import_operation

    import_operation(conn, national_blob(), **_op_meta())
    import_operation(conn, east_blob(), **_op_meta(filename="east.xlsx"))
    page = build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))
    op = page["operation"]["quarter"]
    assert page["operation"]["imported"] is True
    assert op["current"]["start"] == "2026-10-01" and op["current"]["end"] == "2026-11-20"
    assert op["base"]["start"] == "2026-07-01" and op["base"]["end"] == "2026-08-20"
    assert "实现默认" in op["progress_note"]
    by = {row["region"]: row for row in op["rows"]}
    assert by["全国"]["orders"]["current"] == "15"
    assert by["华东"]["orders"]["current"] == "6"
    assert by["华东"]["orders"]["current"] != "15"
    assert by["华南"]["orders"]["current"] == "未导入"
    assert by["全国"]["vehicles"]["current"] == "9"
    assert "不摊分" in op["reconcile"]["warning"]
    assert "华北" in op["reconcile"]["missing_regions"]
    assert op["reconcile"]["gaps"]["orders"] == "9"
    assert op["reconcile"]["vehicles_compared"] is False
    dumped = json.dumps(op, ensure_ascii=False)
    assert "万元" not in dumped
    assert "不含税" not in dumped
    assert "未注明" in dumped


def _insert_operation(conn, *, week, scope, role, orders, vehicles, output="100.00", period_start="2026-10-01", period_end="2026-12-18"):
    summary = {
        "grain": "region", "scope": scope,
        "summary": {
            "orders": str(orders), "vehicles": str(vehicles), "output": output,
            "labor": output, "parts": "0.00", "other": "0.00",
        },
        "detail_rows": 1, "business_types": [], "detail_sums": {},
        "sheet_name": "测试", "metric_source": "test", "field_sources": {},
    }
    conn.execute(
        """INSERT INTO weekly_imports(
               kind, week_start, scope, compare_role, period_start, period_end, quarter_start, year, quarter,
               stat_type, report_type, exported_at, source_filename, sha256, sheet_name, revision,
               status, created_at, created_by, quality_json, summary_json, payload)
           VALUES ('operation',?,?,?,?,?, '', NULL, NULL, '', '', '2026-12-18 09:00:00 +08:00', ?, ?, '测试', 1,
                   'active', '2026-12-18 09:00:00', 'test', '[]', ?, X'00')""",
        (week, scope, role, period_start, period_end, f"{scope}.xlsx", f"sha-{week}-{scope}-{role}",
         json.dumps(summary, ensure_ascii=False)),
    )
    conn.commit()


def test_historical_week_shows_huazhong1_and_huazhong2_without_summing(conn):
    from reportdb.weekly_report import build_weekly_page

    week = "2026-12-14"
    _insert_operation(conn, week=week, scope="华中1", role="quarter", orders=11, vehicles=7)
    _insert_operation(conn, week=week, scope="华中2", role="quarter", orders=22, vehicles=8)
    page = build_weekly_page(conn, week, today=date(2026, 12, 18))
    rows = page["operation"]["quarter"]["rows"]
    names = [row["region"] for row in rows]
    assert "华中" not in names
    assert names.index("华中1") == names.index("华北") + 1
    assert names[-1] == "华中2"
    by = {row["region"]: row for row in rows}
    assert by["华中1"]["orders"]["current"] == "11" and by["华中1"]["vehicles"]["current"] == "7"
    assert by["华中2"]["orders"]["current"] == "22" and by["华中2"]["vehicles"]["current"] == "8"
    assert by["华中1"]["orders"]["current"] != "33" and by["华中1"]["vehicles"]["current"] != "15"
    # 月份表与评论 key 也沿用历史口径
    month_rows = page["operation"]["months"]["rows"]
    month_by = {row["region"]: row for row in month_rows}
    assert "华中1" in month_by and "华中2" in month_by and "华中" not in month_by
    assert "华中1" in page["commentary"] and "华中2" in page["commentary"]
    # 不改写库里的历史 scope
    assert sorted(r[0] for r in conn.execute("SELECT scope FROM weekly_imports WHERE week_start=?", (week,))) == ["华中1", "华中2"]


def test_new_or_empty_week_shows_merged_huazhong(conn):
    from reportdb.weekly_report import build_weekly_page

    empty = build_weekly_page(conn, "2026-12-14", today=date(2026, 12, 18))
    empty_names = [row["region"] for row in empty["operation"]["quarter"]["rows"]]
    assert "华中" in empty_names and "华中1" not in empty_names and "华中2" not in empty_names

    week = "2026-12-21"
    _insert_operation(conn, week=week, scope="华中", role="quarter", orders=33, vehicles=15,
                      period_start="2026-10-01", period_end="2026-12-23")
    merged = build_weekly_page(conn, week, today=date(2026, 12, 23))
    names = [row["region"] for row in merged["operation"]["quarter"]["rows"]]
    assert "华中" in names and "华中1" not in names and "华中2" not in names
    by = {row["region"]: row for row in merged["operation"]["quarter"]["rows"]}
    assert by["华中"]["orders"]["current"] == "33" and by["华中"]["vehicles"]["current"] == "15"

    # 同一周即使还残留旧 scope，只要已有华中导入，也只显示合并口径
    _insert_operation(conn, week=week, scope="华中1", role="quarter", orders=11, vehicles=7,
                      period_start="2026-10-01", period_end="2026-12-23")
    both = build_weekly_page(conn, week, today=date(2026, 12, 23))
    both_names = [row["region"] for row in both["operation"]["quarter"]["rows"]]
    assert "华中" in both_names and "华中1" not in both_names and "华中2" not in both_names


def test_blank_role_week_row_is_not_quarter_data(conn):
    from reportdb.weekly_report import build_weekly_page

    conn.execute(
        """INSERT INTO weekly_imports(
               kind, week_start, scope, compare_role, period_start, period_end, exported_at, sha256,
               revision, status, created_at, quality_json, summary_json, payload)
           VALUES ('operation','2026-11-16','全国','','2026-11-16','2026-11-19',
                   '2026-11-20 14:25:35 +08:00','abc',1,'active','2026-11-20',
                   '[]','{"summary":{"orders":"6246","vehicles":"1","output":"1.00","labor":"1.00","parts":"0.00","other":"0.00"}}',
                   X'00')"""
    )
    conn.commit()
    page = build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))
    assert page["operation"]["quarter"]["rows"][0]["orders"]["current"] == "未导入"
    assert "6246" not in json.dumps(page["operation"], ensure_ascii=False)


def test_quarter_base_zero_and_year_missing(conn):
    from reportdb.weekly_report import build_weekly_page, import_operation

    import_operation(conn, national_blob(), **_op_meta())
    zero = xlsx(OP_HEADERS, [
        op_row("全国", "全国", "全国", "0", "0", "定期保养", "0.00", "0.00", "0.00", "0.00"),
        op_row("汇总", "", "", "0", "0", "", "0.00", "0.00", "0.00", "0.00"),
    ])
    import_operation(conn, zero, **_op_meta(
        span="quarter_base", period_start="2026-07-01", period_end="2026-08-20",
        as_of="2026-11-20", filename="base.xlsx"))
    page = build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))
    national = next(r for r in page["operation"]["quarter"]["rows"] if r["region"] == "全国")
    assert national["orders"]["current"] == "15"
    assert national["orders"]["base"] == "0"
    assert national["orders"]["change"] == "不可比"
    import_operation(conn, national_blob(), **_op_meta(
        span="year", period_start="2026-01-01", period_end="2026-11-20", filename="year.xlsx"))
    page = build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))
    year = next(r for r in page["operation"]["year"]["rows"] if r["region"] == "全国")
    assert year["orders"]["current"] == "15"
    assert conn.execute(
        "SELECT COUNT(*) FROM weekly_imports WHERE compare_role='year' AND status='active'"
    ).fetchone()[0] == 1


def test_indicators_use_summary_and_operation_stays_on_receipt_export(conn):
    from test_reportdb_calc import make_data

    from reportdb import calc
    from reportdb.ingest import ingest_datasets
    from reportdb.weekly_report import build_weekly_page, import_operation

    data, origin = make_data(conn)
    ingest_datasets(conn, "2026-11-18", data, source="t", origin_renewal=origin)
    first = calc.compute(conn, "2026-11-18")["summary"].blocks[0]
    page = build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))
    ind = page["indicators"]
    assert ind["status"] == "ready"
    assert ind["source"] == "reportdb.calc.compute"
    assert ind["result_table"] == "report_results" and ind["table_key"] == "summary"
    assert ind["snapshot_date"] == "2026-11-18"
    assert ind["computed_at"]
    metric = ind["metrics"][0]
    assert metric["key"] == "first" and metric["title"] == "首保实施率"
    national = metric["cells"][0]
    assert national["region"] == "全国"
    assert national["den"] == first.total[1] and national["num"] == first.total[2]
    south = next(c for c in metric["cells"] if c["region"] == "华南")
    assert south["below"] is True
    assert "品情" not in json.dumps(ind, ensure_ascii=False)
    assert "服务管理主表" in ind["period_note"] and "不是另一套季度累计" in ind["period_note"]
    import_operation(conn, national_blob(), **_op_meta())
    page = build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))
    op = page["operation"]
    assert op["source"] == "dms_service_operation_receipt"
    assert "汇总行" in op["note"] and "不用总表自算结果代替" in op["note"]
    orders = next(r for r in op["quarter"]["rows"] if r["region"] == "全国")
    assert orders["orders"]["current"] == "15"
    assert orders["vehicles"]["current"] == "9"
    assert orders["output"]["current"] == "0.12"
    assert orders["output"]["current_yuan"] == "120.00"
    assert orders["labor"] == "0.04"
    assert page["indicators"]["metrics"][0]["cells"][0]["num"] != 15
    stored = json.loads(conn.execute(
        "SELECT summary_json FROM weekly_imports WHERE kind='operation' AND compare_role='quarter' AND scope='全国'"
    ).fetchone()[0])
    assert stored["metric_source"] == "dms_service_operation_receipt"
    assert stored["summary"]["vehicles"] == "9"


def test_commentary_starts_empty_and_persists(conn):
    from reportdb.weekly_report import build_weekly_page, save_commentary

    save_commentary(conn, "2026-11-16", "华南", "   ", "sup")
    assert build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))["commentary"]["华南"] == ""
    save_commentary(conn, "2026-11-16", "华南", "到店减少", "sup")
    assert build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))["commentary"]["华南"] == "到店减少"
    assert "到店减少" in conn.execute("SELECT detail FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()[0]


def test_current_week_without_import_is_blank(conn):
    from reportdb.weekly_report import build_weekly_page

    page = build_weekly_page(conn, None, today=date(2026, 11, 20))
    assert page["week_start"] == "2026-11-16"
    assert page["operation"]["imported"] is False
    assert page["indicators"]["status"] == "pending"
    assert "待计算" in page["indicators"]["period_note"]
    text = json.dumps(page, ensure_ascii=False)
    assert "6402712.72" not in text
    assert "6246" not in text
    assert page["operation"]["quarter"]["current"] is None
    assert page["operation"]["year"]["current"] is None


def test_collector_plans_without_dms_and_keeps_daily_schedule():
    from reportdb.weekly_report import collect_weekly_sources

    plan = collect_weekly_sources(as_of="2026-11-20", regions=["华东"])
    assert plan["live"] is False and plan["verified_against_dms"] is False
    assert plan["time"] == "14:45" and plan["weekday"] == "friday"
    assert [job["span"] for job in plan["jobs"] if job["scope"] == "全国"] == [
        "quarter", "quarter_base", "month",
    ]
    seven = ["华北", "华东", "华南", "华中1", "西南", "西北", "华中2"]
    full = collect_weekly_sources(as_of="2026-11-20", regions=seven)
    quarter_jobs = [job for job in full["jobs"] if job["span"] in {"quarter", "quarter_base"}]
    month_jobs = [job for job in full["jobs"] if job["span"] == "month"]
    assert len(quarter_jobs) == 16
    assert len(month_jobs) == 8
    assert {job["period_end"] for job in month_jobs} == {"2026-11-20"}
    assert len(full["month_backfill"]) == 80
    assert not any(job["span"] in {"year", "year_base"} for job in full["jobs"] + full["month_backfill"])
    assert plan["jobs"][0]["filters"]["统计类型"] == "收款"
    assert plan["jobs"][0]["filters"]["报表类型"] == "日报"
    assert plan["jobs"][0]["filters"]["业务门店"] == ""
    with pytest.raises(RuntimeError, match="不要从这里连接 DMS"):
        collect_weekly_sources(live=True)
    root = Path(__file__).resolve().parent.parent
    settings = json.loads((root / "config" / "crawl_settings.json").read_text())
    assert settings["schedule"] == "08:30"
    weekly = json.loads((root / "config" / "weekly_crawl.json").read_text())
    assert weekly["time"] == "14:45" and weekly["daily_schedule_unchanged"] == "08:30"
    pipeline = (root / "scripts" / "run_pipeline.py").read_text()
    assert "weekly_import" not in pipeline
    assert "weekly_operation_crawl" not in pipeline


def _login(client, username, password):
    page = client.get("/login")
    token = re.search(r'name="csrf" value="([^"]+)"', page.text).group(1)
    got = client.post("/login", data={"username": username, "password": password, "csrf": token, "next": "/"},
                      follow_redirects=False)
    assert got.status_code == 303
    return token


def test_weekly_page_nav_and_roles(conn, tmp_path):
    service.create_user(conn, "boss", "boss-password-1", role="admin")
    service.create_user(conn, "viewer1", "viewer-password-1", role="viewer")
    service.create_user(conn, "sup1", "supervisor-password-1", role="supervisor", supervisor_name="华东督导")
    conn.execute("UPDATE stores SET supervisor='华东督导' WHERE region LIKE '华东%'")
    if conn.execute("SELECT COUNT(*) FROM stores WHERE supervisor='华东督导'").fetchone()[0] == 0:
        conn.execute("INSERT INTO stores(code,name,region,seq,active,supervisor) VALUES ('HD_TEST','华东测试店','华东区',999,1,'华东督导')")
    conn.commit()
    db = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    conn.close()
    from reportdb.webapp import create_app

    viewer = TestClient(create_app(db))
    _login(viewer, "viewer1", "viewer-password-1")
    page = viewer.get("/reports/weekly")
    assert page.status_code == 200
    assert "猛士周报" in page.text
    assert 'href="/reports/weekly"' in page.text
    assert "当年月经营数据" in page.text and "季度环比" in page.text
    assert page.text.find("当年月经营数据") < page.text.find("季度环比")
    assert "服务指标" in page.text
    assert "收款工单数" in page.text
    assert "未导入" in page.text
    quarter_note = viewer.get("/reports/weekly", params={"tab": "quarter"})
    assert "不是严格来厂台次" in quarter_note.text
    assert "万元" not in page.text
    assert "不含税" not in page.text
    assert "未注明" in quarter_note.text
    assert "6402712" not in page.text
    assert viewer.get("/reports/weekly/import").status_code == 403
    admin = TestClient(create_app(db))
    _login(admin, "boss", "boss-password-1")
    assert "猛士周报" in admin.get("/").text or admin.get("/reports/weekly").status_code == 200
    form = admin.get("/reports/weekly/import")
    assert form.status_code == 200
    csrf = re.search(r'name="csrf" value="([^"]+)"', form.text).group(1)
    posted = admin.post(
        "/reports/weekly/import",
        data={
            "csrf": csrf, "kind": "operation", "week": "2026-11-16", "span": "quarter",
            "period_start": "2026-10-01", "period_end": "2026-11-20",
            "exported_at": "2026-11-20 14:25:35", "timezone": "+08:00",
            "stat_type": "收款", "report_type": "日报", "tab": "quarter",
        },
        files={"file": ("national.xlsx", national_blob(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        follow_redirects=False,
    )
    assert posted.status_code == 303
    imported = admin.get(urljoin(str(posted.url), posted.headers["location"]))
    assert imported.status_code == 200 and "已写入周快照" in imported.text
    assert 'id="shot-quarter"' in imported.text
    shown = admin.get("/reports/weekly", params={"week": "2026-11-16"})
    assert "经营数据" in shown.text and "当年月经营数据" in shown.text and "季度环比" in shown.text
    assert shown.text.find("当年月经营数据") < shown.text.find("季度环比")
    assert shown.text.find("<h2>经营数据</h2>") < shown.text.find("<h2>服务指标</h2>")
    assert "年度同比" not in shown.text and "shot-year" not in shown.text and "截图：年度" not in shown.text
    assert "来自DMS收款报表" in shown.text
    assert "未填写" in shown.text
    assert "shot-months" in shown.text and "shot-quarter" not in shown.text
    assert "view=months&metric" not in shown.text
    assert "产值（千元）" in shown.text and "收款工单数" in shown.text and "来厂车辆数（去重）" in shown.text
    assert "18.10" not in shown.text
    quarter = admin.get("/reports/weekly", params={"week": "2026-11-16", "tab": "quarter"})
    assert "2026-10-01" in quarter.text and "2026-08-20" in quarter.text
    assert "实现默认" in quarter.text
    assert "上周同进度" not in quarter.text and "364" not in quarter.text
    assert ">15<" in quarter.text or "15" in quarter.text
    shot_op = quarter.text.split('id="shot-operation"', 1)[1].split('id="shot-quarter"', 1)[1]
    shot_kpi = shown.text.split('id="shot-kpi"', 1)[1].split('id="weekly-edit"', 1)[0]
    assert 'class="bar-chart"' in shot_op
    assert "<textarea" not in shot_kpi
    assert "<details class=\"weekly-audit\">" in shot_op
    assert "<details class=\"weekly-audit\" open" not in shot_op
    visible_op = shot_op.split("<details", 1)[0]
    assert "不摊分" not in visible_op
    assert "差额保留" not in visible_op
    assert "不摊分" in shot_op
    link = re.search(r'href="(weekly/imports/\d+/source\.xlsx)"', shown.text)
    assert link
    source_url = urljoin(str(shown.url), link.group(1))
    assert admin.get(source_url).status_code == 200
    assert viewer.get(source_url).status_code == 403
    sup = TestClient(create_app(db))
    _login(sup, "sup1", "supervisor-password-1")
    sup_page = sup.get("/reports/weekly", params={"week": "2026-11-16"})
    csrf2 = re.search(r'name="csrf" value="([^"]+)"', sup_page.text).group(1)
    saved = sup.post("/reports/weekly/commentary", data={
        "csrf": csrf2, "week": "2026-11-16", "region": "华东", "body": "", "tab": "quarter",
    })
    assert saved.history[0].status_code == 303
    assert saved.status_code == 200 and "已保存原因" in saved.text
    assert 'id="shot-quarter"' in saved.text
    again = sup.get("/reports/weekly", params={"week": "2026-11-16"}).text
    assert "出口车挂店导致" not in again
    assert "示例数据，非实际经营数据" not in again
    demo_q = admin.get("/reports/weekly/demo", params={"view": "quarter"})
    assert demo_q.status_code == 200
    qchunk = demo_q.text.split('id="shot-quarter"', 1)[1].split("</article>", 1)[0]
    assert "示例数据，非实际经营数据" in demo_q.text
    assert "来自DMS收款报表" in qchunk
    assert 'data-chart="vehicles"' in qchunk
    assert 'data-value="142"' in qchunk
    assert "各区总产值（千元）" in qchunk
    assert "48,840.00" in qchunk
    assert "各区收款工单数（单）" in qchunk
    assert "各区来厂车辆数（去重）" in qchunk
    assert "上季度同期" in qchunk
    assert "对比期" not in qchunk
    assert "横轴" not in qchunk
    assert "金额单位未注明" not in qchunk
    assert "vbar now" in qchunk
    assert "折线" not in demo_q.text
    assert "calc.compute" not in qchunk
    demo_y = admin.get("/reports/weekly/demo", params={"view": "year"})
    assert "shot-year" not in demo_y.text and "年度同比" not in demo_y.text and "去年同期" not in demo_y.text
    assert "上季度同期" in demo_y.text
    demo_i = admin.get("/reports/weekly/demo", params={"view": "indicators"})
    ichunk = demo_i.text.split('id="shot-kpi"', 1)[1].split("</section>", 1)[0]
    assert "使用系统计算结果" in ichunk
    assert "暂无数据" in ichunk
    assert "首保实施率" in ichunk and "招揽实施率" in ichunk
    assert 'class="bad"' in ichunk
    assert "mbar" not in ichunk
    assert "到店比上季少" in ichunk
    assert ichunk.find('data-region="全国"') < ichunk.find('data-region="华北"')
    assert "横轴" not in ichunk
    assert "calc.compute" not in ichunk
    assert "980" not in again


@pytest.mark.parametrize("demo", [False, True])
def test_weekly_tabs_and_screenshots(conn, tmp_path, demo):
    from reportdb.webapp import create_app

    service.create_user(conn, "weekly-admin", "weekly-password-1", role="admin")
    client = TestClient(create_app(tmp_path / "t.sqlite3"))
    _login(client, "weekly-admin", "weekly-password-1")
    path = "/reports/weekly" + ("/demo" if demo else "")
    week = "2026-11-16"
    panels = {"months": "shot-months", "quarter": "shot-quarter", "indicators": "shot-kpi"}
    topbar = '<header class="topbar" id="topbar"'

    def assert_navigation(page):
        assert page.status_code == 200
        assert topbar in page.text and 'id="mainmenu"' in page.text
        assert 'href="/reports/weekly" class="cur"' in page.text  # 应用输出根绝对链接，线上网关 sub_filter 改写到 /report/
        css = "\n".join(re.findall(r"<style>(.*?)</style>", page.text, re.S))
        css = re.sub(r"/\*.*?\*/|@media\s+print\s*\{(?:[^{}]|\{[^{}]*\})*\}", "", css, flags=re.S)
        assert not re.search(
            r"[.#]topbar\b\s*(?:,[^{}]*)?\{[^{}]*\b(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", css
        )

    def assert_full_report(page, tab):
        assert_navigation(page)
        assert '<header class="ant-page-header">' in page.text and "data-weekly-shot" not in page.text
        other_tab = "months" if tab == "quarter" else "quarter"
        assert f'id="{panels[tab]}"' in page.text and f'id="{panels[other_tab]}"' not in page.text
        assert 'id="shot-kpi"' in page.text
        assert ('class="ant-card history-card"' in page.text) is not demo
        assert ("<summary>填写原因</summary>" in page.text) is not demo
        assert ("示例数据，非实际经营数据" in page.text) is demo
        assert ("导入 Excel</a>" in page.text) is not demo
        if not demo:
            assert f'name="tab" value="{tab}"' in page.text
            assert "（本周）" in page.text

    page = client.get(path, params={"week": week})
    assert_full_report(page, "months")
    tabs = re.search(r"data-operation-tabs>(.*?)</div>", page.text, re.S)[1]
    tab_links = re.findall(r'href="([^"]+)"', tabs)
    for tab, href in zip(("months", "quarter"), tab_links, strict=True):
        href = unescape(href)
        assert href.startswith("?")
        url = urlsplit(urljoin(str(page.url), href))
        assert url.path == path and parse_qs(url.query) == {"week": [week], "tab": [tab]}
        assert_full_report(client.get(url.geturl()), tab)

    for view in (*panels, "year"):
        shot = "quarter" if view == "year" else view
        captured = client.get(path, params={"week": week, "view": view})
        assert_navigation(captured)
        assert f'data-weekly-shot="{shot}"' in captured.text
        for panel in panels.values():
            assert (f'id="{panel}"' in captured.text) is (panel == panels[shot])
        for hidden in ("data-operation-tabs", 'class="ant-card history-card"', "<summary>填写原因</summary>",
                       '<details class="weekly-audit">'):
            assert hidden not in captured.text
        back = unescape(re.search(r'href="([^"]+)">返回完整周报</a>', captured.text)[1])
        assert back.startswith("?")
        url = urlsplit(urljoin(str(captured.url), back))
        tab = "quarter" if shot == "quarter" else "months"
        assert url.path == path and parse_qs(url.query) == {"week": [week], "tab": [tab]}
        assert_full_report(client.get(url.geturl()), tab)

    assert_full_report(client.get(path, params={"view": "invalid", "tab": "invalid"}), "months")


def test_weekly_viewer_under_asgi_prefix(conn, tmp_path):
    from reportdb.webapp import create_app

    service.create_user(conn, "weekly-viewer", "weekly-password-1", role="viewer")
    client = TestClient(create_app(tmp_path / "t.sqlite3"))
    _login(client, "weekly-viewer", "weekly-password-1")
    # 线上网关会剥掉 /report 前缀再转发，所以这里直接请求后端路径。
    page = client.get("/reports/weekly")
    assert page.status_code == 200 and 'href="/reports/weekly" class="cur"' in page.text
    assert client.get("/reports/weekly/import").status_code == 403


def _captured(job, blob, **overrides):
    from reportdb.weekly_parse import parse_operation_xlsx

    parsed = parse_operation_xlsx(blob)
    echoed = dict(job["filters"])
    echoed["开始日期"] = job["filters"]["开始日期"].replace("-", "/")
    summary = {key: str(parsed["summary"][key]) for key in ("orders", "vehicles", "output")}
    got = {
        "blob": blob, "exported_at": "2026-11-20 13:40:00",
        "readback_before": echoed, "readback_after": dict(echoed),
        "download_is_new": True,
        "query_id": "q-this",
        "summary": summary,
    }
    got.update(overrides)
    if "responses" not in overrides:
        got["responses"] = [
            {"query_id": got["query_id"], "kind": "detail", "status": 200, "filters": dict(job["filters"])},
            {
                "query_id": got["query_id"], "kind": "summary", "status": 200,
                "filters": dict(job["filters"]), "summary_from": "response_body",
                "summary": dict(got["summary"]),
            },
        ]
    return got


def test_weekly_crawl_imports_serial_and_keeps_partial_failure(conn, tmp_path):
    from reportdb.weekly_crawl import prepare_export, readback_mismatches, run_weekly_crawl

    calls = []

    def fetch(job):
        calls.append(job["key"])
        if job["key"].endswith(":quarter_base:华东"):
            raise RuntimeError("下载超时")
        blob = national_blob() if job["scope"] == "全国" else east_blob()
        return _captured(job, blob)

    out = tmp_path / "weekly"
    first = run_weekly_crawl(conn, as_of="2026-11-20", regions=["华东"], fetch=fetch, output_dir=out, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert first["complete"] is False
    assert first["failed"] == ["2026-11-20:quarter_base:华东"]
    assert first["verified_against_dms"] is False
    assert (out / "quarter_全国.xlsx").is_file()
    saved = conn.execute(
        "SELECT COUNT(*) FROM weekly_imports WHERE kind='operation' AND status='active'"
    ).fetchone()[0]
    assert saved == 5
    calls.clear()
    second = run_weekly_crawl(conn, as_of="2026-11-20", regions=["华东"], fetch=fetch, output_dir=out, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert calls == ["2026-11-20:quarter_base:华东"] * 3
    assert second["complete"] is False
    calls.clear()
    later = run_weekly_crawl(conn, as_of="2026-11-27", regions=["华东"], fetch=fetch, output_dir=out, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert later["complete"] is False
    assert calls.count("2026-11-27:quarter:全国") == 1
    assert calls.count("2026-11-27:quarter_base:华东") == 3

    def wrong(job):
        bad = dict(job["filters"])
        bad["统计类型"] = "结算"
        blob = national_blob() if job["scope"] == "全国" else east_blob()
        return {"blob": blob, "exported_at": "2026-11-20 13:40:00", "readback_before": bad, "readback_after": bad}

    blocked = run_weekly_crawl(
        conn, as_of="2026-11-20", regions=["华东"], fetch=wrong, output_dir=tmp_path / "bad", resume=False,
        clock=lambda: datetime(2026, 11, 20, 14, 45),
    )
    assert blocked["complete"] is False
    assert "结算" in blocked["results"][0]["error"]
    assert readback_mismatches({"业务门店": ""}, {"业务门店": "请选择", "备注": ""}) == []
    assert readback_mismatches({"业务门店": ""}, {"业务门店": "", "隐藏条件": "某店"})

    class Form:
        def __init__(self):
            self.values = {}
            self.queries = 0
        def set_filters(self, filters):
            self.values = dict(filters)
            self.values["统计类型"] = "结算"
        def read_filters(self):
            return dict(self.values)
        def query(self):
            self.queries += 1

    form = Form()
    with pytest.raises(Exception, match="查询前"):
        prepare_export(form, {"统计类型": "收款", "报表类型": "日报", "区域": "华东", "业务门店": "", "开始日期": "2026-10-01", "结束日期": "2026-11-20"})
    assert form.queries == 0


def test_stale_summary_and_old_file_are_not_imported(conn, tmp_path):
    from reportdb.weekly_crawl import accept_operation_result, run_weekly_crawl

    kept = tmp_path / "kept" / "year_华东.xlsx"
    kept.parent.mkdir()
    kept.write_bytes(b"already-good")
    filters = {"统计类型": "收款", "报表类型": "日报", "区域": "华东", "业务门店": "", "开始日期": "2026-01-01", "结束日期": "2026-11-20"}
    stale = _captured(
        {"scope": "华东", "filters": filters},
        east_blob(),
        download_is_new=False,
        responses=[
            {"query_id": "q-this", "kind": "detail", "status": 200, "filters": filters},
            {"query_id": "q-this", "kind": "summary", "status": 504, "filters": filters, "summary_from": "response_body"},
            {"query_id": "other", "kind": "summary", "status": 200, "filters": filters, "summary_from": "response_body",
             "summary": {"orders": "843", "vehicles": "522", "output": "1923650.23"}},
        ],
    )
    stale["blob"] = b""
    with pytest.raises(Exception, match="汇总请求失败"):
        accept_operation_result({"scope": "华东", "filters": filters}, stale)

    summed = _captured(
        {"scope": "华东", "filters": filters},
        east_blob(),
        responses=[
            {"query_id": "q-this", "kind": "detail", "status": 200, "filters": filters},
            {"query_id": "q-this", "kind": "summary", "status": 200, "filters": filters, "summary_from": "detail_sum",
             "summary": {"orders": "6", "vehicles": "5", "output": "40.00"}},
        ],
    )
    with pytest.raises(Exception, match="不能把明细"):
        accept_operation_result({"scope": "华东", "filters": filters}, summed)

    def fetch(job):
        blob = national_blob() if job["scope"] == "全国" else east_blob()
        got = _captured(job, blob)
        if job["span"] == "quarter_base" and job["scope"] == "华东":
            got["responses"][1]["summary"] = {"orders": "843", "vehicles": "522", "output": "1923650.23"}
        return got

    out = tmp_path / "kept"
    result = run_weekly_crawl(conn, as_of="2026-11-20", regions=["华东"], fetch=fetch, output_dir=out, resume=False, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert result["complete"] is False
    failed = [item for item in result["results"] if item["span"] == "quarter_base" and item["scope"] == "华东"]
    assert failed and failed[0]["status"] == "failed"
    assert "不一致" in failed[0]["error"]
    assert kept.read_bytes() == b"already-good"
    assert conn.execute(
        "SELECT COUNT(*) FROM weekly_imports WHERE scope='华东' AND compare_role='year'"
    ).fetchone()[0] == 0


def test_summary_response_must_belong_to_this_query(conn, tmp_path):
    from reportdb.weekly_crawl import confirm_query_responses, run_weekly_crawl

    filters = {"统计类型": "收款", "报表类型": "日报", "区域": "华东", "业务门店": "", "开始日期": "2026-01-01", "结束日期": "2026-11-20"}
    summary = {"orders": "6", "vehicles": "4", "output": "40.00"}
    unrelated = [
        {"query_id": "q-this", "kind": "detail", "status": 200, "filters": filters},
        {"query_id": "other", "kind": "summary", "status": 200, "filters": filters, "summary_from": "response_body", "summary": summary},
        {"query_id": "q-this", "kind": "other", "status": 200, "filters": filters},
    ]
    with pytest.raises(Exception, match="汇总响应未观测到"):
        confirm_query_responses(filters, "q-this", unrelated)
    with pytest.raises(Exception, match="汇总响应未观测到"):
        confirm_query_responses(filters, "q-this", [
            {"query_id": "q-this", "kind": "detail", "status": 200, "filters": filters},
        ])
    same = confirm_query_responses(filters, "q-this", [
        {"query_id": "q-this", "kind": "detail", "status": 200, "filters": filters},
        {"query_id": "q-this", "kind": "summary", "status": 200, "filters": filters, "summary_from": "response_body", "summary": summary},
    ])
    assert same == summary

    def fetch(job):
        blob = national_blob() if job["scope"] == "全国" else east_blob()
        return _captured(job, blob)

    out = tmp_path / "same"
    first = run_weekly_crawl(conn, as_of="2026-11-20", regions=[], fetch=fetch, output_dir=out, resume=False, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert first["complete"] is True
    second = run_weekly_crawl(conn, as_of="2026-11-20", regions=[], fetch=fetch, output_dir=out, resume=False, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert second["complete"] is True
    assert all(item["idempotent"] for item in second["results"])


def test_live_fetch_result_imports_the_same_summary(conn, tmp_path, monkeypatch):
    import crawl_district_reports as crawl
    import scripts.weekly_operation_crawl as weekly_script
    from datetime import datetime
    from reportdb.weekly_crawl import classify_page_response, past_friday_deadline, run_weekly_crawl
    from scripts.weekly_operation_crawl import live_fetch

    class Req:
        def __init__(self, post):
            self.post_data = post

    class Resp:
        def __init__(self, status, url, post, body):
            self.status = status
            self.url = url
            self.request = Req(post)
            self._body = body
        def json(self):
            if not isinstance(self._body, dict):
                raise ValueError("not json")
            return self._body

    class Page:
        def __init__(self, mode):
            self.listeners = []
            self.mode = mode
        def on(self, event, fn):
            self.listeners.append(fn)
        def remove_listener(self, event, fn):
            if fn in self.listeners:
                self.listeners.remove(fn)
        def emit(self, resp):
            for fn in list(self.listeners):
                fn(resp)

    class Form:
        def __init__(self, page):
            self.page = page
            self.values = {}
        def set_filters(self, filters):
            self.values = dict(filters)
        def read_filters(self):
            return dict(self.values)
        def read_area_code(self):
            return "SEL"
        def query(self):
            self.page.last_filters = dict(self.values)
            if self.page.mode == "noise":
                self.page.emit(Resp(200, "https://m-dms.dfmc.com.cn/ping", "", {"ok": True}))
                self.page.emit(Resp(200, "https://m-dms.dfmc.com.cn/note", "华东收款日报2026-10-01", {"kind": "summary", "orders": "15", "vehicles": "9", "output": "120.00"}))
                return
            if self.page.mode == "late":
                post = _day_payload("2024-01-01", "2024-01-02", "SEL")
                self.page.emit(Resp(200, "https://m-dms.dfmc.com.cn/old", post, _total_body(998, 1272, "7,620,333.56")))
                return
            post = _day_payload(self.values["开始日期"], self.values["结束日期"], "SEL")
            orders, vehicles, output = ("15", "9", "120.00") if self.values["区域"] == "全国" else ("6", "4", "40.00")
            self.page.emit(Resp(200, "https://m-dms.dfmc.com.cn/detail", post, {"Total": 130}))
            self.page.emit(Resp(200, "https://m-dms.dfmc.com.cn/getTotal", post, _total_body(orders, vehicles, output)))

    same_bytes = {"全国": national_blob(), "华东": east_blob()}

    def export(page, output_dir, **kw):
        if getattr(page, "mode", "") == "late":
            post = _day_payload(page.last_filters["开始日期"], page.last_filters["结束日期"], "SEL")
            page.emit(Resp(200, "https://m-dms.dfmc.com.cn/getTotal", post, _total_body(15, 9, "120.00")))
            page.emit(Resp(200, "https://m-dms.dfmc.com.cn/detail", post, {"Total": 130}))
        blob = same_bytes["全国" if "全国" in kw.get("save_prefix", "") else "华东"]
        path = Path(output_dir) / f"{kw.get('save_prefix', 'x')}{len(list(Path(output_dir).glob('*.xlsx')))}.xlsx"
        path.write_bytes(blob)
        return path

    monkeypatch.setattr(crawl, "click_export_and_save", export)
    monkeypatch.setattr(weekly_script, "open_operation_page", lambda page: None)
    monkeypatch.setattr(weekly_script, "PlaywrightForm", Form)
    monkeypatch.setattr(weekly_script, "beijing_now", lambda: datetime(2026, 11, 20, 14, 45, 0))

    filters = {"统计类型": "收款", "报表类型": "日报", "区域": "全国", "业务门店": "", "开始日期": "2026-10-01", "结束日期": "2026-11-20"}
    assert classify_page_response({"status": 200, "url": "https://x/?q=华东收款日报2026-10-01", "post_data": "", "body": {"kind": "summary", "orders": "15", "vehicles": "9", "output": "120.00"}}, "q", filters) is None
    swapped = dict(filters)
    swapped["开始日期"], swapped["结束日期"] = filters["结束日期"], filters["开始日期"]
    assert classify_page_response({"status": 200, "url": "https://m-dms.dfmc.com.cn/summary", "post_data": json.dumps(swapped, ensure_ascii=False), "body": {"kind": "summary", "orders": "15", "vehicles": "9", "output": "120.00"}}, "q", filters) is None
    with_store = dict(filters)
    with_store["业务门店"] = "某店"
    assert classify_page_response({"status": 200, "url": "https://m-dms.dfmc.com.cn/summary", "post_data": json.dumps(with_store, ensure_ascii=False), "body": {"kind": "summary", "orders": "15", "vehicles": "9", "output": "120.00"}}, "q", filters) is None

    noise = tmp_path / "noise"
    missed = run_weekly_crawl(conn, as_of="2026-11-20", regions=[], fetch=live_fetch(Page("noise"), noise), output_dir=noise, resume=False, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert missed["complete"] is False
    assert "汇总响应未观测到" in missed["results"][0]["error"]
    assert conn.execute("select count(*) from weekly_imports").fetchone()[0] == 0

    out = tmp_path / "chain"
    first = run_weekly_crawl(conn, as_of="2026-11-20", regions=[], fetch=live_fetch(Page("match"), out), output_dir=out, resume=False, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert first["complete"] is True, first["results"][0].get("error")
    meta = json.loads((out / "quarter_全国.json").read_text(encoding="utf-8"))
    assert meta["summary"] == {"orders": "15", "vehicles": "9", "output": "120.00"}
    assert meta["summary_body_parsed"] is True
    stored = json.loads(conn.execute(
        "select summary_json from weekly_imports where scope='全国' and compare_role='quarter' and status='active'"
    ).fetchone()[0])
    assert stored["summary"]["orders"] == "15"
    assert stored["summary"]["vehicles"] == "9"
    assert stored["summary"]["output"] == "120.00"
    second = run_weekly_crawl(conn, as_of="2026-11-20", regions=[], fetch=live_fetch(Page("match"), out), output_dir=out, resume=False, clock=lambda: datetime(2026, 11, 20, 14, 45))
    assert second["complete"] is True
    assert all(item["idempotent"] for item in second["results"])
    late = tmp_path / "late-chain"
    late_run = run_weekly_crawl(
        conn, as_of="2026-11-20", regions=[], fetch=live_fetch(Page("late"), late),
        output_dir=late, resume=False, clock=lambda: datetime(2026, 11, 20, 14, 45),
    )
    assert late_run["complete"] is True, late_run["results"][0].get("error")
    late_meta = json.loads((late / "quarter_全国.json").read_text(encoding="utf-8"))
    assert late_meta["summary"]["orders"] == "15"
    assert "998" not in json.dumps(late_meta["summary"])
    assert past_friday_deadline(datetime(2026, 11, 20, 16, 57)) is True
    assert past_friday_deadline(datetime(2026, 11, 20, 17, 0)) is True
    assert past_friday_deadline(datetime(2026, 11, 20, 16, 56)) is False
    assert past_friday_deadline(datetime(2026, 11, 19, 18, 0)) is False


def test_friday_window_does_not_start_new_exports_and_keeps_other_schedules(conn, tmp_path):
    from datetime import datetime
    from reportdb.weekly_crawl import merge_weekly_schedule, run_weekly_crawl

    from reportdb.weekly_crawl import WeeklyCrawlError
    original = {"pre_minutes": 3, "entries": [
        {"id": "district-form", "time": "08:30"},
        {"id": "accident-evening", "time": "17:00"},
    ]}
    with pytest.raises(WeeklyCrawlError, match="不看星期"):
        merge_weekly_schedule(json.loads(json.dumps(original)))
    calls = []

    ticks = {"n": 0}

    def crossing_clock():
        ticks["n"] += 1
        if ticks["n"] <= 2:
            return datetime(2026, 11, 20, 16, 56)
        return datetime(2026, 11, 20, 16, 57)

    def failing(job):
        calls.append(job["key"])
        raise RuntimeError("下载超时")

    crossed = run_weekly_crawl(
        conn, as_of="2026-11-20", regions=[], fetch=failing, output_dir=tmp_path / "cross",
        resume=False, clock=crossing_clock,
    )
    assert calls == ["2026-11-20:quarter:全国"]
    assert crossed["complete"] is False
    assert "16:57" in crossed["results"][0]["error"]

    calls.clear()

    def fetch(job):
        calls.append(job["key"])
        blob = national_blob() if job["scope"] == "全国" else east_blob()
        return _captured(job, blob)

    stopped = run_weekly_crawl(
        conn, as_of="2026-11-20", regions=["华东"], fetch=fetch, output_dir=tmp_path / "late",
        resume=False, clock=lambda: datetime(2026, 11, 20, 16, 57),
    )
    assert calls == []
    assert stopped["complete"] is False
    assert stopped["gaps"]
    assert conn.execute("select count(*) from weekly_imports").fetchone()[0] == 0


def test_refresh_waits_until_lock_is_held_and_is_released_after():
    from reportdb.weekly_crawl import close_owned_session

    order = []
    close_owned_session(None, refresh=lambda: order.append("refresh"), release=lambda _lock: order.append("release"))
    assert order == []

    def boom():
        order.append("refresh")
        raise RuntimeError("刷新失败")

    with pytest.raises(RuntimeError, match="刷新失败"):
        close_owned_session("lock", refresh=boom, release=lambda held: order.append(("release", held)))
    assert order == ["refresh", ("release", "lock")]


def test_weekly_crawl_cli_does_not_open_dms(tmp_path):
    from scripts.weekly_operation_crawl import main

    code = main(["--db", str(tmp_path / "c.sqlite3"), "--as-of", "2026-11-20", "--regions", "华东",
                 "--output-dir", str(tmp_path / "out")])
    assert code == 0


def test_cli_import(conn, tmp_path, monkeypatch):
    blob = tmp_path / "east.xlsx"
    blob.write_bytes(east_blob())
    db = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setenv("REPORTDB_PATH", str(db))
    from reportdb.weekly_import import main

    code = main([
        "operation", "--file", str(blob), "--week", "2026-11-16", "--span", "quarter",
        "--period-start", "2026-10-01", "--period-end", "2026-11-20",
        "--exported-at", "2026-11-20 14:25:35", "--actor", "cli",
    ])
    assert code == 0
    row = conn.execute("SELECT scope, status FROM weekly_imports").fetchone()
    assert row["scope"] == "华东" and row["status"] == "active"
    again = main([
        "operation", "--file", str(blob), "--week", "2026-11-16", "--span", "quarter",
        "--period-start", "2026-10-01", "--period-end", "2026-11-20",
        "--exported-at", "2026-11-20 14:25:35",
    ])
    assert again == 0
    assert conn.execute("SELECT COUNT(*) FROM weekly_imports").fetchone()[0] == 1


def test_cli_month_import_keeps_history_and_rejects_bad_windows(conn, tmp_path, monkeypatch):
    from reportdb.weekly_crawl import plan_month_backfill
    from reportdb.weekly_import import main
    from reportdb.weekly_report import build_weekly_page, import_operation

    import_operation(conn, national_blob(), **_op_meta())
    import_operation(conn, national_blob(), **_op_meta(
        span="year", period_start="2026-01-01", period_end="2026-11-20", filename="year.xlsx"))
    db = Path(conn.execute("PRAGMA database_list").fetchone()[2])
    monkeypatch.setenv("REPORTDB_PATH", str(db))
    national = tmp_path / "national-jan.xlsx"
    national.write_bytes(national_blob())
    base = [
        "operation", "--file", str(national), "--week", "2026-11-23", "--scope", "全国",
        "--exported-at", "2026-11-23 09:10:00", "--as-of", "2026-11-23", "--actor", "cli",
    ]
    assert main([*base, "--span", "month", "--period-start", "2026-01-01", "--period-end", "2026-01-31"]) == 0
    assert main([*base, "--span", "month", "--period-start", "2026-01-01", "--period-end", "2026-01-31"]) == 0
    assert main([*base, "--span", "month", "--period-start", "2026-11-01", "--period-end", "2026-11-23"]) == 0
    assert main([*base, "--span", "month", "--period-start", "2026-01-01", "--period-end", "2026-01-30"]) == 1
    assert main([*base, "--span", "month", "--period-start", "2026-02-01", "--period-end", "2026-01-31"]) == 1
    assert main([*base, "--span", "month", "--period-start", "2026-11-01", "--period-end", "2026-11-30"]) == 1
    assert main([*base, "--span", "month", "--period-start", "2026-01-01", "--period-end", "2026-01-31", "--scope", "华东"]) == 1
    row = conn.execute(
        "SELECT compare_role, period_start, period_end, exported_at FROM weekly_imports WHERE compare_role='month:2026-01' AND status='active'"
    ).fetchone()
    assert row["period_start"] == "2026-01-01" and row["period_end"] == "2026-01-31"
    assert row["exported_at"].startswith("2026-11-23 09:10:00")
    assert conn.execute(
        "SELECT COUNT(*) FROM weekly_imports WHERE compare_role='year' AND status='active'"
    ).fetchone()[0] == 1
    page = build_weekly_page(conn, "2026-11-23", today=date(2026, 11, 23))
    nation = next(item for item in page["operation"]["months"]["rows"] if item["region"] == "全国")
    assert nation["cells"]["2026-01"]["imported"] is True
    assert nation["cells"]["2026-01"]["orders"] == "15"
    assert nation["cells"]["2026-11"]["orders"] == "15"
    assert nation["cells"]["2026-10"]["orders"] == "未导入"
    assert "18.10" not in json.dumps(page["operation"]["months"])
    missing = {job["month"] for job in plan_month_backfill(date(2026, 11, 23), [], conn)}
    assert "2026-01" not in missing and "2026-10" in missing
    revised = ["2026-11-23 18:00:00" if item == "2026-11-23 09:10:00" else item for item in base]
    assert main([*revised, "--span", "month", "--period-start", "2026-01-01", "--period-end", "2026-01-31"]) == 2
    assert main([*revised, "--span", "month", "--period-start", "2026-01-01", "--period-end", "2026-01-31", "--revision"]) == 0
    assert conn.execute(
        "SELECT COUNT(*) FROM weekly_imports WHERE compare_role='month:2026-01' AND status='active'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM weekly_imports WHERE compare_role='month:2026-01' AND status='superseded'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT exported_at FROM weekly_imports WHERE compare_role='month:2026-01' AND status='active'"
    ).fetchone()[0].startswith("2026-11-23 18:00:00")
    assert conn.execute(
        "SELECT COUNT(*) FROM weekly_imports WHERE compare_role='quarter' AND status='active'"
    ).fetchone()[0] == 1
    assert conn.execute(
        "SELECT COUNT(*) FROM weekly_imports WHERE compare_role='year' AND status='active'"
    ).fetchone()[0] == 1


def _sample_dir():
    env = os.environ.get("MHERO_WEEKLY_SAMPLE_DIR", "").strip()
    candidates = [Path(env)] if env else []
    candidates.append(Path("/home/ubuntu/.cursor/projects/agent-repos-mhero-district-form/uploads"))
    for folder in candidates:
        if folder.is_dir() and any(folder.glob("*.xlsx")):
            return folder
    return None


def test_real_samples_parse_and_do_not_bind_as_current_week(conn):
    folder = _sample_dir()
    if folder is None:
        pytest.skip("本机没有经营/KPI 样本")
    from reportdb.weekly_parse import WeeklyParseError, parse_kpi_xlsx, parse_operation_xlsx
    from reportdb.weekly_report import WeeklyImportError, build_weekly_page, import_operation

    national = east = kpi = None
    national_bytes = None
    for path in folder.glob("*.xlsx"):
        blob = path.read_bytes()
        try:
            parsed = parse_operation_xlsx(blob)
        except WeeklyParseError:
            parsed = None
        if parsed and parsed["summary"]["orders"] == Decimal("6246"):
            national, national_bytes = parsed, blob
        elif parsed and parsed["summary"]["orders"] == Decimal("728"):
            east = parsed
        else:
            try:
                book = parse_kpi_xlsx(blob)
            except WeeklyParseError:
                book = None
            if book and book["row_count"] == 774:
                kpi = book
    assert national and east and kpi and national_bytes
    assert national["scope"] == "全国"
    assert national["summary"]["vehicles"] == Decimal("3135")
    assert national["summary"]["output"] == Decimal("6402712.72")
    assert national["detail_sums"]["vehicles"] != national["summary"]["vehicles"]
    assert national["summary"]["labor"] + national["summary"]["parts"] + national["summary"]["other"] == national["summary"]["output"]
    assert east["scope"] == "华东"
    assert east["summary"]["vehicles"] == Decimal("370")
    assert east["summary"]["output"] == Decimal("631854.40")
    assert kpi["unique_stores"] == 774
    assert kpi["duplicate_groups"] == 0
    assert kpi["blank_region_rows"] == 596
    assert kpi["periods"] == ["2026年Q4"]
    assert kpi["rollup_ok"] is True
    assert kpi["national"]["first"]["num"] == Decimal("980")
    assert kpi["national"]["first"]["den"] == Decimal("2488")
    assert kpi["regions"]["无区域"]["first"]["den"] == Decimal("1476")
    for span in ("quarter", "year"):
        with pytest.raises(WeeklyImportError):
            import_operation(
                conn, national_bytes, week_start="2026-11-16", span=span, period_start="2026-11-01",
                period_end="2026-11-19", exported_at="2026-11-20 14:25:35", filename="sample.xlsx", actor="test",
            )
    page = build_weekly_page(conn, None, today=date(2026, 11, 20))
    assert page["operation"]["imported"] is False
    assert "6402712.72" not in json.dumps(page, ensure_ascii=False)


def test_month_windows_reuse_snapshots_and_keep_gaps(conn, tmp_path):
    from datetime import timedelta
    from reportdb.weekly_crawl import plan_month_backfill, run_weekly_crawl
    from reportdb.weekly_parse import WeeklyParseError, month_window
    from reportdb.weekly_report import WeeklyImportError, build_weekly_page, demo_board, import_operation

    assert month_window(date(2026, 11, 20), "2026-11")["end"] == date(2026, 11, 20)
    assert month_window(date(2026, 12, 4), "2026-11")["end"] == date(2026, 11, 30)
    assert month_window(date(2024, 3, 1), "2024-02")["end"] == date(2024, 2, 29)
    assert month_window(date(2023, 3, 1), "2023-02")["end"] == date(2023, 2, 28)
    assert month_window(date(2027, 1, 8), "2027-01")["end"] == date(2027, 1, 8)
    assert plan_month_backfill(date(2027, 1, 8), ["华东"]) == []
    with pytest.raises(WeeklyParseError):
        month_window(date(2026, 11, 20), "2026-12")
    with pytest.raises(WeeklyImportError):
        import_operation(conn, national_blob(), **_op_meta(
            span="month", period_start="2026-12-01", period_end="2026-12-31", as_of="2026-11-20"))
    with pytest.raises(WeeklyImportError):
        import_operation(conn, national_blob(), **_op_meta(
            week_start="2026-11-30", span="month", period_start="2026-11-01",
            period_end="2026-11-20", as_of="2026-12-04"))

    import_operation(conn, national_blob(), **_op_meta(
        span="month", period_start="2026-11-01", period_end="2026-11-20",
        as_of="2026-11-20", filename="nov-partial.xlsx"))
    import_operation(conn, national_blob(), **_op_meta())
    page = build_weekly_page(conn, "2026-11-16", today=date(2026, 11, 20))
    months = page["operation"]["months"]
    assert [item["label"] for item in months["columns"]] == [f"{i}月" for i in range(1, 12)]
    nation = next(row for row in months["rows"] if row["region"] == "全国")
    assert nation["cells"]["2026-11"]["orders"] == "15"
    assert nation["cells"]["2026-11"]["vehicles"] == "9"
    assert nation["cells"]["2026-10"]["orders"] == "未导入"
    assert "2026-12" not in nation["cells"]

    october_as_of = date(2026, 11, 6)
    october_week = october_as_of - timedelta(days=october_as_of.weekday())
    import_operation(conn, national_blob(), **_op_meta(
        week_start=october_week.isoformat(), span="month", period_start="2026-10-01",
        period_end="2026-10-31", as_of="2026-11-06", filename="oct.xlsx"))
    missing = {job["month"] for job in plan_month_backfill(date(2026, 12, 4), [], conn)}
    assert "2026-10" not in missing and "2026-11" in missing and "2026-12" not in missing

    calls = []

    def fetch(job):
        calls.append(job["key"])
        blob = national_blob() if job["scope"] == "全国" else east_blob()
        return _captured(job, blob)

    run_weekly_crawl(
        conn, as_of="2026-12-04", regions=[], fetch=fetch, output_dir=tmp_path / "dec",
        resume=False, clock=lambda: datetime(2026, 12, 4, 14, 45),
    )
    assert not any("2026-10" in key for key in calls)
    assert any(key.endswith(":month:2026-12:全国") for key in calls)
    december_week = date(2026, 12, 4) - timedelta(days=date(2026, 12, 4).weekday())
    december = build_weekly_page(conn, december_week.isoformat(), today=date(2026, 12, 4))
    row = next(item for item in december["operation"]["months"]["rows"] if item["region"] == "全国")
    assert row["cells"]["2026-10"]["imported"] is True
    assert row["cells"]["2026-10"]["vehicles"] == "9"
    assert row["cells"]["2026-11"]["imported"] is False
    assert row["cells"]["2026-12"]["vehicles"] == "9"
    assert "2027-01" not in row["cells"]

    def fail_east(job):
        if job["scope"] == "华东" and job["span"] == "month":
            raise RuntimeError("下载超时")
        return fetch(job)

    failed = run_weekly_crawl(
        conn, as_of="2026-11-13", regions=["华东"], fetch=fail_east, output_dir=tmp_path / "gap",
        resume=False, clock=lambda: datetime(2026, 11, 13, 14, 45),
    )
    assert any(item["span"] == "month" and item["scope"] == "华东" and item["status"] == "failed" for item in failed["results"])
    assert any(item["span"] == "month" and item["scope"] == "全国" and item["status"] == "imported" for item in failed["results"])
    demo = demo_board()["operation"]["months"]
    demo_nation = next(item for item in demo["rows"] if item["region"] == "全国")
    others = [item for item in demo["rows"] if item["region"] != "全国"]
    assert int(demo_nation["cells"]["2026-01"]["vehicles"]) != sum(int(item["cells"]["2026-01"]["vehicles"]) for item in others)


def test_gettotal_contract_accepts_day_mode_and_rejects_conflicts():
    from reportdb.weekly_crawl import classify_page_response, confirm_query_responses

    fixture = json.loads((Path(__file__).parent / "fixtures" / "dms_gettotal_southwest_2026-11-20.json").read_text(encoding="utf-8"))
    expected = dict(fixture["gui"])
    expected["area_code"] = fixture["selected_option_value"]
    raw = fixture["request_body"]
    summary = classify_page_response(
        {"status": 200, "url": "https://m-dms.dfmc.com.cn/getTotal", "post_data": raw, "body": fixture["response_body"]},
        "q", expected,
    )
    detail = classify_page_response(
        {"status": 200, "url": "https://m-dms.dfmc.com.cn/detail", "post_data": raw, "body": {"Total": fixture["detail_total"]}},
        "q", expected,
    )
    assert summary["kind"] == "summary"
    assert summary["summary"] == {"orders": "4998", "vehicles": "1272", "output": "7620333.56"}
    assert detail["kind"] == "detail"
    assert confirm_query_responses(fixture["gui"], "q", [detail, summary])["orders"] == "4998"
    assert "dateStart1,dateEnd1" in raw and "2026-11-30" in raw

    conflict = raw.replace('"dateStart":"2025-01-01"', '"dateStart":"2024-01-01"', 1)
    assert classify_page_response(
        {"status": 200, "url": "https://m-dms.dfmc.com.cn/getTotal", "post_data": conflict, "body": fixture["response_body"]},
        "q", expected,
    ) is None
    other_area = dict(expected)
    other_area["area_code"] = "001"
    assert classify_page_response(
        {"status": 200, "url": "https://m-dms.dfmc.com.cn/getTotal", "post_data": raw, "body": fixture["response_body"]},
        "q", other_area,
    ) is None
    unlabeled = dict(expected)
    unlabeled["area_code"] = ""
    assert classify_page_response(
        {"status": 200, "url": "https://m-dms.dfmc.com.cn/getTotal", "post_data": raw, "body": fixture["response_body"]},
        "q", unlabeled,
    ) is None
    for key, value in (("dirCode", "S1"), ("retRepairType", "保修")):
        changed = raw.replace(f'"{key}":""', f'"{key}":"{value}"')
        assert classify_page_response(
            {"status": 200, "url": "https://m-dms.dfmc.com.cn/getTotal", "post_data": changed, "body": fixture["response_body"]},
            "q", expected,
        ) is None
    chinese = json.dumps(fixture["gui"], ensure_ascii=False)
    assert classify_page_response(
        {"status": 200, "url": "https://m-dms.dfmc.com.cn/getTotal", "post_data": chinese, "body": fixture["response_body"]},
        "q", expected,
    ) is None


def test_real_playwright_download_wait_rejects_late_wrong_period(conn, tmp_path, monkeypatch):
    """下载等待必须让同步 Playwright 派发响应。不能靠测试代码把响应塞进列表。"""
    import threading
    from datetime import date, datetime
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    pw = pytest.importorskip("playwright.sync_api")
    import scripts.weekly_operation_crawl as weekly_script
    from reportdb import weekly_crawl as wc
    from reportdb.weekly_crawl import plan_jobs, run_weekly_crawl
    from scripts.weekly_operation_crawl import live_fetch

    out = tmp_path / "dl"
    out.mkdir()
    blob = xlsx(OP_HEADERS, [
        op_row("全国", "全国", "全国", "998", "1272", "定期保养", "7620333.56", "0", "0", "7620333.56"),
        op_row("汇总", "", "", "998", "1272", "", "7620333.56", "0", "0", "7620333.56"),
    ], "经营报表导出")
    served = {"n": 0}
    html = """<!doctype html><meta charset="utf-8">
<section class="mixButton"><div class="u-btn-left"><button type="button">导出</button></div></section>
<script>
document.querySelector("button").addEventListener("click", () => {
  setTimeout(() => {
    fetch("/late", {method:"POST", headers:{"Content-Type":"application/json"},
      body: JSON.stringify({"statisticalType":"2","reportType":"1","bigAreaId":"009","dateStart":"2024-01-01","dateEnd":"2024-01-02","dateStart1":"2024-01-01","dateEnd1":"2024-01-02","dateStart1,dateEnd1":["2026-11-01","2026-11-30"],"monthStart,monthEnd":[],"dirCode":"","retRepairType":"","month":"","monthEnd":"","monthStart":"","year":"","monthStartEnd":[]})});
  }, 200);
});
</script>"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return
        def do_GET(self):
            body = html.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            (out / "late-download.xlsx").write_bytes(blob)
            served["n"] += 1
            payload = json.dumps({
                "result": "1", "msg": "查询成功",
                "rows": {"bigAreaName": "汇总", "repairOrderNum": 998, "vinNum": 1272, "totalAmount": "7,620,333.56"},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    seen_urls = []
    original = wc.classify_page_response

    def spy(event, query_id, expected):
        seen_urls.append(event.get("url") or "")
        return original(event, query_id, expected)

    class Form:
        def __init__(self, page):
            self.values = {}
        def set_filters(self, filters):
            self.values = dict(filters)
        def read_filters(self):
            return dict(self.values)
        def query(self):
            return None
        def read_area_code(self):
            return "009"

    monkeypatch.setattr(weekly_script, "open_operation_page", lambda page: None)
    monkeypatch.setattr(weekly_script, "PlaywrightForm", Form)
    monkeypatch.setattr(wc, "classify_page_response", spy)
    monkeypatch.setattr(wc, "plan_jobs", lambda *args, **kwargs: [plan_jobs(date(2026, 11, 20), [])[0]])
    binary = os.environ.get("REPORTDB_CHROMIUM") or "/usr/bin/google-chrome"
    try:
        with pw.sync_playwright() as p:
            exe = binary if Path(binary).is_file() else p.chromium.executable_path
            if not Path(exe).is_file():
                pytest.skip("没有可用的 Chromium")
            browser = p.chromium.launch(executable_path=exe, headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/")
            result = run_weekly_crawl(
                conn, as_of="2026-11-20", regions=[], fetch=live_fetch(page, out), output_dir=out,
                resume=False, clock=lambda: datetime(2026, 11, 20, 14, 45),
            )
            browser.close()
    finally:
        server.shutdown()
    assert served["n"] >= 1
    assert any(url.endswith("/late") for url in seen_urls)
    assert result["complete"] is False
    assert "汇总" in (result["results"][0].get("error") or "")
    assert conn.execute("select count(*) from weekly_imports").fetchone()[0] == 0
