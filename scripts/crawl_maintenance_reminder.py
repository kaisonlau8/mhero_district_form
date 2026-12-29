#!/usr/bin/env python3
"""DMS 保养提醒任务单独同步脚本（由 DMS 数据同步控制台统一托管）。"""

from __future__ import annotations

import argparse
import json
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
from time_utils import beijing_strftime, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

REMINDER_ROUTE = "/aftermarketMange/customerManagement/maintenanceReminderTask"
DMS_HOST = "m-dms.dfmc.com.cn"
CRAWLER_OWNER = "dms_data_hub"


def _validate_logged_in(page: Any) -> None:
    url = page.url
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
            'section.mixButton button, .u-btn-left button, .el-button'
          );
          for (const btn of btns) {
            const text = (btn.innerText || '').replace(/\\s+/g, '');
            if (!text) continue;
            if (text.includes('重置') || text.toLowerCase().includes('reset')) continue;
            if (text.includes('查询') || text.toLowerCase().includes('query')) {
              btn.click();
              return text;
            }
          }
          const primary = document.querySelector(
            'section.mixButton .right-btn button.el-button--primary, button.el-button--primary'
          );
          if (primary) {
            const t = (primary.innerText || '').replace(/\\s+/g, '');
            if (t.includes('导出') || t.toLowerCase().includes('export')) return '';
            primary.click();
            return t || 'primary';
          }
          return '';
        }"""
    )
    if clicked:
        print(f"  Clicked query ({clicked!r})")
        try:
            page.wait_for_selector(".el-table__body-wrapper tbody tr", timeout=15_000)
        except Error:
            print("  [WARN] table rows not visible within 15s")
        page.wait_for_timeout(800)


def _click_export_and_capture(page: Any, cdp_session: Any, output_dir: Path) -> Optional[Path]:
    stamp = beijing_strftime("%Y%m%d_%H%M%S")
    save_path = output_dir / f"保养提醒任务列表_{stamp}.xlsx"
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


def crawl(
    *,
    output_dir: Path | None = None,
    dry_run: bool = False,
    schedule_id: str | None = None,
    plugin_root: Path | None = None,
) -> dict[str, Any]:
    from playwright.sync_api import sync_playwright

    root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
    state_file = get_default_state_file(root)
    out_dir = output_dir or (root / "download" / "reminders")
    out_dir.mkdir(parents=True, exist_ok=True)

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

                _validate_logged_in(page)
                goto_dms_route(page, REMINDER_ROUTE)

                if dry_run:
                    status = "dry_run"
                else:
                    cdp_session = context.new_cdp_session(page)
                    _click_query(page)
                    filepath = _click_export_and_capture(page, cdp_session, out_dir)
                    status = "ok" if filepath else "no_file"
                    if not filepath:
                        page.wait_for_timeout(2_000)
                        filepath = _click_export_and_capture(page, cdp_session, out_dir)
                        status = "retried_ok" if filepath else "retry_failed"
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
            hard_refresh_dms(root, label="post-reminder-sync")
        except Exception as exc:
            print(f"  [WARN] post-sync hard refresh failed: {exc}")

    return {
        "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "status": status,
        "file": str(filepath) if filepath else "",
        "route": REMINDER_ROUTE,
        "error": error_text,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync DMS maintenance reminder tasks")
    parser.add_argument("--output-dir", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    output_dir = Path(args.output_dir).expanduser().resolve() if args.output_dir else None
    result = crawl(output_dir=output_dir, dry_run=args.dry_run)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") in {"ok", "retried_ok", "dry_run"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
