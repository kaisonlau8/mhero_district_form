#!/usr/bin/env python3
"""DMS 数据同步控制台（端口 9003）—— 统一托管 DMS 登录会话、会话保活、数据同步与数据中台接口。"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, url_for
from werkzeug.utils import secure_filename

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))
load_dotenv(PLUGIN_ROOT / ".env")

from crawl_district_reports import load_settings, save_settings  # noqa: E402
from dfmc_browser_utils import (  # noqa: E402
    DEFAULT_BROWSER_CANDIDATES,
    DEFAULT_BROWSER_NAME,
    DEFAULT_TARGET_URL,
    browser_label,
    build_shared_chromium_command,
    cdp_is_ready,
    collect_page_hints,
    detect_browser,
    dms_page_alive,
    ensure_dms_tab,
    find_free_port,
    get_browser_profile_dir,
    get_default_state_file,
    get_keepalive_log_path,
    get_runtime_dir,
    get_session_home,
    is_cdp_browser_command,
    launch_shared_cdp_browser,
    load_session_monitor,
    observe_dms_session,
    process_is_running,
    read_browser_state,
    recover_browser_state,
    resolve_executable_from_command,
    rotate_keepalive_log,
    write_browser_state,
)
from dms_hub import (  # noqa: E402
    DATASET_SPECS,
    acquire_hub_sync_lock,
    get_dataset_xlsx_path,
    get_dms_data_dir,
    import_owner_archives_from_files,
    load_catalog,
    publish_from_district_download,
    read_dataset_json,
    sync_dataset,
)
from excel_download import send_xlsx_file  # noqa: E402
from feishu_webhook import (  # noqa: E402
    get_district_notify_summary,
    set_district_sync_completed_enabled,
)
from pipeline_fallback import redact_text  # noqa: E402
from time_utils import beijing_iso, beijing_strftime, ensure_beijing_tz  # noqa: E402

ensure_beijing_tz()

app = Flask(
    __name__,
    template_folder=str(PLUGIN_ROOT / "templates"),
    static_folder=str(PLUGIN_ROOT / "static"),
)

_DS_DIR = PLUGIN_ROOT / "reportdb" / "assets" / "ds"
_ds_cache: dict[str, str] = {}


def _ds_asset(name: str) -> str:
    if name not in _ds_cache:
        _ds_cache[name] = (_DS_DIR / name).read_text(encoding="utf-8")
    return _ds_cache[name]


app.jinja_env.globals["ds_cards"] = lambda: _ds_asset("cards.js")
app.jinja_env.globals["ds_css"] = lambda: _ds_asset("antd-lite.css")
app.jinja_env.globals["ds_sprite"] = lambda: _ds_asset("sprite.svg")
app.jinja_env.globals["ds_feedback"] = lambda: _ds_asset("feedback.js")

from mhero_auth.flask_adapter import init_app as _mhero_auth_init  # noqa: E402

_mhero_auth_init(
    app,
    "district",
    default_mode="off",
    public_get_paths=["/healthz", "/static/brand/*", "/favicon.ico"],
    admin_paths=[
        "/notifications",
        "/notifications/*",
        "/api/notifications",
        "/api/notifications/*",
        "/api/national-recipients",
        "/api/national-recipients/*",
        "/contacts/national/*",
    ],
    user_get_paths=[
        "/",
        "/contacts",
        "/api/status",
        "/api/v1/catalog",
        "/api/v1/datasets/*",
        "/api/report/latest",
        "/api/template",
        "/api/template/download",
    ],
    write_role="admin",
    userbar=True,
)


def _district_can_write() -> bool:
    from flask import g as _fg

    sess = getattr(_fg, "mhero_session", None)
    if sess is None or getattr(sess, "via", "") == "auth-off":
        return True
    return getattr(sess, "role", "") == "admin"


def _district_can_view_config() -> bool:
    from flask import g as _fg

    sess = getattr(_fg, "mhero_session", None)
    if sess is None or getattr(sess, "via", "") == "auth-off":
        return True
    return getattr(sess, "role", "") in ("admin", "readonly_admin")


@app.before_request
def _district_rbac_guard():
    p = request.path or ""
    is_config_path = (
        p == "/notifications"
        or p.startswith("/notifications/")
        or p == "/api/notifications"
        or p.startswith("/api/notifications/")
        or p == "/api/national-recipients"
        or p.startswith("/api/national-recipients/")
        or p.startswith("/contacts/national/")
    )
    if is_config_path:
        if not _district_can_view_config():
            if p.startswith("/api/"):
                return jsonify({"ok": False, "error": "forbidden", "message": "无权访问通知与系统配置"}), 403
            return ("无权访问通知管理", 403)
        if request.method not in ("GET", "HEAD", "OPTIONS") and not _district_can_write():
            if p.startswith("/api/"):
                return jsonify({"ok": False, "error": "forbidden", "message": "当前账号为只读权限，禁止修改配置"}), 403
            return ("当前账号为只读权限，禁止修改配置", 403)
    return None


@app.context_processor
def _district_rbac_ctx():
    return {
        "can_edit": _district_can_write(),
        "can_view_config": _district_can_view_config(),
    }

DEFAULT_TEMPLATE_PATH = PLUGIN_ROOT / "app" / "assets" / "report_template.xlsx"
TEMPLATE_BACKUP_DIR = PLUGIN_ROOT / "app" / "assets" / "template_backups"

_pipeline_lock = threading.Lock()
_pipeline_seq = 0
_pipeline_state: dict[str, Any] = {
    "_seq": 0,
    "running": False,
    "dataset": "",
    "label": "",
    "started_at": "",
    "finished_at": "",
    "status": "idle",
    "summary": "",
    "result": {},
}

_keepalive_watchdog_state: dict[str, Any] = {
    "thread": None,
    "stop": False,
}

_SYNC_LABELS = {
    "all": "全部业务数据",
    "district_reports": "区域日报与售后源表",
    "maintenance_reminders": "保养提醒任务",
    "accident_repair_orders": "事故维修工单",
    "customer_vehicle_relations": "客户车辆关系",
    "owner_vehicle_files": "车辆档案",
    "owner_customer_info": "客户信息",
    "owner_customer_vehicles": "客户车辆关系",
    "owner_archives": "车主与车辆档案（全套三表）",
}


def _python_bin() -> Path:
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        return Path(sys.executable)
    venv_py = PLUGIN_ROOT / ".venv" / "bin" / "python"
    return venv_py if venv_py.exists() else Path(sys.executable)


def _engine_reportdb() -> bool:
    return os.getenv("MHERO_REPORT_ENGINE", "excel").strip().lower() == "reportdb"


_TEMPLATE_RETIRED = ({"error": "Excel 模板管理已下线：报表由系统统一计算并导出，请前往「日报导出」页面查看"}, 410)


def _watchdog_disabled() -> bool:
    return bool(app.testing) or (os.getenv("DMS_DISABLE_KEEPALIVE_WATCHDOG") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


# ------------------------------------------------------------------ DMS 会话与保活管理
def _session_home(*, create: bool = False) -> Path:
    try:
        home = Path(get_session_home(PLUGIN_ROOT))
        if create:
            home.mkdir(parents=True, exist_ok=True)
        return home
    except OSError:
        fallback = PLUGIN_ROOT.resolve()
        if create:
            fallback.mkdir(parents=True, exist_ok=True)
        return fallback


def _runtime_dir(*, create: bool = False) -> Path:
    rdir = _session_home(create=create) / ".runtime"
    if create:
        rdir.mkdir(parents=True, exist_ok=True)
    return rdir


def _browser_profile_dir(*, create: bool = False) -> Path:
    pdir = _session_home(create=create) / ".browser-profile"
    if create:
        pdir.mkdir(parents=True, exist_ok=True)
    return pdir


def _state_file(*, create: bool = False) -> Path:
    return _runtime_dir(create=create) / "browser-state.json"


def _safe_load_session_monitor() -> dict[str, Any]:
    path = _runtime_dir(create=False) / "session_monitor.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    try:
        return load_session_monitor(PLUGIN_ROOT)
    except Exception:
        return {}


def _find_existing_browser() -> dict[str, Any] | None:
    profile_dir = str(_browser_profile_dir(create=False))
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid,args"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        for line in result.stdout.strip().split("\n"):
            line = line.strip()
            if profile_dir not in line or not is_cdp_browser_command(line):
                continue
            parts = line.split(None, 1)
            new_pid = int(parts[0])
            cmd = parts[1] if len(parts) > 1 else ""
            new_port = 0
            for arg in cmd.split():
                if arg.startswith("--remote-debugging-port="):
                    new_port = int(arg.split("=")[1])
                    break
            if new_port and cdp_is_ready(new_port):
                return {
                    "pid": new_pid,
                    "port": new_port,
                    "browserExecutable": resolve_executable_from_command(cmd),
                    "browserProfileDir": profile_dir,
                    "targetUrl": DEFAULT_TARGET_URL,
                    "startedAt": "",
                }
    except Exception:
        pass
    return None


def _load_browser_state() -> dict[str, Any] | None:
    state_file = _state_file(create=False)
    if not state_file.exists():
        return _find_existing_browser()
    try:
        state = read_browser_state(state_file)
    except Exception:
        return _find_existing_browser()

    pid = int(state.get("pid") or 0)
    port = int(state.get("port") or 0)
    if pid and process_is_running(pid) and port and cdp_is_ready(port):
        return state

    recovered = _find_existing_browser()
    if recovered:
        try:
            write_browser_state(_state_file(create=True), recovered)
        except OSError:
            pass
        return recovered

    try:
        rec_port = recover_browser_state(state_file, PLUGIN_ROOT)
    except OSError:
        rec_port = None
    if rec_port and state_file.exists():
        try:
            return read_browser_state(state_file)
        except Exception:
            pass
    return state


def _browser_ok() -> tuple[bool, dict[str, Any]]:
    state = _load_browser_state()
    if not state:
        return False, {}
    pid = int(state.get("pid") or 0)
    port = int(state.get("port") or 0)
    if not (pid and process_is_running(pid) and port and cdp_is_ready(port)):
        return False, state
    return bool(dms_page_alive(port)), state


def _detect_available_browsers() -> list[dict[str, Any]]:
    env_path = os.environ.get("DFMC_DMS_BROWSER_EXECUTABLE")
    env_default = bool(env_path and Path(env_path).exists())
    browsers: list[dict[str, Any]] = []
    if env_default:
        browsers.append(
            {
                "name": "custom",
                "available": True,
                "label": "内置浏览器",
                "default": True,
            }
        )
    for name, path in DEFAULT_BROWSER_CANDIDATES.items():
        browsers.append(
            {
                "name": name,
                "label": browser_label(name),
                "available": Path(path).exists(),
                "default": (not env_default) and name == DEFAULT_BROWSER_NAME,
            }
        )
    return browsers


def _load_keepalive_runtime() -> dict[str, Any]:
    path = _runtime_dir(create=False) / "keepalive-state.json"
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _save_keepalive_runtime(data: dict[str, Any]) -> None:
    path = _runtime_dir(create=True) / "keepalive-state.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _keepalive_process_running() -> bool:
    state = _load_keepalive_runtime()
    pid = int(state.get("pid") or 0)
    if pid <= 0 or not process_is_running(pid):
        return False
    try:
        result = subprocess.run(
            ["ps", "-p", str(pid), "-o", "stat=,command="],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except Exception:
        return False
    output = result.stdout.strip()
    if not output:
        return False
    stat = output.split(None, 1)[0]
    if "Z" in stat:
        return False
    return "keepalive_browser.py" in output


def _coerce_epoch(value: Any) -> int:
    if value in (None, "", 0):
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            try:
                return int(datetime.fromisoformat(value).timestamp())
            except ValueError:
                return 0
    return 0


def _get_keepalive_info(browser: dict[str, Any] | None = None) -> dict[str, Any]:
    state = _load_keepalive_runtime()
    running = _keepalive_process_running()
    now_ts = int(time.time())
    next_refresh_at = _coerce_epoch(state.get("nextRefreshAt"))
    interval = int(state.get("interval") or 300)
    started_at = _coerce_epoch(state.get("startedAt"))
    if running and not next_refresh_at and started_at:
        next_refresh_at = started_at + interval
    if browser is None:
        browser = _load_browser_state() or {}
    port = int(browser.get("port") or 0)
    last_result = str(state.get("lastResult") or "")
    session_hint = ""
    if port and cdp_is_ready(port):
        try:
            session_hint = str(collect_page_hints(port).get("hint") or "")
        except Exception:
            session_hint = ""
    monitor = _safe_load_session_monitor()
    monitor_status = str((monitor.get("current") or {}).get("status") or "")
    need_login = (
        last_result == "need_login"
        or session_hint in {"login", "sso"}
        or monitor_status == "logged_out"
    )
    return {
        "running": running,
        "interval": interval,
        "started_at_epoch": started_at,
        "last_action_at_epoch": _coerce_epoch(state.get("lastActionAt")),
        "next_refresh_at_epoch": next_refresh_at,
        "seconds_left": max(next_refresh_at - now_ts, 0) if running and next_refresh_at else 0,
        "last_result": last_result,
        "cycle": int(state.get("cycle") or 0),
        "session_hint": session_hint,
        "need_login": need_login,
        "session_monitor": monitor,
    }


def _prepare_shared_browser() -> dict[str, Any] | None:
    browser = _load_browser_state()
    port = int((browser or {}).get("port") or 0)
    if port and cdp_is_ready(port):
        ensure_dms_tab(port)
        return browser
    try:
        return launch_shared_cdp_browser(PLUGIN_ROOT)
    except Exception:
        return browser or None


def _stop_keepalive_process() -> None:
    state = _load_keepalive_runtime()
    pid = int(state.get("pid") or 0)
    if pid > 0 and _keepalive_process_running():
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    try:
        path = _runtime_dir(create=False) / "keepalive-state.json"
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _ensure_keepalive_process(*, allow_launch_browser: bool = False) -> bool:
    if _watchdog_disabled():
        return False
    browser = _prepare_shared_browser() if allow_launch_browser else _load_browser_state()
    if not browser:
        if allow_launch_browser:
            _stop_keepalive_process()
        return False

    port = int(browser.get("port") or 0)
    if not port or not cdp_is_ready(port):
        if allow_launch_browser:
            _stop_keepalive_process()
        return False

    if _keepalive_process_running():
        return True

    keepalive_script = SCRIPT_DIR / "keepalive_browser.py"
    if not keepalive_script.is_file():
        return False
    python_bin = _python_bin()

    try:
        rdir = _runtime_dir(create=True)
        log_path = rdir / "keepalive.log"
        now_ts = int(time.time())
        interval = 300
        rotate_keepalive_log(log_path)
        with open(log_path, "a", encoding="utf-8") as log_fp:
            proc = subprocess.Popen(
                [
                    str(python_bin),
                    "-u",
                    str(keepalive_script),
                    "--state-file",
                    str(_state_file(create=True)),
                    "--status-file",
                    str(rdir / "keepalive-state.json"),
                ],
                stdin=subprocess.DEVNULL,
                stdout=log_fp,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env={**os.environ, "TZ": "Asia/Shanghai"},
            )
    except Exception:
        return False

    _save_keepalive_runtime(
        {
            "pid": proc.pid,
            "interval": interval,
            "startedAt": now_ts,
            "lastResult": "starting",
            "lastActionAt": 0,
            "nextRefreshAt": now_ts + interval,
        }
    )
    return True


def _keepalive_watchdog_loop() -> None:
    while not _keepalive_watchdog_state["stop"]:
        try:
            _ensure_keepalive_process(allow_launch_browser=True)
        except Exception:
            pass
        try:
            observe_dms_session(PLUGIN_ROOT, source="district-console")
        except Exception:
            pass
        time.sleep(30)


def _start_keepalive_watchdog() -> None:
    if _watchdog_disabled():
        return
    thread = _keepalive_watchdog_state.get("thread")
    if thread and thread.is_alive():
        return
    _keepalive_watchdog_state["stop"] = False
    thread = threading.Thread(target=_keepalive_watchdog_loop, daemon=True)
    _keepalive_watchdog_state["thread"] = thread
    thread.start()


# ------------------------------------------------------------------ 报表与日志展示辅助
def _sanitize_ui_text(raw: str) -> str:
    """将底层运行日志清洗为安全的中文业务提示，不暴露内部工程技术词。"""
    if not raw:
        return ""
    text = str(raw)
    text = re.sub(r"^\$\s+.*$", "", text, flags=re.MULTILINE)
    for src, dst in (
        ("Playwright", "浏览器"),
        ("playwright", "浏览器"),
        ("Chromium", "内置浏览器"),
        ("chromium", "内置浏览器"),
        ("Google Chrome for Testing", "内置浏览器"),
        ("SQLite", "数据存储"),
        ("sqlite3", "数据存储"),
        ("sqlite", "数据存储"),
        ("JSON", "结构化数据"),
        (".json", ""),
        ("爬虫", "同步程序"),
        ("爬取", "同步"),
        ("CDP port", "会话通道"),
        ("CDP", "会话"),
    ):
        text = text.replace(src, dst)
    lines = [ln.strip() for ln in redact_text(text).splitlines() if ln.strip()]
    return "\n".join(lines[-80:])


def _latest_report() -> str:
    from report_select import latest_report

    return latest_report(PLUGIN_ROOT / "output", os.getenv("MHERO_REPORT_ENGINE", "excel"))


def _latest_manifest_summary() -> str:
    path = PLUGIN_ROOT / "output" / "pipeline_manifest.json"
    if not path.exists():
        return ""
    try:
        m = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(m, dict):
            return ""
        st = "已完成" if m.get("status") == "ok" else ("异常" if m.get("error") else str(m.get("status") or ""))
        parts = []
        if m.get("startedAt"):
            parts.append(f"开始时间：{m['startedAt']}")
        if m.get("finishedAt"):
            parts.append(f"完成时间：{m['finishedAt']}")
        if st:
            parts.append(f"执行结果：{st}")
        if m.get("year") and m.get("quarter"):
            parts.append(f"报表周期：{m['year']} Q{m['quarter']}")
        if m.get("report"):
            parts.append(f"生成报表：{Path(str(m['report'])).name}")
        if m.get("error"):
            parts.append(f"异常说明：{_sanitize_ui_text(str(m['error']))}")
        return "\n".join(parts)
    except Exception:
        return ""


def _template_meta_path() -> Path:
    return DEFAULT_TEMPLATE_PATH.with_suffix(".xlsx.meta.json")


def _template_info() -> dict[str, Any]:
    path = DEFAULT_TEMPLATE_PATH
    meta: dict[str, Any] = {}
    meta_path = _template_meta_path()
    if meta_path.exists():
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
    if not path.exists():
        return {
            "exists": False,
            "path": str(path),
            "size": 0,
            "mtime": "",
            "uploaded_as": meta.get("uploaded_as") or "",
        }
    st = path.stat()
    return {
        "exists": True,
        "path": str(path),
        "size": st.st_size,
        "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
        "uploaded_as": meta.get("uploaded_as") or "",
        "uploaded_at": meta.get("uploaded_at") or "",
    }


def _backup_current_template() -> str:
    if not DEFAULT_TEMPLATE_PATH.exists():
        return ""
    TEMPLATE_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = beijing_strftime("%Y%m%d_%H%M%S")
    backup = TEMPLATE_BACKUP_DIR / f"report_template_{stamp}.xlsx"
    backup.write_bytes(DEFAULT_TEMPLATE_PATH.read_bytes())
    return str(backup)


def _validate_xlsx(content: bytes) -> None:
    if len(content) < 4 or content[:2] != b"PK":
        raise ValueError("不是有效的 .xlsx 文件（需为 Excel 工作簿）")
    try:
        from openpyxl import load_workbook

        wb = load_workbook(BytesIO(content), read_only=True, data_only=False)
        try:
            if not wb.sheetnames:
                raise ValueError("模板没有工作表")
        finally:
            wb.close()
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"模板无法打开：{exc}") from exc


def _parse_notify_flag(data: dict[str, Any], *, default: bool | None = None) -> bool | None:
    if "notify_feishu" not in data and "skip_notify" not in data:
        return default
    if "notify_feishu" in data:
        return bool(data.get("notify_feishu"))
    return not bool(data.get("skip_notify"))


# ------------------------------------------------------------------ 任务执行编排
def _run_pipeline_job(
    year: int,
    quarter: int,
    skip_crawl: bool,
    *,
    notify_feishu: bool,
) -> None:
    log_path = PLUGIN_ROOT / "logs" / f"pipeline_{beijing_strftime('%Y%m%d_%H%M%S')}.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(_python_bin()),
        str(SCRIPT_DIR / "run_pipeline.py"),
        "--year",
        str(year),
        "--quarter",
        str(quarter),
        "--save-settings",
    ]
    if skip_crawl:
        cmd.append("--skip-crawl")
    if not notify_feishu:
        cmd.append("--skip-notify")

    global _pipeline_seq
    label = "使用现有数据生成区域日报" if skip_crawl else "同步数据并生成区域日报"
    with _pipeline_lock:
        _pipeline_seq += 1
        my_seq = _pipeline_seq
        _pipeline_state.update(
            {
                "_seq": my_seq,
                "running": True,
                "dataset": "district_reports",
                "label": label,
                "started_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
                "finished_at": "",
                "status": "running",
                "summary": f"正在执行：{label}",
                "result": {},
            }
        )

    try:
        # 子进程 run_pipeline.py 在需要采集时自行获取 .sync.lock，父进程不再重复持锁以免子进程 flock 阻塞
        with log_path.open("w", encoding="utf-8") as fh:
            proc = subprocess.run(
                cmd,
                cwd=str(PLUGIN_ROOT),
                stdout=fh,
                stderr=subprocess.STDOUT,
                text=True,
                env={**os.environ, "TZ": "Asia/Shanghai"},
            )
        raw_text = log_path.read_text(encoding="utf-8")
        status = "ok" if proc.returncode == 0 else f"exit_{proc.returncode}"
    except Exception as exc:
        raw_text = str(exc)
        status = "error"

    try:
        publish_from_district_download(PLUGIN_ROOT / "download", plugin_root=PLUGIN_ROOT)
    except Exception:
        pass

    with _pipeline_lock:
        if _pipeline_state.get("_seq") == my_seq:
            _pipeline_state.update(
                {
                    "running": False,
                    "finished_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
                    "status": status,
                    "summary": _sanitize_ui_text(raw_text[-6000:]),
                    "result": {"ok": status == "ok"},
                }
            )


def _execute_hub_sync(
    dataset: str,
    *,
    days: int = 30,
    year: int | None = None,
    quarter: int | None = None,
    notify_feishu: bool | None = None,
    if_stale_minutes: float = 0.0,
) -> dict[str, Any]:
    global _pipeline_seq
    label = _SYNC_LABELS.get(dataset, dataset)
    started_at = beijing_strftime("%Y-%m-%d %H:%M:%S")
    with _pipeline_lock:
        _pipeline_seq += 1
        my_seq = _pipeline_seq
        _pipeline_state.update(
            {
                "_seq": my_seq,
                "running": True,
                "dataset": dataset,
                "label": f"同步{label}",
                "started_at": started_at,
                "finished_at": "",
                "status": "running",
                "summary": f"[{started_at}] 正在同步：{label}",
                "result": {},
            }
        )
    try:
        res = sync_dataset(
            dataset,
            days=days,
            year=year,
            quarter=quarter,
            notify_feishu=notify_feishu,
            if_stale_minutes=if_stale_minutes,
            plugin_root=PLUGIN_ROOT,
        )
        ok = bool(res.get("ok"))
        finished = beijing_strftime("%Y-%m-%d %H:%M:%S")
        if res.get("reused_fresh"):
            summary = f"[{finished}] {label}已是最新数据，直接复用。"
        elif ok:
            meta = res.get("meta") or {}
            cnt = meta.get("record_count")
            cnt_text = f"（共 {cnt} 条记录）" if cnt is not None else ""
            summary = f"[{finished}] 已完成同步：{label}{cnt_text}"
        else:
            err = _sanitize_ui_text(str(res.get("error") or "同步未完成"))
            summary = f"[{finished}] {label}同步异常：{err}"
        with _pipeline_lock:
            if _pipeline_state.get("_seq") == my_seq:
                _pipeline_state.update(
                    {
                        "running": False,
                        "finished_at": finished,
                        "status": "ok" if ok else "error",
                        "summary": summary,
                        "result": {"ok": ok},
                    }
                )
        return res
    except Exception as exc:
        finished = beijing_strftime("%Y-%m-%d %H:%M:%S")
        err = _sanitize_ui_text(str(exc))
        with _pipeline_lock:
            if _pipeline_state.get("_seq") == my_seq:
                _pipeline_state.update(
                    {
                        "running": False,
                        "finished_at": finished,
                        "status": "error",
                        "summary": f"[{finished}] {label}执行异常：{err}",
                        "result": {"ok": False, "error": err},
                    }
                )
        return {"ok": False, "dataset": dataset, "error": err}


# ------------------------------------------------------------------ 页面与基础接口
@app.get("/favicon.ico")
def favicon_ico():
    return send_from_directory(str(PLUGIN_ROOT / "static" / "brand"), "favicon.ico")


@app.get("/healthz")
def healthz():
    ok, state = _browser_ok()
    ka = _get_keepalive_info(state)
    cat = load_catalog(plugin_root=PLUGIN_ROOT)
    datasets_brief = {
        k: {
            "ready": v["ready"],
            "status": v["status"],
            "synced_at": v["synced_at"],
            "snapshot_date": v["snapshot_date"],
            "record_count": v["record_count"],
        }
        for k, v in cat["datasets"].items()
    }
    return jsonify(
        {
            "ok": True,
            "service": "dms-data-hub",
            "browser_ok": ok,
            "keepalive_running": ka["running"],
            "need_login": ka["need_login"],
            "datasets": datasets_brief,
        }
    )


@app.get("/contacts")
def contacts_page():
    from directory_sync import NATIONAL_PATH, national_rows_for_page
    from reportdb.recipients import staff_options_for_ui, store_contacts_for_ui

    return render_template(
        "contacts.html",
        national_list=national_rows_for_page(),
        store_contacts=store_contacts_for_ui(),
        staff_options=staff_options_for_ui(national_path=NATIONAL_PATH),
        can_edit=_district_can_edit_notify(),
        notify_summary=_current_notify_summary(),
    )


@app.get("/api/national-recipients")
def api_national_recipients_list():
    from directory_sync import NATIONAL_PATH, national_rows_for_page
    from reportdb.recipients import staff_options_for_ui

    return jsonify(
        {
            "ok": True,
            "can_edit": _district_can_edit_notify(),
            "items": national_rows_for_page(),
            "staff_options": staff_options_for_ui(national_path=NATIONAL_PATH),
        }
    )


@app.post("/api/national-recipients")
def api_national_recipients_upsert():
    if not _district_can_edit_notify():
        return jsonify({"ok": False, "error": "当前账号无权修改全国收件人"}), 403
    from directory_sync import NATIONAL_PATH
    from reportdb.recipients import upsert_national_recipient

    payload = request.get_json(force=True, silent=True) or {}
    st, body = upsert_national_recipient(
        payload,
        actor=_district_notify_actor(),
        path=NATIONAL_PATH,
    )
    return jsonify(body), st


@app.post("/api/national-recipients/<rid>/toggle")
def api_national_recipients_toggle(rid: str):
    if not _district_can_edit_notify():
        return jsonify({"ok": False, "error": "当前账号无权修改全国收件人"}), 403
    from directory_sync import NATIONAL_PATH
    from reportdb.recipients import toggle_national_recipient

    payload = request.get_json(force=True, silent=True)
    enabled = bool(payload["enabled"]) if isinstance(payload, dict) and "enabled" in payload else None
    st, body = toggle_national_recipient(
        rid,
        enabled=enabled,
        actor=_district_notify_actor(),
        path=NATIONAL_PATH,
    )
    return jsonify(body), st


@app.route("/api/national-recipients/<rid>/delete", methods=["POST"])
@app.route("/api/national-recipients/<rid>", methods=["DELETE"])
def api_national_recipients_delete(rid: str):
    if not _district_can_edit_notify():
        return jsonify({"ok": False, "error": "当前账号无权修改全国收件人"}), 403
    from directory_sync import NATIONAL_PATH
    from reportdb.recipients import delete_national_recipient

    st, body = delete_national_recipient(rid, path=NATIONAL_PATH)
    return jsonify(body), st


@app.post("/contacts/national/add")
def contacts_national_add():
    if not _district_can_edit_notify():
        return jsonify({"error": "当前账号无权修改全国收件人"}), 403
    from directory_sync import NATIONAL_PATH
    from reportdb.recipients import upsert_national_recipient

    name = str(request.form.get("name") or "").strip()
    phone = str(request.form.get("phone") or "").strip()
    open_id = str(request.form.get("open_id") or "").strip()
    note = str(request.form.get("note") or "").strip()
    if name or phone or open_id:
        upsert_national_recipient(
            {"name": name, "phone": phone, "open_id": open_id, "note": note},
            actor=_district_notify_actor(),
            path=NATIONAL_PATH,
        )
    return redirect(url_for("contacts_page"))


@app.post("/contacts/national/delete")
def contacts_national_delete():
    if not _district_can_edit_notify():
        return jsonify({"error": "当前账号无权修改全国收件人"}), 403
    from directory_sync import NATIONAL_PATH, load_national_recipients, save_national_recipients
    from reportdb.recipients import delete_national_recipient

    rid = str(request.form.get("id") or "").strip()
    if rid:
        delete_national_recipient(rid, path=NATIONAL_PATH)
        return redirect(url_for("contacts_page"))
    name = str(request.form.get("name") or "").strip()
    phone = str(request.form.get("phone") or "").strip()
    kept = [
        item
        for item in load_national_recipients(include_disabled=True)
        if not (item.get("name") == name and (not phone or item.get("phone") == phone))
    ]
    save_national_recipients(kept, resolve=False)
    return redirect(url_for("contacts_page"))


def _current_notify_summary() -> dict[str, Any]:
    return get_district_notify_summary(store=_district_notify_store)


def _segments_base_for_request() -> str:
    host = (request.headers.get("X-Forwarded-Host") or request.headers.get("Host") or "").strip()
    try:
        from mhero_auth.store_groups import segments_public_base

        return str(segments_public_base(host)).rstrip("/")
    except Exception:  # noqa: BLE001
        raw_host = host.split(",")[0].strip().lower()
        host_only = raw_host.split("]")[0].lstrip("[") if raw_host.startswith("[") else raw_host.split(":")[0]
        grp = (os.getenv("MHERO_GROUPS_URL") or "").strip().rstrip("/")
        if host_only in {"127.0.0.1", "localhost", "testserver", "::1"} and grp and grp.lower() not in {"0", "off", "false", "disabled", "none"}:
            return grp
        base = (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")
        return f"{base}/segments"


def _attach_catalog_archive_links(catalog: dict[str, Any]) -> dict[str, Any]:
    seg_base = _segments_base_for_request()
    stores_url = f"{seg_base}/stores"
    vehicles_url = f"{seg_base}/vehicles"
    owners_url = f"{seg_base}/owners"
    link_map = {
        "store_regions": [{"label": "门店档案底表", "url": stores_url}],
        "owner_vehicle_files": [{"label": "车辆档案底表", "url": vehicles_url}],
        "owner_customer_info": [{"label": "车主档案底表", "url": owners_url}],
        "owner_customer_vehicles": [
            {"label": "车主档案底表", "url": owners_url},
            {"label": "车辆档案底表", "url": vehicles_url},
        ],
    }
    items = catalog.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                links = link_map.get(str(item.get("id") or ""))
                if links:
                    item["archive_links"] = [dict(x) for x in links]
    catalog["archive_shortcuts"] = [
        {"id": "stores", "label": "门店档案底表", "url": stores_url},
        {"id": "owners", "label": "车主档案底表", "url": owners_url},
        {"id": "vehicles", "label": "车辆档案底表", "url": vehicles_url},
    ]
    return catalog


@app.get("/")
def index():
    settings = load_settings()
    notify_summary = _current_notify_summary()
    ok, state = _browser_ok()
    if ok and state.get("port"):
        _ensure_keepalive_process(allow_launch_browser=False)
    keepalive_info = _get_keepalive_info(state)
    catalog = _attach_catalog_archive_links(load_catalog(plugin_root=PLUGIN_ROOT, dashboard_only=True))
    seg_base = _segments_base_for_request()
    return render_template(
        "dashboard.html",
        browser=state or None,
        browser_ok=ok,
        browser_label=("需重新登录" if keepalive_info["need_login"] else ("在线" if ok else "离线")),
        keepalive_info=keepalive_info,
        available_browsers=_detect_available_browsers(),
        catalog_items=catalog["items"],
        stores_archive_url=f"{seg_base}/stores",
        owners_archive_url=f"{seg_base}/owners",
        vehicles_archive_url=f"{seg_base}/vehicles",
        year=int(settings["year"]),
        quarter=int(settings["quarter"]),
        notify_feishu=bool(notify_summary["sync_completed_enabled"]),
        notify_summary=notify_summary,
        can_edit=_district_can_edit_notify(),
        latest_report=_latest_report(),
        engine_reportdb=_engine_reportdb(),
    )


@app.get("/api/status")
def api_status():
    ok, state = _browser_ok()
    if ok and state.get("port"):
        _ensure_keepalive_process(allow_launch_browser=False)
    keepalive_info = _get_keepalive_info(state)
    catalog = _attach_catalog_archive_links(load_catalog(plugin_root=PLUGIN_ROOT, dashboard_only=True))
    notify_summary = _current_notify_summary()
    settings = load_settings()
    settings["notify_feishu"] = bool(notify_summary["sync_completed_enabled"])
    with _pipeline_lock:
        pipeline = dict(_pipeline_state)
    if pipeline.get("summary"):
        pipeline["summary"] = redact_text(str(pipeline["summary"]))
    if isinstance(pipeline.get("result"), dict) and pipeline["result"].get("error"):
        pipeline["result"] = {**pipeline["result"], "error": redact_text(str(pipeline["result"]["error"]))}
    latest_rep = _latest_report()
    raw_monitor = keepalive_info.get("session_monitor") or _safe_load_session_monitor()
    if isinstance(raw_monitor, dict) and isinstance(raw_monitor.get("recent"), list):
        raw_monitor = {
            **raw_monitor,
            "recent": [
                {
                    **ev,
                    "title": redact_text(str(ev.get("title") or "")),
                    "markers": [redact_text(str(m)) for m in (ev.get("markers") or [])],
                }
                if isinstance(ev, dict)
                else ev
                for ev in raw_monitor["recent"]
            ],
        }
    return jsonify(
        {
            "browser_ok": ok,
            "browser": {
                "alive": ok,
                "startedAt": state.get("startedAt") or "",
                "dms_page": ok,
            }
            if state
            else {},
            "available_browsers": _detect_available_browsers(),
            "keepalive_running": keepalive_info["running"],
            "keepalive_info": keepalive_info,
            "settings": settings,
            "notify_summary": notify_summary,
            "pipeline": pipeline,
            "catalog": catalog,
            "latest_report": Path(latest_rep).name if latest_rep else "",
            "has_latest_report": bool(latest_rep),
            "latest_summary": redact_text(str(pipeline.get("summary") or _latest_manifest_summary())),
            "template": ({"retired": True} if _engine_reportdb() else _template_info()),
            "engine": "reportdb" if _engine_reportdb() else "excel",
            "session_monitor": raw_monitor,
        }
    )


@app.post("/api/browser/launch")
def api_browser_launch():
    if not _district_can_write():
        return jsonify({"ok": False, "error": "当前账号无权启动登录会话"}), 403
    data = request.get_json(force=True, silent=True) or {}
    browser_name = str(data.get("browser") or DEFAULT_BROWSER_NAME)

    existing_state = _load_browser_state()
    existing_port = int((existing_state or {}).get("port") or 0)
    if existing_state and existing_port and cdp_is_ready(existing_port):
        ensure_dms_tab(existing_port)
        write_browser_state(_state_file(create=True), existing_state)
        _ensure_keepalive_process(allow_launch_browser=False)
        return jsonify(
            {
                "launched": True,
                "reused": True,
                "message": "DMS 登录会话已在运行，已连接当前会话",
            }
        )

    try:
        browser_executable = detect_browser(browser_name, None)
    except FileNotFoundError as exc:
        return jsonify({"error": _sanitize_ui_text(str(exc)) or "未找到可用浏览器"}), 400

    port = find_free_port()
    browser_profile_dir = _browser_profile_dir(create=True)
    cmd = build_shared_chromium_command(browser_executable, port, browser_profile_dir)

    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception as exc:
        return jsonify({"error": f"启动登录会话失败：{_sanitize_ui_text(str(exc))}"}), 500

    time.sleep(3)

    if not process_is_running(proc.pid):
        recovered = _find_existing_browser()
        if recovered and cdp_is_ready(int(recovered.get("port") or 0)):
            write_browser_state(_state_file(create=True), recovered)
            return jsonify(
                {
                    "launched": True,
                    "reused": True,
                    "message": "已自动连接到现有登录会话",
                }
            )
        return jsonify({"error": "登录会话启动异常，请检查是否已有登录窗口在运行"}), 500

    write_browser_state(
        _state_file(create=True),
        {
            "port": port,
            "pid": proc.pid,
            "browserExecutable": str(browser_executable),
            "browserProfileDir": str(browser_profile_dir),
            "targetUrl": DEFAULT_TARGET_URL,
            "startedAt": beijing_iso(),
        },
    )
    ensure_dms_tab(port)

    if sys.platform == "darwin":
        try:
            subprocess.run(
                ["osascript", "-e", f'tell application "{Path(browser_executable).stem}" to activate'],
                capture_output=True,
                timeout=5,
            )
        except Exception:
            pass

    _ensure_keepalive_process(allow_launch_browser=False)
    return jsonify(
        {
            "launched": True,
            "message": "已打开 DMS 登录页面，请完成登录",
        }
    )


@app.post("/api/browser/disconnect")
def api_browser_disconnect():
    if not _district_can_write():
        return jsonify({"ok": False, "error": "当前账号无权断开登录会话"}), 403
    _stop_keepalive_process()
    try:
        _state_file(create=False).unlink(missing_ok=True)
    except OSError:
        pass
    return jsonify({"disconnected": True})


@app.post("/api/settings")
def api_settings():
    if not _district_can_edit_notify():
        return jsonify({"error": "当前账号无权修改配置"}), 403
    data = request.get_json(force=True, silent=True) or {}
    year = int(data.get("year") or 0)
    quarter = int(data.get("quarter") or 0)
    if year < 2020 or quarter not in {1, 2, 3, 4}:
        return jsonify({"error": "年份/季度无效"}), 400
    notify = _parse_notify_flag(data, default=None)
    if notify is not None:
        set_district_sync_completed_enabled(
            bool(notify),
            actor=_district_notify_actor(),
            store=_district_notify_store,
        )
        save_settings(year, quarter, notify_feishu=bool(notify))
    else:
        save_settings(year, quarter)
    notify_summary = _current_notify_summary()
    settings = load_settings()
    settings["notify_feishu"] = bool(notify_summary["sync_completed_enabled"])
    notify_text = "开启" if settings["notify_feishu"] else "关闭"
    return jsonify(
        {
            "message": f"已保存报表周期 {year} Q{quarter}（日报飞书推送：{notify_text}）",
            "settings": settings,
            "notify_summary": notify_summary,
        }
    )


@app.get("/api/template")
def api_template_info():
    if _engine_reportdb():
        return jsonify(_TEMPLATE_RETIRED[0]), _TEMPLATE_RETIRED[1]
    return jsonify(_template_info())


@app.get("/api/template/download")
def api_template_download():
    if _engine_reportdb():
        return jsonify(_TEMPLATE_RETIRED[0]), _TEMPLATE_RETIRED[1]
    if not DEFAULT_TEMPLATE_PATH.exists():
        return jsonify({"error": "默认模板不存在"}), 404
    return send_xlsx_file(DEFAULT_TEMPLATE_PATH, display_name="report_template.xlsx")


@app.post("/api/template")
def api_template_upload():
    if not _district_can_write():
        return jsonify({"ok": False, "error": "当前账号无权上传或修改标准模板"}), 403
    if _engine_reportdb():
        return jsonify(_TEMPLATE_RETIRED[0]), _TEMPLATE_RETIRED[1]
    with _pipeline_lock:
        if _pipeline_state["running"]:
            return jsonify({"error": "数据同步任务运行中，请稍后再上传模板"}), 409

    upload = request.files.get("template")
    if upload is None or not upload.filename:
        return jsonify({"error": "请选择要上传的模板文件"}), 400

    original_name = Path(upload.filename).name
    if not original_name.lower().endswith(".xlsx"):
        return jsonify({"error": "仅支持 .xlsx 模板"}), 400

    content = upload.read()
    if not content:
        return jsonify({"error": "上传文件为空"}), 400
    try:
        _validate_xlsx(content)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    DEFAULT_TEMPLATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    backup = _backup_current_template()
    DEFAULT_TEMPLATE_PATH.write_bytes(content)
    meta = {
        "uploaded_as": original_name,
        "uploaded_at": beijing_strftime("%Y-%m-%d %H:%M:%S"),
        "size": len(content),
        "backup": backup,
        "safe_name": secure_filename(original_name) or "report_template.xlsx",
    }
    _template_meta_path().write_text(
        json.dumps(meta, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return jsonify(
        {
            "message": f"已更新标准模板（{original_name}）",
            "template": _template_info(),
            "backup": backup,
        }
    )


@app.get("/api/report/latest")
def api_report_latest():
    path = _latest_report()
    if not path:
        return jsonify({"error": "暂无生成的报表"}), 404
    report = Path(path)
    return send_xlsx_file(report, display_name=report.name)


@app.post("/api/pipeline/run")
def api_pipeline_run():
    if not _district_can_write():
        return jsonify({"ok": False, "error": "当前账号无权触发同步或生成日报"}), 403
    data = request.get_json(force=True, silent=True) or {}
    with _pipeline_lock:
        if _pipeline_state["running"]:
            return jsonify({"error": "任务正在运行中"}), 409

    settings = load_settings()
    notify_summary = _current_notify_summary()
    rule_enabled = bool(notify_summary["sync_completed_enabled"])
    year = int(data.get("year") or settings["year"])
    quarter = int(data.get("quarter") or settings["quarter"])
    requested_notify = _parse_notify_flag(data, default=rule_enabled)
    notify = bool(rule_enabled and (requested_notify if requested_notify is not None else True))

    if data.get("save_settings", True):
        # 仅保存报表周期，不覆盖「通知管理」中的长期推送规则
        save_settings(year, quarter)

    skip_crawl = bool(data.get("skip_crawl"))
    threading.Thread(
        target=_run_pipeline_job,
        args=(year, quarter, skip_crawl),
        kwargs={"notify_feishu": notify},
        daemon=True,
    ).start()
    return jsonify(
        {
            "started": True,
            "year": year,
            "quarter": quarter,
            "skip_crawl": skip_crawl,
            "notify_feishu": notify,
            "notify_rule_enabled": rule_enabled,
        }
    )


# ------------------------------------------------------------------ 数据中台开放接口（/api/v1/*）
@app.get("/api/v1/catalog")
def api_v1_catalog():
    cat = _attach_catalog_archive_links(load_catalog(plugin_root=PLUGIN_ROOT))
    with _pipeline_lock:
        task = {
            "running": _pipeline_state["running"],
            "dataset": _pipeline_state["dataset"],
            "label": _pipeline_state["label"],
            "started_at": _pipeline_state["started_at"],
            "finished_at": _pipeline_state["finished_at"],
            "status": _pipeline_state["status"],
        }
    return jsonify({"ok": True, **cat, "sync_task": task})


@app.get("/api/v1/datasets/<dataset_id>")
def api_v1_dataset_get(dataset_id: str):
    if dataset_id not in DATASET_SPECS:
        return jsonify({"ok": False, "error": "not_found", "message": f"未知数据集：{dataset_id}"}), 404
    data = read_dataset_json(dataset_id, plugin_root=PLUGIN_ROOT)
    if data is None:
        return jsonify({"ok": False, "error": "empty", "message": "该数据集暂无已同步数据"}), 404
    return jsonify({"ok": True, **data})


def _is_internal_service_request() -> bool:
    from flask import g as _fg

    if request.headers.get("X-MHero-Token") or request.headers.get("X-Service-Token"):
        return True
    auth = str(request.headers.get("Authorization") or "").strip().lower()
    if auth.startswith("bearer "):
        return True
    sess = getattr(_fg, "mhero_session", None)
    return bool(sess is not None and getattr(sess, "via", "") in {"token", "service-token", "service"})


def _mask_xlsx_for_browser(xlsx_path: Path) -> bytes:
    """对浏览器下载的工作簿仅脱敏手机号与 18 位身份证号，VIN/姓名/车牌/地址等保持原样。"""
    import openpyxl

    try:
        from mhero_auth.privacy import mask_id_card as _mid, mask_phone as _mph, mask_sensitive_text as _mst
    except ImportError:  # pragma: no cover
        _mph = redact_text
        _mid = redact_text
        _mst = redact_text

    phone_tokens = ("phone", "mobile", "手机", "电话")
    id_tokens = ("id_card", "id_no", "id_number", "cert_no", "身份证", "证件号")

    src_wb = openpyxl.load_workbook(xlsx_path, read_only=True, data_only=True)
    dst_wb = openpyxl.Workbook(write_only=True)
    try:
        for sheet_name in src_wb.sheetnames:
            src_ws = src_wb[sheet_name]
            dst_ws = dst_wb.create_sheet(title=sheet_name)
            phone_cols: set[int] = set()
            id_cols: set[int] = set()
            for r_idx, row in enumerate(src_ws.iter_rows(values_only=True)):
                vals = list(row)
                if r_idx == 0:
                    for c_idx, h in enumerate(vals):
                        hs = str(h or "").strip()
                        hl = hs.lower()
                        if any(t in hl or t in hs for t in phone_tokens) and "hash" not in hl:
                            phone_cols.add(c_idx)
                        elif any(t in hl or t in hs for t in id_tokens):
                            id_cols.add(c_idx)
                    dst_ws.append(vals)
                    continue
                for c_idx, v in enumerate(vals):
                    if v is None or v == "":
                        continue
                    if c_idx in phone_cols:
                        vals[c_idx] = _mph(str(int(v)) if isinstance(v, float) and v.is_integer() else str(v))
                    elif c_idx in id_cols:
                        vals[c_idx] = _mid(str(v))
                    elif isinstance(v, str):
                        vals[c_idx] = _mst(v)
                dst_ws.append(vals)
        buf = BytesIO()
        dst_wb.save(buf)
        return buf.getvalue()
    finally:
        src_wb.close()


@app.get("/api/v1/datasets/<dataset_id>/xlsx")
def api_v1_dataset_xlsx(dataset_id: str):
    if dataset_id not in DATASET_SPECS:
        return jsonify({"ok": False, "error": "not_found", "message": f"未知数据集：{dataset_id}"}), 404
    xlsx_path = get_dataset_xlsx_path(dataset_id, plugin_root=PLUGIN_ROOT)
    if xlsx_path is None:
        return jsonify({"ok": False, "error": "empty", "message": "该数据集暂无可下载的 Excel 文件"}), 404
    cat = load_catalog(plugin_root=PLUGIN_ROOT)
    meta = cat["datasets"].get(dataset_id) or {}
    snap = (meta.get("snapshot_date") or beijing_strftime("%Y-%m-%d")).replace("-", "")
    label = DATASET_SPECS[dataset_id]["label"]
    display_name = f"{label}_{snap}.xlsx"
    if _is_internal_service_request():
        return send_xlsx_file(xlsx_path, display_name=display_name)
    masked_bytes = _mask_xlsx_for_browser(xlsx_path)
    return send_xlsx_file(BytesIO(masked_bytes), display_name=display_name)


@app.post("/api/v1/sync")
def api_v1_sync():
    if not _district_can_write():
        return jsonify({"ok": False, "error": "forbidden", "message": "当前账号无权触发数据同步"}), 403
    data = request.get_json(force=True, silent=True) or {}
    dataset = str(data.get("dataset") or "all").strip()
    if dataset not in _SYNC_LABELS:
        return jsonify({"ok": False, "error": "invalid_dataset", "message": f"不支持的同步类型：{dataset}"}), 400

    try:
        days = int(data.get("days") or 30)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_days", "message": "天数参数无效"}), 400
    days = max(1, min(days, 365))

    try:
        if_stale_minutes = float(data.get("if_stale_minutes") or 0.0)
    except (TypeError, ValueError):
        if_stale_minutes = 0.0

    year = int(data["year"]) if data.get("year") else None
    quarter = int(data["quarter"]) if data.get("quarter") else None
    notify = _parse_notify_flag(data, default=None)
    wait = bool(data.get("wait", False))
    label = _SYNC_LABELS[dataset]

    if wait:
        res = _execute_hub_sync(
            dataset,
            days=days,
            year=year,
            quarter=quarter,
            notify_feishu=notify,
            if_stale_minutes=if_stale_minutes,
        )
        code = 200 if res.get("ok") else 502
        return jsonify(res), code

    with _pipeline_lock:
        if _pipeline_state["running"]:
            return jsonify({"ok": False, "error": "busy", "message": "已有同步任务正在运行中，请稍候"}), 409

    threading.Thread(
        target=_execute_hub_sync,
        args=(dataset,),
        kwargs={
            "days": days,
            "year": year,
            "quarter": quarter,
            "notify_feishu": notify,
            "if_stale_minutes": if_stale_minutes,
        },
        daemon=True,
    ).start()
    return jsonify(
        {
            "ok": True,
            "started": True,
            "dataset": dataset,
            "message": f"已开始同步：{label}",
        }
    )


@app.post("/api/v1/owners/import")
def api_v1_owners_import():
    """导入本地下载的车主/车辆三份 Excel（车辆档案 / 客户信息 / 客户车辆关系），落盘后自动通知分群系统刷新。"""
    if not _district_can_edit_notify():
        return jsonify({"ok": False, "error": "forbidden", "message": "当前账号无权导入业务数据"}), 403

    import tempfile

    file_map = {
        "vehicle_files": request.files.get("vehicle_files"),
        "customer_info": request.files.get("customer_info"),
        "customer_vehicles": request.files.get("customer_vehicles"),
    }
    provided = {k: f for k, f in file_map.items() if f is not None and f.filename}
    if not provided:
        return jsonify({"ok": False, "error": "empty", "message": "请至少选择一份 .xlsx 文件"}), 400

    notify_raw = str(request.form.get("notify_groups") or "1").strip().lower()
    notify_groups = notify_raw not in {"0", "false", "no", "off"}

    saved_paths: dict[str, Path] = {}
    with tempfile.TemporaryDirectory(prefix="dms_owner_import_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        for field_name, upload in provided.items():
            orig_name = Path(upload.filename or "").name
            if not orig_name.lower().endswith(".xlsx"):
                return jsonify({"ok": False, "error": "invalid_type", "message": f"{orig_name} 不是有效的 .xlsx 文件"}), 400
            content = upload.read()
            if not content:
                return jsonify({"ok": False, "error": "empty_file", "message": f"{orig_name} 文件内容为空"}), 400
            try:
                _validate_xlsx(content)
            except ValueError as exc:
                return jsonify({"ok": False, "error": "invalid_xlsx", "message": str(exc)}), 400
            dst = tmp_root / f"{field_name}.xlsx"
            dst.write_bytes(content)
            os.chmod(dst, 0o600)
            saved_paths[field_name] = dst

        res = import_owner_archives_from_files(
            vehicle_files=saved_paths.get("vehicle_files"),
            customer_info=saved_paths.get("customer_info"),
            customer_vehicles=saved_paths.get("customer_vehicles"),
            plugin_root=PLUGIN_ROOT,
            notify_groups=notify_groups,
            source="dms-console-import",
        )
    if not res.get("ok"):
        err_msg = "；".join(f"{DATASET_SPECS.get(k, {}).get('label', k)}：{v}" for k, v in (res.get("errors") or {}).items())
        return jsonify({"ok": False, "error": "import_failed", "message": err_msg or "导入失败", **res}), 400

    labels = [DATASET_SPECS.get(k, {}).get("label", k) for k in (res.get("published") or {}).keys()]
    return jsonify(
        {
            "ok": True,
            "message": f"已导入并刷新：{'、'.join(labels)}",
            "published": {
                k: {
                    "id": v.get("id"),
                    "label": v.get("label"),
                    "record_count": v.get("record_count"),
                    "synced_at": v.get("synced_at"),
                }
                for k, v in (res.get("published") or {}).items()
            },
            "groups_notify": res.get("groups_notify"),
        }
    )


# ── HeroClaw 通知管理统一模块 ──────────────────────────────────
def _district_can_edit_notify() -> bool:
    return _district_can_write()


def _district_notify_actor() -> str:
    from flask import g as _fg
    from reportdb.recipients import resolve_person_name

    sess = getattr(_fg, "mhero_session", None)
    if sess is not None and getattr(sess, "via", "") != "auth-off":
        disp = str(getattr(sess, "display", "") or "").strip()
        uname = str(getattr(sess, "name", "") or "").strip()
        return resolve_person_name(disp or uname, username=uname, fallback="管理员")
    return "管理员"


def _district_national_extra_top_html() -> str:
    from directory_sync import NATIONAL_PATH, national_rows_for_page
    from reportdb.recipients import render_national_recipients_widget, staff_options_for_ui

    return render_national_recipients_widget(
        can_edit=_district_can_edit_notify(),
        items=national_rows_for_page(),
        staff_options=staff_options_for_ui(national_path=NATIONAL_PATH),
    )


def _render_district_notifications_page(panel_html: str) -> str:
    return render_template("notifications.html", panel_html=panel_html)


try:
    from mhero_auth.heroclaw import NotifyConfigStore as _HCNotifyStore
    from mhero_auth.notify_ui import register_flask_notify_routes as _hc_register_routes

    _district_notify_store = _HCNotifyStore(
        "district",
        PLUGIN_ROOT / ".runtime" / "heroclaw_district_rules.json",
    )
    _hc_register_routes(
        app,
        _district_notify_store,
        render_page=_render_district_notifications_page,
        can_edit_fn=_district_can_edit_notify,
        actor_fn=_district_notify_actor,
        extra_top_html_fn=_district_national_extra_top_html,
    )
except ImportError:  # pragma: no cover
    _district_notify_store = None


def main() -> int:
    parser = argparse.ArgumentParser(description="DMS 数据同步控制台")
    parser.add_argument("--host", default=os.getenv("CONSOLE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("CONSOLE_PORT", "9003")))
    args = parser.parse_args()
    print(f"DMS 数据同步控制台 http://{args.host}:{args.port}")
    print(f"Session home: {get_session_home(PLUGIN_ROOT)}")
    print(f"DMS hub data dir: {get_dms_data_dir(PLUGIN_ROOT)}")
    _start_keepalive_watchdog()
    app.run(host=args.host, port=args.port, debug=False, use_reloader=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
