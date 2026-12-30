#!/usr/bin/env python3
"""DMS「客户车辆关系查询」同步脚本（由 DMS 数据同步控制台统一托管）。

导出路径：/aftermarketMange/customerManagement/Customervehicles → 查询 → 导出。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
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
    close_owned_export_session,
    connect_browser_over_cdp,
    ensure_cdp_browser_running,
    find_dms_page,
    get_default_state_file,
    get_session_home,
    goto_dms_route,
)
from pipeline_fallback import format_crawl_error  # noqa: E402
from time_utils import beijing_strftime, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

CUSTOMER_VEHICLES_ROUTE = "/aftermarketMange/customerManagement/Customervehicles"
DMS_HOST = "m-dms.dfmc.com.cn"
CRAWLER_OWNER = "dms_data_hub"
REQUIRED_COLUMNS = ("VIN", "所属门店编码", "交付门店编码", "车主电话", "数据类型")


def _validate_logged_in(page: Any) -> None:
    url = page.url or ""
    if DMS_HOST not in url:
        raise RuntimeError(f"Browser not on DMS site. Current URL: {url}")
    if "/login" in url.lower():
        raise RuntimeError("Browser is on the login page. Log in first.")
    if page.locator("input[type='password']").count() > 0:
        raise RuntimeError("Login page detected. Log in first.")


def _click_query(page: Any) -> None:
    from playwright.sync_api import Error

    clicked = page.evaluate(
        """() => {
          const btns = document.querySelectorAll(
            'section.mixButton button, .u-btn-right button, .right-btn button, .el-button, button'
          );
          for (const btn of btns) {
            if (!btn.offsetParent) continue;
            const text = (btn.innerText || '').replace(/\\s+/g, '');
            if (!text) continue;
            if (text.includes('重置') || text.toLowerCase().includes('reset')) continue;
            if (text === '查询' || text.toLowerCase() === 'query' || text.includes('查询')) {
              btn.click();
              return text;
            }
          }
          return '';
        }"""
    )
    if not clicked:
        raise RuntimeError("查询按钮未找到")
    print(f"  Clicked query ({clicked!r})")
    try:
        page.wait_for_selector(".el-table__body-wrapper tbody tr", timeout=30_000)
    except Error:
        print("  [WARN] table rows not visible within 30s")
    page.wait_for_timeout(4_000)


def _read_total_rows(page: Any) -> int:
    try:
        text = page.evaluate(
            "() => { const e = document.querySelector('.el-pagination__total'); return e ? e.innerText : ''; }"
        ) or ""
    except Exception:
        text = ""
    digits = "".join(ch for ch in str(text) if ch.isdigit())
    return int(digits) if digits else -1


def verify_customer_vehicles_xlsx(xlsx_path: Path, expect_rows: int = -1) -> dict[str, Any]:
    import openpyxl

    wb = openpyxl.load_workbook(str(xlsx_path), read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        if hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows_iter)
        except StopIteration:
            return {"columns": 0, "missing": list(REQUIRED_COLUMNS), "rows": 0, "expect": expect_rows}
        headers = [str(c or "").strip() for c in header_raw]
        missing = [col for col in REQUIRED_COLUMNS if col not in headers]
        vin_idx = headers.index("VIN") if "VIN" in headers else 0
        row_count = 0
        for row in rows_iter:
            if not row:
                continue
            val = row[vin_idx] if vin_idx < len(row) else None
            if val is not None and str(val).strip():
                row_count += 1
        return {
            "columns": len(headers),
            "missing": missing,
            "rows": row_count,
            "expect": expect_rows,
        }
    finally:
        wb.close()


def _click_export_and_capture(
    page: Any,
    cdp_session: Any,
    output_dir: Path,
    *,
    timeout_seconds: int = 600,
) -> Optional[Path]:
    stamp = beijing_strftime("%Y%m%d_%H%M%S")
    save_path = output_dir / f"客户车辆关系_{stamp}.xlsx"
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
          const btns = document.querySelectorAll(
            'section.mixButton button, .u-btn-left button, .el-button, button'
          );
          for (const btn of btns) {
            if (!btn.offsetParent) continue;
            const text = (btn.innerText || '').trim();
            if (text === '导出' || text.toLowerCase() === 'export' || text.includes('导出')) {
              btn.click();
              return text;
            }
          }
          return '';
        }"""
    )
    if not clicked:
        raise RuntimeError("导出按钮未找到")
    print(f"  Clicked export ({clicked!r}), waiting up to {timeout_seconds}s for download...")

    deadline = time.monotonic() + max(int(timeout_seconds), 30)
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
            if size <= 0:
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
        print(f"  No new file detected within {timeout_seconds}s")
        return None

    try:
        if new_file != save_path:
            new_file.rename(save_path)
        os.chmod(save_path, 0o600)
        print(f"  Saved: {save_path}")
        return save_path
    except OSError as exc:
        print(f"  Rename failed ({exc}), using: {new_file}")
        return new_file


