#!/usr/bin/env python3
"""DMS 车主与车辆档案三表周度同步脚本（由 DMS 数据同步控制台统一托管）。

支持三张权威业务表（均严格执行「展开隐藏筛选项 → 点击重置/Reset → 清空残留筛选 → 点击查询/Query → 等待数据加载完成 → 点击导出 → 捕获 .xlsx」）：
1. 车辆档案（owner_vehicle_files）：/aftermarketMange/customerManagement/vehicleFileQuery
2. 客户信息（owner_customer_info）：/aftermarketMange/customerManagement/customerInformation
3. 客户车辆关系（owner_customer_vehicles）：/aftermarketMange/customerManagement/Customervehicles

共用生产 DMS 浏览器会话与导出锁，不中断后台会话保活进程。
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

DMS_HOST = "m-dms.dfmc.com.cn"
CRAWLER_OWNER = "dms_owner_archives"

OWNER_DATASET_ORDER: tuple[str, ...] = (
    "owner_vehicle_files",
    "owner_customer_info",
    "owner_customer_vehicles",
)

OWNER_DATASET_SPECS: dict[str, dict[str, Any]] = {
    "owner_vehicle_files": {
        "id": "owner_vehicle_files",
        "label": "车辆档案",
        "route": "/aftermarketMange/customerManagement/vehicleFileQuery",
        "file_prefix": "车辆档案",
        "output_subdir": "owner_vehicle_files",
        "required_columns": ("VIN", "车系", "售后车系", "车型", "基础车型名称", "交付门店"),
        "key_column": "VIN",
        "export_row_cap": 0,
    },
    "owner_customer_info": {
        "id": "owner_customer_info",
        "label": "客户信息",
        "route": "/aftermarketMange/customerManagement/customerInformation",
        "file_prefix": "客户信息",
        "output_subdir": "owner_customer_info",
        "required_columns": ("客户编号", "客户姓名", "联系电话", "客户类型"),
        "key_column": "客户编号",
        # 实测 DMS 客户信息服务端单次导出上限为 10,000 行（列表总数可能高于 10,000）
        "export_row_cap": 10000,
    },
    "owner_customer_vehicles": {
        "id": "owner_customer_vehicles",
        "label": "客户车辆关系",
        "route": "/aftermarketMange/customerManagement/Customervehicles",
        "file_prefix": "客户车辆关系",
        "output_subdir": "owner_customer_vehicles",
        "required_columns": ("VIN", "所属门店编码", "交付门店编码", "车主电话", "数据类型"),
        "key_column": "VIN",
        "export_row_cap": 0,
    },
}

_EXPAND_MORE_JS = r"""() => {
  const btn = document.querySelector('button.moreParam');
  if (!btn || !btn.offsetParent) return '';
  const text = (btn.innerText || '').trim().toLowerCase();
  const cls = btn.className || '';
  const collapsed = text.includes('open more') || text.includes('展开') || cls.includes('circle-arrow-down');
  if (collapsed) {
    btn.click();
    return (btn.innerText || '').trim() || 'moreParam';
  }
  return '';
}"""

_CLICK_RESET_JS = r"""() => {
  const btns = document.querySelectorAll(
    'section.mixButton button, .u-btn-right button, .right-btn button, .el-button, button'
  );
  for (const btn of btns) {
    if (!btn.offsetParent) continue;
    const text = (btn.innerText || '').replace(/\s+/g, '');
    if (!text) continue;
    if (text.includes('重置') || text.toLowerCase() === 'reset' || text.toLowerCase().includes('reset')) {
      btn.click();
      return text;
    }
  }
  return '';
}"""

_CLEAR_RESIDUAL_FILTERS_JS = r"""() => {
  const SKIP_SEL = '.el-pagination, .el-table, .el-popover, .el-dialog, .el-drawer';
  let cleared = 0;

  // 1) 点击筛选区中的清除图标（日期范围清除、下拉单选清除、多选标签删除）
  const clearIcons = document.querySelectorAll(
    '.el-input__clear, .el-range__close-icon, .el-select .el-tag__close'
  );
  for (const icon of clearIcons) {
    if (icon.closest(SKIP_SEL)) continue;
    if (!icon.offsetParent) continue;
    try {
      icon.click();
      cleared += 1;
    } catch (e) {}
  }

  // 2) 兜底清空筛选区内残留的文本/日期输入值（严禁触碰分页器与弹窗）
  const inputs = document.querySelectorAll(
    'section.app-main input, .filter-container input, .app-container input'
  );
  for (const inp of inputs) {
    if (inp.closest(SKIP_SEL)) continue;
    if (!inp.offsetParent) continue;
    if (inp.disabled || inp.type === 'checkbox' || inp.type === 'radio' || inp.type === 'hidden') continue;
    if (!inp.value) continue;
    if (inp.closest('.el-select') && inp.readOnly) continue;
    try {
      inp.value = '';
      inp.dispatchEvent(new Event('input', { bubbles: true }));
      inp.dispatchEvent(new Event('change', { bubbles: true }));
      cleared += 1;
    } catch (e) {}
  }

  // 3) 盘点清理后的残留筛选值
  const residual = [];
  for (const inp of inputs) {
    if (inp.closest(SKIP_SEL)) continue;
    if (!inp.offsetParent) continue;
    if (inp.type === 'checkbox' || inp.type === 'radio' || inp.type === 'hidden') continue;
    if ((inp.value || '').trim()) {
      residual.push(inp.placeholder || inp.name || 'input');
    }
  }
  const tags = document.querySelectorAll('section.app-main .el-select .el-tag');
  for (const tag of tags) {
    if (tag.closest(SKIP_SEL)) continue;
    if (tag.offsetParent && (tag.innerText || '').trim()) {
      residual.push((tag.innerText || '').trim().slice(0, 20));
    }
  }
  return { cleared, residual };
}"""

_CLICK_QUERY_JS = r"""() => {
  const btns = document.querySelectorAll(
    'section.mixButton button, .u-btn-right button, .right-btn button, .el-button, button'
  );
  for (const btn of btns) {
    if (!btn.offsetParent) continue;
    const text = (btn.innerText || '').replace(/\s+/g, '');
    if (!text) continue;
    if (text.includes('重置') || text.toLowerCase().includes('reset')) continue;
    if (text.includes('导出') || text.toLowerCase().includes('export')) continue;
    if (text === '查询' || text.toLowerCase() === 'query' || text.includes('查询')) {
      btn.click();
      return text;
    }
  }
  const primary = document.querySelector(
    'section.mixButton .right-btn button.el-button--primary, section.mixButton button.el-button--primary'
  );
  if (primary && primary.offsetParent) {
    const t = (primary.innerText || '').replace(/\s+/g, '');
    if (!t.includes('导出') && !t.toLowerCase().includes('export')) {
      primary.click();
      return t || 'primary';
    }
  }
  return '';
}"""

_CLICK_EXPORT_JS = r"""() => {
  const btns = document.querySelectorAll(
    'section.mixButton button, .u-btn-left button, .el-button, button'
  );
  for (const btn of btns) {
    if (!btn.offsetParent) continue;
    const text = (btn.innerText || '').replace(/\s+/g, '');
    if (!text) continue;
    if (text === '导出' || text.toLowerCase() === 'export' || text.includes('导出')) {
      btn.click();
      return text;
    }
  }
  return '';
}"""

_READ_PAGE_STATE_JS = r"""() => {
  const totalEl = document.querySelector('.el-pagination__total');
  const totalText = totalEl ? (totalEl.innerText || '').trim() : '';
  const rows = document.querySelectorAll('.el-table__body-wrapper tbody tr').length;
  const masks = Array.from(document.querySelectorAll('.el-loading-mask'));
  const loading = masks.some((m) => m.offsetParent !== null && getComputedStyle(m).display !== 'none');
  return { totalText, rows, loading };
}"""


def validate_logged_in(page: Any) -> None:
    url = str(getattr(page, "url", "") or "")
    if DMS_HOST not in url:
        raise RuntimeError(f"Browser not on DMS site. Current URL: {url}")
    if "/login" in url.lower():
        raise RuntimeError("Browser is on the login page. Log in first.")
    if page.locator("input[type='password']").count() > 0:
        raise RuntimeError("Login page detected. Log in first.")


def _parse_total_digits(total_text: str) -> int:
    digits = "".join(ch for ch in str(total_text or "") if ch.isdigit())
    return int(digits) if digits else -1


def reset_and_clear_filters(page: Any) -> dict[str, Any]:
    """展开隐藏筛选 → 点击 Reset/重置 → 清空残留筛选值（不动分页器），确保全量查询。"""
    expanded = ""
    try:
        expanded = str(page.evaluate(_EXPAND_MORE_JS) or "")
        if expanded:
            page.wait_for_timeout(400)
    except Exception:
        expanded = ""

    reset_clicked = str(page.evaluate(_CLICK_RESET_JS) or "")
    if reset_clicked:
        page.wait_for_timeout(600)

    clear_info = page.evaluate(_CLEAR_RESIDUAL_FILTERS_JS)
    if not isinstance(clear_info, dict):
        clear_info = {"cleared": 0, "residual": []}
    if int(clear_info.get("cleared") or 0) > 0:
        page.wait_for_timeout(400)
        # 二次确认是否彻底清空
        clear_info = page.evaluate(_CLEAR_RESIDUAL_FILTERS_JS)
        if not isinstance(clear_info, dict):
            clear_info = {"cleared": 0, "residual": []}

    return {
        "expanded": expanded,
        "reset_clicked": reset_clicked,
        "cleared": int(clear_info.get("cleared") or 0),
        "residual": list(clear_info.get("residual") or []),
    }


def click_query_and_wait(page: Any, *, timeout_seconds: float = 45.0) -> int:
    """点击查询/Query 按钮并等待表格加载与总条数稳定。"""
    clicked = str(page.evaluate(_CLICK_QUERY_JS) or "")
    if not clicked:
        raise RuntimeError("查询按钮未找到")
    print(f"  Clicked query ({clicked!r})")
    page.wait_for_timeout(800)

    deadline = time.monotonic() + max(float(timeout_seconds), 5.0)
    last_total = -1
    stable_ticks = 0

    while time.monotonic() < deadline:
        state = page.evaluate(_READ_PAGE_STATE_JS)
        if not isinstance(state, dict):
            state = {}
        loading = bool(state.get("loading"))
        rows = int(state.get("rows") or 0)
        total = _parse_total_digits(str(state.get("totalText") or ""))

        if not loading and rows > 0 and total > 0:
            if total == last_total:
                stable_ticks += 1
                if stable_ticks >= 2:
                    return total
            else:
                last_total = total
                stable_ticks = 1
        elif not loading and total > 0:
            last_total = total
        page.wait_for_timeout(500)

    return last_total


def click_export_and_capture(
    page: Any,
    cdp_session: Any,
    output_dir: Path,
    *,
    file_prefix: str,
    timeout_seconds: int = 600,
) -> Optional[Path]:
    """点击导出按钮，通过 CDP 下载目录捕获稳定落盘的 .xlsx 文件并设为 0600 权限。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = beijing_strftime("%Y%m%d_%H%M%S")
    save_path = output_dir / f"{file_prefix}_{stamp}.xlsx"
    before_files = {f.name: f.stat().st_mtime for f in output_dir.iterdir() if f.is_file()}

    try:
        cdp_session.send(
            "Browser.setDownloadBehavior",
            {"behavior": "allow", "downloadPath": str(output_dir), "eventsEnabled": True},
        )
    except Exception as exc:
        print(f"  [WARN] setDownloadBehavior failed: {exc}")

    clicked = str(page.evaluate(_CLICK_EXPORT_JS) or "")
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
        try:
            os.chmod(new_file, 0o600)
        except OSError:
            pass
        print(f"  Rename failed ({exc}), using: {new_file}")
        return new_file


