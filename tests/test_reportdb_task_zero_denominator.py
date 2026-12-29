"""直营店招揽的零分母不可与实际 0% 混淆。"""

import io
import json
import re

from openpyxl import load_workbook

from reportdb import calc
from reportdb.db import connect
from reportdb.ingest import ingest_datasets
from test_reportdb_calc import D1, D2, D3, D4, make_data
from test_reportdb_web import app_env, client  # noqa: F401


def block(sheet, key):
    return next(item for item in sheet.blocks if item.key == key)


def test_direct_task_zero_denominator_is_incomparable_and_unranked(conn):
    data, origin = make_data(conn)
    # D1: 1/2，D2: 0/1，D3/D4: 0/0；有分母的真实零仍应是 0%。
    data["task"][2][6] = "待处理"
    ingest_datasets(conn, "2026-01-01", data, source="test", origin_renewal=origin)
    sheets = calc.compute(conn, "2026-01-01")
    task = block(sheets["direct-stores"], "task")
    assert task.rows == [[D1, 2, 1, 0.5, 1], [D2, 1, 1, 0.0, 2],
                         [D3, 0, 0, None, None], [D4, 0, 0, None, None]]
    assert [row[0] for row in block(sheets["direct-ranking"], "task").rows] == [D1, D2, D3, D4]
    assert task.total[:4] == ["合计", 3, 2, 1 / 3]


def test_all_direct_task_denominators_zero_keeps_other_metrics_unchanged(conn):
    data, origin = make_data(conn)
    data["task"] = []
    ingest_datasets(conn, "2026-01-01", data, source="test", origin_renewal=origin)
    direct = calc.compute(conn, "2026-01-01")["direct-stores"]
    task = block(direct, "task")
    assert all(row[1:] == [0, 0, None, None] for row in task.rows)
    assert task.total == ["合计", 0, 0, None, None]
    # 首保仍沿用现有直营店口径，不扩大本次修复范围。
    assert block(direct, "first").rows[2][1:4] == [0, 0, 0]


def test_direct_task_api_and_page_render_zero_denominator_as_missing(client):
    api = client.get("/api/tables/direct-stores").json()
    task = next(item for item in api["blocks"] if item["key"] == "task")
    row = next(item for item in task["rows"] if item[0] == D3)
    assert row[1:5] == [0, 0, None, None]
    page = client.get("/tables/direct-stores", params={"q": D3})
    assert page.status_code == 200
    task_html = page.text.split(">招揽实施率</h2>", 1)[1].split("</tbody>", 1)[0]
    assert ">不可比<" in task_html
    assert ">0.0%<" not in task_html


def test_legacy_saved_zero_denominators_are_safe_on_read_without_db_writes(app_env, client):
    conn = connect(app_env)
    for slug in ("direct-stores", "direct-ranking"):
        raw = conn.execute("SELECT payload FROM report_results WHERE snapshot_date='2026-01-01' AND table_key=?",
                           (slug,)).fetchone()[0]
        payload = json.loads(raw)
        task = next(item for item in payload["blocks"] if item["key"] == "task")
        # 模拟旧版本把无分母与真实零并列排名，零分母店排在真实零前面。
        by_name = {row[0]: row for row in task["rows"]}
        task["rows"] = [[D1, 0, 0, 0, 1], [D2, 1, 1, 0, 1],
                        by_name[D3][:1] + [0, 0, 0, 1], by_name[D4][:1] + [0, 0, 0, 1]]
        with conn:
            conn.execute("UPDATE report_results SET payload=? WHERE snapshot_date='2026-01-01' AND table_key=?",
                         (json.dumps(payload, ensure_ascii=False), slug))

    api = client.get("/api/tables/direct-stores").json()
    task = next(item for item in api["blocks"] if item["key"] == "task")
    assert next(row for row in task["rows"] if row[0] == D1)[1:] == [0, 0, None, None]
    assert next(row for row in task["rows"] if row[0] == D2)[1:] == [1, 1, 0, 1]
    ranking = client.get("/api/tables/direct-ranking").json()
    ranked_task = next(item for item in ranking["blocks"] if item["key"] == "task")
    assert [row[0] for row in ranked_task["rows"]] == [D2, D1, D3, D4]

    page = client.get("/tables/direct-stores", params={"q": D1}).text
    task_html = page.split(">招揽实施率</h2>", 1)[1].split("</tbody>", 1)[0]
    cells = re.findall(r"<td\b[^>]*>(.*?)</td>", task_html)
    assert cells[3:5] == ["不可比", "-"]
    true_zero_page = client.get("/tables/direct-stores", params={"q": D2}).text
    true_zero_html = true_zero_page.split(">招揽实施率</h2>", 1)[1].split("</tbody>", 1)[0]
    true_zero_cells = re.findall(r"<td\b[^>]*>(.*?)</td>", true_zero_html)
    assert true_zero_cells[3:5] == ["0.0%", "1"]
    workbook = load_workbook(io.BytesIO(client.get("/export/tables/direct-stores.xlsx").content), data_only=True)
    sheet = workbook.active
    assert sheet.cell(task["row"] + 2, task["col"] + 3).value is None
    assert sheet.cell(task["row"] + 2, task["col"] + 4).value is None

    stored = json.loads(conn.execute(
        "SELECT payload FROM report_results WHERE snapshot_date='2026-01-01' AND table_key='direct-stores'"
    ).fetchone()[0])
    assert next(b for b in stored["blocks"] if b["key"] == "task")["rows"][0][3:] == [0, 1]
    conn.close()