def crawl(
    *,
    output_dir: Path | None = None,
    dry_run: bool = False,
    timeout_seconds: int = 600,
    schedule_id: str | None = None,
    plugin_root: Path | None = None,
    lock_wait: float = 900.0,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
    state_file = get_default_state_file(root)
    out_dir = output_dir or (root / "download" / "customer_vehicles")
    out_dir.mkdir(parents=True, exist_ok=True)

    print(f"Session home: {get_session_home(root)}")
    cdp_port = ensure_cdp_browser_running(state_file, plugin_root=root)
    print(f"Browser CDP port: {cdp_port}")

    filepath: Optional[Path] = None
    status = "unknown"
    error_text = ""
    total_rows = -1
    verified: dict[str, Any] = {}

    lock_file = None
    try:
        lock_file = acquire_export_lock(
            root,
            CRAWLER_OWNER,
            timeout_seconds=lock_wait,
            schedule_id=schedule_id or "",
        )
        with sync_playwright() as pw:
            browser = connect_browser_over_cdp(pw, cdp_port)
            context = browser.contexts[0]
            context.set_default_timeout(20_000)
            page = find_dms_page(context)
            if page is None:
                page = context.new_page()
                page.goto(DEFAULT_TARGET_URL, wait_until="domcontentloaded", timeout=20_000)
                page.wait_for_timeout(2_000)

            _validate_logged_in(page)
            goto_dms_route(page, CUSTOMER_VEHICLES_ROUTE, timeout_ms=60_000)
            page.wait_for_timeout(1_500)
            from crawl_owner_archives import reset_and_clear_filters

            reset_and_clear_filters(page)
            _click_query(page)
            total_rows = _read_total_rows(page)
            print(f"  Query total rows: {total_rows}")

            if dry_run:
                status = "dry_run"
            else:
                cdp_session = context.new_cdp_session(page)
                filepath = _click_export_and_capture(
                    page, cdp_session, out_dir, timeout_seconds=timeout_seconds
                )
                if not filepath:
                    status = "no_file"
                    error_text = f"客户车辆关系导出超时（{timeout_seconds}s）"
                else:
                    verified = verify_customer_vehicles_xlsx(filepath, total_rows)
                    print(f"  Verified: {verified}")
                    if verified["missing"]:
                        status = "invalid_file"
                        error_text = f"客户车辆关系工作簿缺少必要列: {verified['missing']}"
                    elif total_rows > 0 and verified["rows"] < int(total_rows * 0.98):
                        status = "incomplete_file"
                        error_text = f"导出行数不足: 实际 {verified['rows']} < 预期 {total_rows}"
                    else:
                        status = "ok"
    except Exception as exc:
        error_text = format_crawl_error(exc)
        print(f"Fatal error: {error_text}")
        status = "fatal_error"
    finally:
        close_owned_export_session(
            lock_file,
            owner=CRAWLER_OWNER,
            plugin_root=root,
            refresh_label="post-customer-vehicles-sync",
        )

    return {
        "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "status": status,
        "file": str(filepath) if filepath else "",
        "route": CUSTOMER_VEHICLES_ROUTE,
        "totalRows": total_rows,
        "verified": verified,
        "error": error_text,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync customer-vehicle relations from DFMC DMS.")
    parser.add_argument("--output-dir", default="", help="Directory to save Excel file")
    parser.add_argument("--timeout", type=int, default=600, help="Download wait timeout in seconds")
    parser.add_argument("--schedule-id", default="", help="Optional schedule id")
    parser.add_argument("--dry-run", action="store_true", help="Query total rows without exporting")
    args = parser.parse_args()

    out = Path(args.output_dir).expanduser().resolve() if args.output_dir else None
    result = crawl(
        output_dir=out,
        dry_run=args.dry_run,
        timeout_seconds=args.timeout,
        schedule_id=args.schedule_id or None,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") in {"ok", "retried_ok", "dry_run"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