def verify_owner_dataset_xlsx(
    dataset_id: str,
    xlsx_path: str | Path,
    expect_rows: int = -1,
) -> dict[str, Any]:
    """校验导出的车主/车辆档案工作簿表头完整性与记录行数（兼容 DMS 单次导出上限）。"""
    import openpyxl

    if dataset_id not in OWNER_DATASET_SPECS:
        raise ValueError(f"不支持的车主档案数据集: {dataset_id}")
    spec = OWNER_DATASET_SPECS[dataset_id]
    required = tuple(spec["required_columns"])
    key_col = str(spec["key_column"])
    export_cap = int(spec.get("export_row_cap") or 0)

    path = Path(xlsx_path).expanduser().resolve()
    wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        ws = wb[wb.sheetnames[0]]
        if hasattr(ws, "reset_dimensions"):
            ws.reset_dimensions()
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header_raw = next(rows_iter)
        except StopIteration:
            return {
                "columns": 0,
                "missing": list(required),
                "rows": 0,
                "expect": expect_rows,
                "effective_expect": 0,
                "ok": False,
                "error": f"{spec['label']}工作簿为空",
            }
        headers = [str(c or "").strip() for c in header_raw]
        missing = [col for col in required if col not in headers]
        key_idx = headers.index(key_col) if key_col in headers else 0
        row_count = 0
        for row in rows_iter:
            if not row:
                continue
            val = row[key_idx] if key_idx < len(row) else None
            if val is not None and str(val).strip():
                row_count += 1

        effective_expect = expect_rows
        if expect_rows > 0 and export_cap > 0:
            effective_expect = min(expect_rows, export_cap)

        ok = True
        err = ""
        if missing:
            ok = False
            err = f"{spec['label']}工作簿缺少必要列: {missing}"
        elif row_count <= 0:
            ok = False
            err = f"{spec['label']}工作簿无有效记录"
        elif effective_expect > 0 and row_count < int(effective_expect * 0.95):
            ok = False
            err = f"{spec['label']}导出行数不足: 实际 {row_count} < 预期 {effective_expect}"

        return {
            "columns": len(headers),
            "missing": missing,
            "rows": row_count,
            "expect": expect_rows,
            "effective_expect": effective_expect,
            "export_row_cap": export_cap,
            "ok": ok,
            "error": err,
        }
    finally:
        wb.close()


