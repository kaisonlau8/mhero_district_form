"""系统统一导出「区域各指标情况一览MMDD.xlsx」：5 张汇总表的值（无公式）+ 可选明细 sheet。

外观沿用旧日报：以 assets/daily_report_style.xlsx（旧模板去掉明细页和全部内容后的样式骨架：列宽、字体、
填充、边框、合并单元格、条件格式）为底，把 calc 算出的值按单元格坐标写回，与旧 Excel 的版式一致。
"""
from __future__ import annotations

from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from openpyxl import load_workbook
from openpyxl.cell.cell import MergedCell

from . import calc
from .datasets import DATASETS
from .masking import mask_row
from .tables import Sheet

STYLE = Path(__file__).resolve().parent / "assets" / "daily_report_style.xlsx"
FALLBACK_STYLE = Path(__file__).resolve().parent.parent / "app" / "assets" / "report_template.xlsx"
RANKED_VIEW = {"summary", "direct-stores"}
SUMMARY_NAMES = ["直营店指标", "区域指标排序", "直营店指标排序", "总表", "常备件备库率"]


def report_filename(snap: str) -> str:
    """区域各指标情况一览MMDD.xlsx（与旧日报同名规则）。"""
    d = datetime.strptime(snap, "%Y-%m-%d")
    return f"区域各指标情况一览{d.strftime('%m%d')}.xlsx"


def build_daily_report(conn, snap: str, *, include_detail: bool = False, full_detail: bool = True) -> bytes:
    sheets = calc.compute(conn, snap)
    if STYLE.is_file():
        wb = load_workbook(STYLE)
    else:
        wb = load_workbook(FALLBACK_STYLE)
        for name in list(wb.sheetnames):
            if name not in SUMMARY_NAMES:
                del wb[name]
    by_name = {sh.name: sh for sh in sheets.values()}
    for ws in wb.worksheets:
        sh = by_name.get(ws.title)
        if sh is None:
            continue
        for row in ws.iter_rows():
            for c in row:
                if not isinstance(c, MergedCell) and c.value is not None:
                    c.value = None
        if sh.slug in RANKED_VIEW:   # 总表/直营店指标：每个指标块按名次 1..N 排（只改行顺序，值不变；与「排序」页同序）
            sh = Sheet(sh.slug, sh.name, [b.sorted_copy() for b in sh.blocks], sh.extra_cells, sh.extra_fmts, sh.matrix)
        fm = sh.formats()
        for (r, c), v in sh.grid().items():
            cell = ws.cell(r, c)
            if isinstance(cell, MergedCell):
                continue
            cell.value = v
            if fm.get((r, c)):
                cell.number_format = fm[(r, c)]
    if include_detail:
        for ds in DATASETS:
            ws = wb.create_sheet(ds.template_sheet)
            cols = [c for c, _ in ds.columns]
            heads = [lab for _, lab in ds.columns]
            if ds.key == "stock":
                cols.append("store_code")
                heads.append("门店编码")
            ws.append(heads)
            where = " AND in_scope=1" if ds.has_region else ""
            for r in conn.execute(f"SELECT {','.join(cols)} FROM {ds.table} WHERE snapshot_date=?{where} ORDER BY row_no", (snap,)):
                d = mask_row(ds, dict(r), full_detail)
                ws.append([d[c] for c in cols])
    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_store_daily_report(
    conn,
    snap: str,
    store_codes: set[str],
    store_names: set[str],
    *,
    include_detail: bool = False,
    full_detail: bool = True,
) -> bytes:
    """门店角色专属日报导出：严格仅包含已绑定门店的汇总指标与（可选）本店明细，不含全国或其他门店。"""
    from . import exemptions as ex_mod
    from . import store_indicators as si_mod
    from .export import multi_rows_to_xlsx

    codes_l = {str(c).strip().casefold() for c in (store_codes or set()) if str(c).strip()}
    names_l = {str(n).strip().casefold() for n in (store_names or set()) if str(n).strip()}
    sheets: list[tuple[str, list[str], list[list[Any]]]] = []

    summary_heads = ["门店", "门店编码", "区域"]
    for k in si_mod.ORDER:
        t = ex_mod.INDICATORS[k].title
        summary_heads += [f"{t}完成率", f"{t}·{si_mod.HEADS[k][1]}", f"{t}·{si_mod.HEADS[k][0]}"]
    summary_heads += ["常备件备库率", "备库达标"]

    summary_rows: list[list[Any]] = []
    if codes_l or names_l:
        data = si_mod.compute(conn, snap)
        for st in data["stores"]:
            sc = str(st.get("code") or "").strip().casefold()
            sn = str(st.get("name") or "").strip().casefold()
            if (sc and sc in codes_l) or (sn and sn in names_l):
                line: list[Any] = [st["name"], st["code"], st.get("region") or ""]
                for k in si_mod.ORDER:
                    c = st["ind"][k]
                    line += [c["rate"], c["num"], c["den"]]
                sp = st["spare"]
                line += [sp["rate"], "是" if sp["ok"] else ("否" if sp["rate"] is not None else "")]
                summary_rows.append(line)
    sheets.append(("本店指标汇总", summary_heads, summary_rows))

    if include_detail:
        for ds in DATASETS:
            cols = [c for c, _ in ds.columns]
            heads = [lab for _, lab in ds.columns]
            if ds.key == "stock":
                cols.append("store_code")
                heads.append("门店编码")
            detail_rows: list[list[Any]] = []
            if codes_l or names_l:
                where_parts = ["snapshot_date=?"]
                args: list[Any] = [snap]
                if ds.has_region:
                    where_parts.append("in_scope=1")
                match_parts: list[str] = []
                if ds.store_code_col and codes_l:
                    match_parts.append(
                        f"lower(trim(COALESCE({ds.store_code_col},''))) IN ({','.join('?' * len(codes_l))})"
                    )
                    args.extend(sorted(codes_l))
                if ds.store_name_col and names_l:
                    match_parts.append(
                        f"lower(trim(COALESCE({ds.store_name_col},''))) IN ({','.join('?' * len(names_l))})"
                    )
                    args.extend(sorted(names_l))
                if match_parts:
                    where_parts.append("(" + " OR ".join(match_parts) + ")")
                    for r in conn.execute(
                        f"SELECT {','.join(cols)} FROM {ds.table} WHERE {' AND '.join(where_parts)} ORDER BY row_no",
                        args,
                    ):
                        d = mask_row(ds, dict(r), full_detail)
                        detail_rows.append([d[c] for c in cols])
            sheets.append((ds.template_sheet, heads, detail_rows))

    return multi_rows_to_xlsx(sheets)


def write_daily_report(conn, snap: str, output_dir: Path, **kw) -> Path:
    from datetime import datetime as _dt

    output_dir.mkdir(parents=True, exist_ok=True)
    out = output_dir / report_filename(snap)
    if out.exists():  # 与旧流水线一致：同日重复生成不覆盖
        out = output_dir / f"{out.stem}_{_dt.now().strftime('%H%M%S')}.xlsx"
    out.write_bytes(build_daily_report(conn, snap, **kw))
    return out
