#!/usr/bin/env python3
"""DMS 维修工单（事故维修）同步脚本（由 DMS 数据同步控制台统一托管）。

回放路径：
  1. 打开 #datePicker → 日历选近 N 天（默认 30 天）
  2. Open more / 展开
  3. 业务类型 = 事故维修
  4. Query / 查询（JS click，避免重置日期）
  5. 导出 → 捕获下载文件
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
load_dotenv(PLUGIN_ROOT / ".env")

from dfmc_browser_utils import (  # noqa: E402
    DEFAULT_TARGET_URL,
    acquire_export_lock,
    connect_browser_over_cdp,
    ensure_cdp_browser_running,
    find_dms_page,
    get_default_state_file,
    get_export_lock_path,
    get_session_home,
    goto_dms_route,
    hard_refresh_dms,
    release_export_lock,
)
from pipeline_fallback import format_crawl_error  # noqa: E402
from time_utils import beijing_strftime, beijing_today, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

MAINTENANCE_ORDER_ROUTE = "/aftermarketMange/maintenanceManagement/maintenanceOrderSearch"
DMS_HOST = "m-dms.dfmc.com.cn"
CRAWLER_OWNER = "dms_accident_orders"


def date_str(d: date) -> str:
    return d.strftime("%Y-%m-%d")


def validate_logged_in(page: Any) -> None:
    url = page.url
    if DMS_HOST not in url:
        raise RuntimeError(f"Browser not on DMS site. Current URL: {url}")
    if "/login" in url.lower():
        raise RuntimeError("Browser is on the login page. Log in first.")
    if page.locator("input[type='password']").count() > 0:
        raise RuntimeError("Login page detected. Log in first.")


def reset_filters(page: Any) -> None:
    page.evaluate(
        """() => {
          const btns = document.querySelectorAll('section.mixButton button');
          for (const btn of btns) {
            const text = (btn.innerText || '').replace(/\\s+/g, '');
            if (text.includes('重置') || text.toLowerCase().includes('reset')) {
              btn.click();
              return true;
            }
          }
          return false;
        }"""
    )
    page.wait_for_timeout(400)


def _parse_month_text(text: str) -> int:
    m = re.search(r"(\d+)", text)
    if m:
        return int(m.group(1))
    chinese_months = {
        "一月": 1, "二月": 2, "三月": 3, "四月": 4, "五月": 5, "六月": 6,
        "七月": 7, "八月": 8, "九月": 9, "十月": 10, "十一月": 11, "十二月": 12,
    }
    for cn, num in chinese_months.items():
        if cn in text:
            return num
    english_months = {
        "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
        "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    }
    lower = text.strip().lower()
    for en, num in english_months.items():
        if en in lower:
            return num
    return 1


def _navigate_picker_month(page: Any, picker: Any, target_date: date, panel: str) -> None:
    content_class = "is-left" if panel == "left" else "is-right"
    header = picker.locator(f".el-date-range-picker__content.{content_class} .el-date-range-picker__header")
    if header.count() == 0:
        return

    target_year, target_month = target_date.year, target_date.month
    for _ in range(24):
        header_divs = header.locator("div")
        year_month_text = ""
        for i in range(header_divs.count()):
            txt = (header_divs.nth(i).text_content() or "").strip()
            if txt and any(c.isdigit() for c in txt):
                year_month_text = txt
                break
        if not year_month_text:
            break

        parts = year_month_text.split()
        try:
            current_year = int(parts[0])
            current_month = _parse_month_text(" ".join(parts[1:]))
        except (ValueError, IndexError):
            break

        if current_year == target_year and current_month == target_month:
            break

        if (current_year, current_month) > (target_year, target_month):
            btn = header.locator("button.el-icon-arrow-left").first
            if btn.count() == 0:
                btn = header.locator("button.el-icon-d-arrow-left").first
            btn.click()
        else:
            btn = header.locator("button.el-icon-arrow-right").first
            if btn.count() == 0:
                btn = header.locator("button.el-icon-d-arrow-right").first
            btn.click()
        page.wait_for_timeout(200)


def _click_date_cell(page: Any, picker: Any, target_date: date, panel: str) -> None:
    day = target_date.day
    content_class = "is-left" if panel == "left" else "is-right"
    date_table = picker.locator(f".el-date-range-picker__content.{content_class} .el-date-table")
    cells = date_table.locator("td.available span, td.current-month span")
    for i in range(cells.count()):
        text = (cells.nth(i).text_content() or "").strip()
        if text == str(day):
            cells.nth(i).click()
            return
    raise RuntimeError(f"Calendar: day {day} not found in {panel} panel")


def set_arrival_date_range(page: Any, start_date: date, end_date: date) -> None:
    from playwright.sync_api import Error

    editor = page.locator("#datePicker .el-date-editor--daterange").first
    if editor.count() == 0:
        editor = page.locator("#datePicker").first
    if editor.count() == 0:
        editor = page.locator(".el-date-editor--daterange").first
    editor.click()
    page.wait_for_timeout(400)

    picker = page.locator(".el-date-range-picker:visible").first
    try:
        picker.wait_for(state="visible", timeout=5_000)
    except Error:
        picker = page.locator(".el-picker-panel:visible").first
        picker.wait_for(state="visible", timeout=5_000)

    _navigate_picker_month(page, picker, start_date, panel="left")
    _navigate_picker_month(page, picker, end_date, panel="right")
    _click_date_cell(page, picker, start_date, panel="left")
    page.wait_for_timeout(250)
    _click_date_cell(page, picker, end_date, panel="right")
    page.wait_for_timeout(400)

    try:
        picker.wait_for(state="hidden", timeout=3_000)
    except Error:
        pass
    print(f"  Date range set: {date_str(start_date)} ~ {date_str(end_date)}")


def expand_filter_fields(page: Any) -> None:
    from playwright.sync_api import Error

    try:
        page.wait_for_selector("button.moreParam", timeout=5_000)
    except Error:
        return

    state = page.evaluate(
        """() => {
          const btn = document.querySelector('button.moreParam');
          if (!btn) return {exists: false};
          const text = (btn.innerText || '').trim().toLowerCase();
          const cls = btn.className || '';
          const collapsed = text.includes('open more') || text.includes('展开')
            || cls.includes('circle-arrow-down');
          const expanded = text.includes('put away') || text.includes('收起')
            || cls.includes('circle-arrow-up');
          return {exists: true, collapsed, expanded, text};
        }"""
    )
    if not state.get("exists") or state.get("expanded") or not state.get("collapsed"):
        return

    page.locator("button.moreParam").click()
    page.wait_for_timeout(500)


def select_accident_business_type(page: Any) -> None:
    from playwright.sync_api import Error

    opened = page.evaluate(
        """() => {
          const cols = document.querySelectorAll('div.el-col');
          for (const col of cols) {
            const label = (col.innerText || '').slice(0, 40);
            if (!label.includes('业务类型') || label.includes('维修状态')) continue;
            const input = col.querySelector('.el-select input.el-input__inner, .el-select .el-input');
            const root = col.querySelector('.el-select');
            const clickable = input || root;
            if (!clickable) continue;
            clickable.click();
            return true;
          }
          const fallback = document.querySelector(
            'div.el-col.el-col-6:nth-of-type(8) .el-select input.el-input__inner'
          );
          if (fallback) { fallback.click(); return true; }
          return false;
        }"""
    )
    if not opened:
        raise RuntimeError("业务类型下拉未找到")
    page.wait_for_timeout(350)

    item = page.locator(".el-select-dropdown:visible .el-select-dropdown__item", has_text="事故维修").first
    try:
        item.wait_for(state="visible", timeout=5_000)
    except Error:
        item = page.locator("li.el-select-dropdown__item", has_text="事故维修").first
        item.wait_for(state="visible", timeout=5_000)
    item.click()
    page.wait_for_timeout(300)

    ok = page.evaluate(
        """() => {
          const tags = Array.from(document.querySelectorAll('.el-select .el-tag, .el-select .el-select__tags-text'));
          return tags.some(t => (t.innerText || '').includes('事故维修'));
        }"""
    )
    if not ok:
        raise RuntimeError("业务类型未成功选中「事故维修」")


def click_query(page: Any) -> None:
    from playwright.sync_api import Error

    clicked = page.evaluate(
        """() => {
          const btns = document.querySelectorAll('section.mixButton button');
          for (const btn of btns) {
            const text = (btn.innerText || '').replace(/\\s+/g, '');
            if (text.includes('查询') || text.toLowerCase() === 'query' || text.includes('Query')) {
              if (text.toLowerCase().includes('reset') || text.includes('重置')) continue;
              btn.click();
              return text;
            }
          }
          const primary = document.querySelector(
            'section.mixButton .right-btn button.el-button--primary'
          );
          if (primary) { primary.click(); return primary.innerText || 'primary'; }
          return '';
        }"""
    )
    if not clicked:
        raise RuntimeError("查询按钮未找到")
    try:
        page.wait_for_selector(".el-table__body-wrapper tbody tr", timeout=15_000)
    except Error:
        print("  [WARN] table rows not visible within 15s")
    page.wait_for_timeout(800)


def click_export_and_capture(page: Any, cdp_session: Any, output_dir: Path, today: date) -> Optional[Path]:
    stamp = beijing_strftime("%Y%m%d_%H%M%S")
    save_path = output_dir / f"maintenance_orders_{date_str(today)}_{stamp}.xlsx"
    before_files = {f.name: f.stat().st_mtime for f in output_dir.iterdir() if f.is_file()}

    try:
        cdp_session.send(
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": str(output_dir), "eventsEnabled": True},
        )
    except Exception as exc:
        print(f"  [WARN] setDownloadBehavior failed: {exc}")

    clicked = page.evaluate(
        """() => {
          const btns = document.querySelectorAll('section.mixButton button, .u-btn-left button');
          for (const btn of btns) {
            const text = (btn.innerText || '').trim();
            if (text.includes('导出') || text.toLowerCase().includes('export')) {
              btn.click();
              return text;
            }
          }
          return '';
        }"""
    )
    if not clicked:
        raise RuntimeError("导出按钮未找到")
    print(f"  Clicked export ({clicked!r}), waiting for download...")

    deadline = time.monotonic() + 180
    new_file: Optional[Path] = None
    stable_size: Optional[int] = None
    stable_since = 0.0

    while time.monotonic() < deadline:
        time.sleep(0.5)
        for f in output_dir.iterdir():
            if not f.is_file() or f.name.startswith("crawl_manifest") or f.name.startswith("."):
                continue
            if f.suffix.lower() not in {".xlsx", ".xls", ".csv", ".crdownload"}:
                continue
            if f.name in before_files:
                try:
                    if f.stat().st_mtime <= before_files[f.name]:
                        continue
                except OSError:
                    continue
            if f.suffix.lower() == ".crdownload":
                continue
            try:
                size = f.stat().st_size
            except OSError:
                continue
            if size == 0:
                continue
            if new_file is None or f != new_file:
                new_file = f
                stable_size = size
                stable_since = time.monotonic()
                continue
            if size == stable_size and time.monotonic() - stable_since >= 2.0:
                break
        else:
            continue
        break

    if new_file is None:
        print("  No new file detected within 180s")
        return None

    try:
        if new_file != save_path:
            new_file.rename(save_path)
        print(f"  Saved: {save_path}")
        return save_path
    except OSError as exc:
        print(f"  Rename failed ({exc}), using: {new_file}")
        return new_file


def _run_export_flow(
    page: Any,
    cdp_session: Any,
    output_dir: Path,
    start_date: date,
    end_date: date,
    today: date,
    dry_run: bool,
) -> tuple[Optional[Path], str]:
    reset_filters(page)
    set_arrival_date_range(page, start_date, end_date)
    expand_filter_fields(page)
    select_accident_business_type(page)

    if dry_run:
        return None, "dry_run"

    click_query(page)
    filepath = click_export_and_capture(page, cdp_session, output_dir, today)
    if filepath:
        return filepath, "ok"

    print("  Retrying once...")
    page.wait_for_timeout(2_000)
    reset_filters(page)
    set_arrival_date_range(page, start_date, end_date)
    expand_filter_fields(page)
    select_accident_business_type(page)
    click_query(page)
    filepath = click_export_and_capture(page, cdp_session, output_dir, today)
    return filepath, ("retried_ok" if filepath else "retry_failed")


def crawl(
    *,
    days: int = 30,
    output_dir: Path | None = None,
    dry_run: bool = False,
    schedule_id: str | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
    state_file = get_default_state_file(root)
    out_dir = output_dir or (root / "download" / "accident_orders")
    out_dir.mkdir(parents=True, exist_ok=True)

    today = beijing_today()
    start_date = today - timedelta(days=int(days))
    end_date = today
    print(f"Date range: {date_str(start_date)} to {date_str(end_date)} ({days} days)")
    print(f"Session home: {get_session_home(root)}")
    cdp_port = ensure_cdp_browser_running(state_file, plugin_root=root)
    print(f"Browser CDP port: {cdp_port}")

    filepath: Optional[Path] = None
    status = "unknown"
    error_text = ""

    lock_file = None
    try:
        with sync_playwright() as pw:
            browser = connect_browser_over_cdp(pw, cdp_port)
            context = browser.contexts[0]
            context.set_default_timeout(15_000)
            lock_file = acquire_export_lock(root, CRAWLER_OWNER, schedule_id=schedule_id)
            try:
                page = find_dms_page(context)
                if page is None:
                    page = context.new_page()
                    page.goto(DEFAULT_TARGET_URL, wait_until="domcontentloaded", timeout=15_000)
                    page.wait_for_timeout(2_000)

                validate_logged_in(page)
                goto_dms_route(page, MAINTENANCE_ORDER_ROUTE)

                cdp_session = context.new_cdp_session(page)
                filepath, status = _run_export_flow(
                    page, cdp_session, out_dir, start_date, end_date, today, dry_run
                )
            finally:
                release_export_lock(lock_file, owner=CRAWLER_OWNER, plugin_root=root)
    except Exception as exc:
        error_text = format_crawl_error(exc)
        print(f"Fatal error: {error_text}")
        status = "fatal_error"
        try:
            release_export_lock(get_export_lock_path(root), owner=CRAWLER_OWNER, plugin_root=root)
        except Exception:
            pass
    finally:
        try:
            hard_refresh_dms(root, label="post-accident-sync")
        except Exception as exc:
            print(f"  [WARN] post-sync hard refresh failed: {exc}")

    return {
        "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "dateRange": f"{date_str(start_date)} ~ {date_str(end_date)}",
        "days": int(days),
        "status": status,
        "file": str(filepath) if filepath else "",
        "route": MAINTENANCE_ORDER_ROUTE,
        "error": error_text,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync maintenance order data from DFMC DMS.")
    parser.add_argument("--days", type=int, default=30, help="Number of days to look back (default: 30)")
    parser.add_argument("--output-dir", default="", help="Directory to save Excel file")
    parser.add_argument("--schedule-id", default="", help="Optional schedule id for registry")
    parser.add_argument("--dry-run", action="store_true", help="Set filters without exporting")
    args = parser.parse_args()

    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else None
    result = crawl(
        days=args.days,
        output_dir=output_dir,
        dry_run=args.dry_run,
        schedule_id=args.schedule_id or None,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") in {"ok", "retried_ok", "dry_run"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