def _export_one_on_page(
    page: Any,
    cdp_session: Any,
    dataset_id: str,
    out_dir: Path,
    *,
    dry_run: bool = False,
    timeout_seconds: int = 600,
) -> dict[str, Any]:
    """在已打开的 DMS 页面上对单个车主/车辆档案页面执行：导航 → 清空筛选 → 查询 → 导出 → 校验。"""
    spec = OWNER_DATASET_SPECS[dataset_id]
    route = str(spec["route"])
    label = str(spec["label"])

    goto_dms_route(page, route, timeout_ms=60_000)
    page.wait_for_timeout(1_500)
    reset_info = reset_and_clear_filters(page)
    total_rows = click_query_and_wait(page, timeout_seconds=45.0)
    print(f"  [{label}] totalRows={total_rows} reset={reset_info}")

    if dry_run:
        return {
            "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
            "dataset": dataset_id,
            "label": label,
            "status": "dry_run",
            "file": "",
            "route": route,
            "totalRows": total_rows,
            "resetInfo": reset_info,
            "verified": {},
            "error": "",
        }

    filepath = click_export_and_capture(
        page,
        cdp_session,
        out_dir,
        file_prefix=str(spec["file_prefix"]),
        timeout_seconds=timeout_seconds,
    )
    if not filepath:
        return {
            "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
            "dataset": dataset_id,
            "label": label,
            "status": "no_file",
            "file": "",
            "route": route,
            "totalRows": total_rows,
            "resetInfo": reset_info,
            "verified": {},
            "error": f"{label}导出超时（{timeout_seconds}s）",
        }

    verified = verify_owner_dataset_xlsx(dataset_id, filepath, expect_rows=total_rows)
    print(f"  [{label}] verified: {verified}")
    if not verified["ok"]:
        st = "invalid_file" if verified["missing"] else "incomplete_file"
        return {
            "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
            "dataset": dataset_id,
            "label": label,
            "status": st,
            "file": str(filepath),
            "route": route,
            "totalRows": total_rows,
            "resetInfo": reset_info,
            "verified": verified,
            "error": str(verified["error"]),
        }

    return {
        "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "dataset": dataset_id,
        "label": label,
        "status": "ok",
        "file": str(filepath),
        "route": route,
        "totalRows": total_rows,
        "resetInfo": reset_info,
        "verified": verified,
        "error": "",
    }


def crawl_dataset(
    dataset_id: str,
    *,
    output_dir: Path | None = None,
    dry_run: bool = False,
    timeout_seconds: int = 600,
    schedule_id: str | None = None,
    plugin_root: Path | None = None,
    lock_wait: float = 900.0,
) -> dict[str, Any]:
    """抓取单张车主/车辆档案 DMS 表。"""
    if dataset_id not in OWNER_DATASET_SPECS:
        raise ValueError(f"不支持的数据集: {dataset_id}")
    res = crawl_bundle(
        datasets=(dataset_id,),
        output_dirs={dataset_id: output_dir} if output_dir is not None else None,
        dry_run=dry_run,
        timeout_seconds=timeout_seconds,
        schedule_id=schedule_id,
        plugin_root=plugin_root,
        lock_wait=lock_wait,
    )
    item = (res.get("datasets") or {}).get(dataset_id)
    if isinstance(item, dict):
        return item
    return {
        "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "dataset": dataset_id,
        "status": res.get("status") or "fatal_error",
        "file": "",
        "route": OWNER_DATASET_SPECS[dataset_id]["route"],
        "totalRows": -1,
        "verified": {},
        "error": str(res.get("error") or "同步失败"),
    }


def crawl_bundle(
    *,
    datasets: tuple[str, ...] = OWNER_DATASET_ORDER,
    output_dirs: dict[str, Path] | None = None,
    dry_run: bool = False,
    timeout_seconds: int = 600,
    schedule_id: str | None = None,
    plugin_root: Path | None = None,
    lock_wait: float = 900.0,
) -> dict[str, Any]:
    """在单次共享浏览器锁定周期内顺序抓取全部指定的车主/车辆档案表。"""
    from playwright.sync_api import sync_playwright

    for ds_id in datasets:
        if ds_id not in OWNER_DATASET_SPECS:
            raise ValueError(f"不支持的数据集: {ds_id}")

    root = Path(plugin_root) if plugin_root is not None else PLUGIN_ROOT
    state_file = get_default_state_file(root)
    print(f"Session home: {get_session_home(root)}")
    cdp_port = ensure_cdp_browser_running(state_file, plugin_root=root)
    print(f"Browser CDP port: {cdp_port}")

    per_ds: dict[str, dict[str, Any]] = {}
    status = "unknown"
    error_text = ""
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

            validate_logged_in(page)
            cdp_session = context.new_cdp_session(page)

            for ds_id in datasets:
                spec = OWNER_DATASET_SPECS[ds_id]
                out_dir = (
                    Path(output_dirs[ds_id])
                    if (output_dirs and ds_id in output_dirs and output_dirs[ds_id] is not None)
                    else (root / "download" / str(spec["output_subdir"]))
                )
                out_dir.mkdir(parents=True, exist_ok=True)
                try:
                    per_ds[ds_id] = _export_one_on_page(
                        page,
                        cdp_session,
                        ds_id,
                        out_dir,
                        dry_run=dry_run,
                        timeout_seconds=timeout_seconds,
                    )
                except Exception as exc:
                    per_ds[ds_id] = {
                        "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
                        "dataset": ds_id,
                        "label": spec["label"],
                        "status": "fatal_error",
                        "file": "",
                        "route": spec["route"],
                        "totalRows": -1,
                        "verified": {},
                        "error": format_crawl_error(exc),
                    }

        ok_set = {"ok", "retried_ok", "dry_run"}
        failed = [ds_id for ds_id in datasets if (per_ds.get(ds_id) or {}).get("status") not in ok_set]
        if not failed:
            status = "dry_run" if dry_run else "ok"
        elif len(failed) < len(datasets):
            status = "partial"
            error_text = "；".join(
                f"{OWNER_DATASET_SPECS[d]['label']}: {(per_ds.get(d) or {}).get('error') or '失败'}"
                for d in failed
            )
        else:
            status = "fatal_error"
            error_text = "；".join(
                f"{OWNER_DATASET_SPECS[d]['label']}: {(per_ds.get(d) or {}).get('error') or '失败'}"
                for d in failed
            )
    except Exception as exc:
        error_text = format_crawl_error(exc)
        print(f"Fatal error: {error_text}")
        status = "fatal_error"
    finally:
        close_owned_export_session(
            lock_file,
            owner=CRAWLER_OWNER,
            plugin_root=root,
            refresh_label="post-owner-archives-sync",
        )

    return {
        "crawledAt": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "status": status,
        "datasets": per_ds,
        "error": error_text,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sync DFMC DMS owner/vehicle archive workbooks.")
    parser.add_argument(
        "--dataset",
        choices=(*OWNER_DATASET_ORDER, "all"),
        default="all",
        help="要抓取的车主/车辆档案数据集（默认 all 抓取全部三表）",
    )
    parser.add_argument("--output-dir", default="", help="单表导出目录（仅单表模式生效）")
    parser.add_argument("--timeout", type=int, default=600, help="单表下载等待超时秒数（默认 600）")
    parser.add_argument("--schedule-id", default="", help="时刻表任务 ID")
    parser.add_argument("--dry-run", action="store_true", help="仅清空筛选并查询记录数，不导出")
    args = parser.parse_args(argv)

    if args.dataset == "all":
        res = crawl_bundle(
            dry_run=args.dry_run,
            timeout_seconds=args.timeout,
            schedule_id=args.schedule_id or None,
        )
    else:
        out = Path(args.output_dir).expanduser().resolve() if args.output_dir else None
        res = crawl_dataset(
            args.dataset,
            output_dir=out,
            dry_run=args.dry_run,
            timeout_seconds=args.timeout,
            schedule_id=args.schedule_id or None,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("status") in {"ok", "retried_ok", "dry_run"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
