"""只读 Web：每张汇总表一个页面 + 每个明细数据集一个页面 + JSON API。

启动：python -m reportdb.webapp --port 9013   （默认只监听 127.0.0.1）
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit

import hashlib
import hmac
import os
import re
import time

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import calc, config
from .datasets import BY_KEY, DATASETS, Dataset
from .db import connect, get_meta, migrate
from .export import multi_rows_to_xlsx, rows_to_xlsx, sheets_to_xlsx
from . import daily_report as daily_mod
from . import entity_links as entity_links_mod
from . import exclusions as excl_mod
from . import exemptions as ex_mod
from . import spare as spare_mod
from . import stores as stores_mod
from . import recipients as recip_mod
from .auth import AuthError, get_backend, service
from .auth.base import Identity
from .forbidden_page import DEFAULT_HUB_URL, render_no_access
from .auth.oidc import STATE_COOKIE

try:
    from mhero_auth import policy as _mhero_policy, roles as _mhero_roles
    from mhero_auth.core import (
        SSO_COOKIE_DEFAULT as _SSO_COOKIE_DEFAULT,
        Session as _MHeroSession,
        clear_sso_cookie as _clear_sso_cookie,
        sign_action_token as _sign_action_token,
        verify_action_token as _verify_action_token,
        verify_sso_ticket as _verify_sso_ticket,
        verify_sso_token as _verify_sso_token,
    )
except ImportError:  # pragma: no cover
    _mhero_policy = None
    _mhero_roles = None
    _MHeroSession = None
    _SSO_COOKIE_DEFAULT = "mh_sso"
    _sign_action_token = None
    _verify_action_token = None
    _verify_sso_token = None
    _verify_sso_ticket = None
    _clear_sso_cookie = None
from .masking import (
    mask_exemption_log_row,
    mask_exemption_row,
    mask_phone,
    mask_row,
    mask_sensitive_text,
)
from . import store_indicators as si_mod
from . import weekly_report as weekly_mod
from .weekly_parse import WeeklyParseError
from dataclasses import replace

from .tables import PCT1 as PCT1_FMT, Sheet, fmt_value

TABLE_TITLES = {   # 网页上展示的 4 张表（每张都带名次，可按名次排序；不再单列「排序」页）
    "summary": ("总表", "全国 + 各区域 × 六项指标，点列头按该指标名次排序"),
    "region-indicators": ("区域指标", "每个指标一张表，区域按名次 1…N 排列"),
    "direct-stores": ("直营店指标", "直营店 × 六项指标，每个指标按名次 1…N 排列"),
    "spare-parts": ("常备件备库率", "各特约店 × 常备件库存（>0 计为已备）"),
}
# 旧地址/旧 API 键仍可用：页面重定向，API/导出按计算层原键取数
LEGACY_PAGES = {"region-ranking": "region-indicators", "direct-ranking": "direct-stores"}
CALC_SLUG = {"region-indicators": "region-ranking"}
EXPORT_NAMES = {"summary": "总表", "region-ranking": "区域指标", "direct-stores": "直营店指标", "spare-parts": "常备件备库率"}  # 网页导出的 sheet 名（日报 xlsx 不受影响）
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_TPL = Jinja2Templates(directory=str(Path(__file__).resolve().parent / "templates"))

# 设计系统（antd-lite.css + Ant Design Icons 本地 sprite）：进程内缓存，模板里
# 用 <style>{{ ds_css|safe }}</style> 与 <body> 开头的 {{ ds_sprite|safe }} 注入。
_DS_DIR = Path(__file__).resolve().parent / "assets" / "ds"
_DS_CACHE: dict[str, str] = {}


def _ds_asset(name: str) -> str:
    if name not in _DS_CACHE:
        _DS_CACHE[name] = (_DS_DIR / name).read_text(encoding="utf-8")
    return _DS_CACHE[name]


_TPL.env.globals["ds_css"] = _ds_asset("antd-lite.css")
_TPL.env.globals["ds_sprite"] = _ds_asset("sprite.svg")
_TPL.env.globals["ds_cards"] = _ds_asset("cards.js")
_TPL.env.globals["ds_feedback"] = _ds_asset("feedback.js")

# 共享断行过滤器（design-system/linebreak.py 由 sync.sh 同步到 assets/ds/）
from .assets.ds.linebreak import ds_wbr_filename, nobreak_tail  # noqa: E402

_TPL.env.filters["nobreak_tail"] = nobreak_tail
_TPL.env.filters["ds_wbr_filename"] = ds_wbr_filename

# 品牌静态资源（logo / favicon；无鉴权挂载，登录页 favicon 也要能用）
from starlette.staticfiles import StaticFiles as _StaticFiles


def stock_store_options(conn, date: str, region: str) -> list[str]:
    """库存页门店下拉：导出行里的简称，以及经由门店表与「门店关联」匹配到的标准门店名称。"""
    resolver = stores_mod.build_store_resolver(conn)
    reg_norm = (stores_mod.norm_region(region) or region).casefold() if region else ""
    opts: set[str] = set()
    for r in conn.execute(
        "SELECT DISTINCT store_code, store_name FROM stock_items WHERE snapshot_date=?",
        (date,),
    ):
        raw_code = str(r["store_code"] or "").strip()
        raw_name = str(r["store_name"] or "").strip()
        if raw_code:
            st = resolver(raw_code, None, allow_name_fallback=False)
        else:
            st = resolver(None, raw_name, allow_name_fallback=True)
        if reg_norm:
            if st is None:
                continue
            st_reg = (st.get("region") or "").casefold()
            if st_reg != reg_norm:
                continue
            if raw_name:
                opts.add(raw_name)
            if st.get("name"):
                opts.add(st["name"])
        else:
            if raw_name:
                opts.add(raw_name)
            if st is not None and st.get("name"):
                opts.add(st["name"])
    return sorted(opts)


def create_app(db_path: str | Path | None = None) -> FastAPI:
    app = FastAPI(title="区域报表", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/ds/brand", _StaticFiles(directory=str(_DS_DIR / "brand")), name="mhero-brand")
    path = Path(db_path) if db_path else config.db_path()
    boot = connect(path)
    migrate(boot)
    boot.close()

    def get_conn():
        conn = connect(path)
        try:
            stores_mod.maybe_refresh_from_contacts_export(conn)
            stores_mod.maybe_refresh_from_store_groups(conn)
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ 认证
    def conn_factory():
        return connect(path)

    backend = get_backend(conn_factory)
    app.state.auth_backend = backend

    PREVIEW_COOKIE = "reportdb_preview"

    class NotAuthenticated(Exception):
        pass

    class NoAppAccess(Exception):
        def __init__(self, display_name: str = ""):
            super().__init__("no app access")
            self.display_name = display_name

    class AccountDisabled(Exception):
        def __init__(self, message: str = "账号已被停用"):
            super().__init__(message)
            self.message = message

    class PasswordSetupRequired(Exception):
        pass

    def _norm_role(raw: Any) -> str:
        r = str(raw or "").strip().lower()
        if r in ("admin", "readonly_admin", "supervisor", "store", "user"):
            return r
        if r == "viewer":
            return "user"
        return "user"

    def _norm_region_val(raw: Any) -> str:
        if _mhero_policy is not None:
            return _mhero_policy.normalize_region(raw)
        return str(raw or "").strip()

    _UNIFIED_GATEWAY_HOST = "sso-after-sales.m-hero.com"

    def _login_mode() -> str:
        return (
            os.getenv("MHERO_AUTH_REPORTDB_LOGIN_MODE")
            or os.getenv("MHERO_AUTH_LOGIN_MODE")
            or "casdoor"
        ).strip().lower()

    def _is_feishu_otp() -> bool:
        return _login_mode() == "feishu_otp"

    def _sso_secret() -> str:
        return (
            os.getenv("MHERO_AUTH_REPORTDB_SSO_SECRET")
            or os.getenv("MHERO_AUTH_SSO_SECRET")
            or os.getenv("MHERO_AUTH_REPORTDB_SESSION_SECRET")
            or os.getenv("MHERO_AUTH_SESSION_SECRET")
            or ""
        ).strip()

    def _action_token_secret(conn=None) -> str:
        secret = _sso_secret()
        if secret:
            return secret
        if conn is not None:
            try:
                return str(service.secret_key(conn) or "").strip()
            except Exception:  # noqa: BLE001
                pass
        return ""

    def _public_base_url() -> str:
        return (os.getenv("MHERO_PUBLIC_BASE_URL") or "https://sso-after-sales.m-hero.com").strip().rstrip("/")

    def _sso_cookie_name() -> str:
        return (os.getenv("MHERO_AUTH_SSO_COOKIE_NAME") or _SSO_COOKIE_DEFAULT or "mh_sso").strip()

    def _sso_cookie_domain() -> str:
        return (os.getenv("MHERO_AUTH_REPORTDB_COOKIE_DOMAIN") or os.getenv("MHERO_AUTH_COOKIE_DOMAIN") or "").strip()

    def _request_host_only(request: Request | None) -> str:
        if request is None:
            return ""
        raw = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip().lower()
        if raw.startswith("["):
            return raw.split("]")[0].lstrip("[")
        return raw.split(":")[0]

    def _hub_base_url(request: Request | None = None) -> str:
        if _request_host_only(request) == _UNIFIED_GATEWAY_HOST:
            return f"https://{_UNIFIED_GATEWAY_HOST}"
        return (os.getenv("MHERO_AUTH_HUB_URL") or os.getenv("MHERO_HUB_URL") or DEFAULT_HUB_URL).strip().rstrip("/")

    def _hub_accounts_url(request: Request | None = None) -> str:
        return f"{_hub_base_url(request)}/admin/accounts"

    def _report_public_base(request: Request) -> str:
        if _request_host_only(request) == _UNIFIED_GATEWAY_HOST:
            return f"https://{_UNIFIED_GATEWAY_HOST}/report"
        explicit = (
            os.getenv("REPORTDB_PUBLIC_BASE_URL")
            or os.getenv("MHERO_AUTH_REPORTDB_BASE_URL")
            or ""
        ).strip().rstrip("/")
        if explicit:
            return explicit
        raw_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
        if raw_host:
            proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "https").split(",")[0].strip()
            return f"{proto}://{raw_host}".rstrip("/")
        return str(request.base_url).rstrip("/")

    def _hub_login_url(request: Request, next_path: str = "/") -> str:
        nxt = safe_next(next_path)
        if _request_host_only(request) == _UNIFIED_GATEWAY_HOST:
            if nxt == "/report" or nxt.startswith("/report/"):
                full_next = nxt
            else:
                full_next = "/report" + (nxt if nxt.startswith("/") else "/" + nxt)
            return f"https://{_UNIFIED_GATEWAY_HOST}/_auth/login?next={quote(full_next, safe='')}"
        full_url = _report_public_base(request) + nxt
        return f"{_hub_base_url(request)}/_auth/login?next={quote(full_url, safe='')}"

    def _hub_set_password_url(request: Request, next_path: str = "/") -> str:
        nxt = safe_next(next_path)
        if _request_host_only(request) == _UNIFIED_GATEWAY_HOST:
            if nxt == "/report" or nxt.startswith("/report/"):
                full_next = nxt
            else:
                full_next = "/report" + (nxt if nxt.startswith("/") else "/" + nxt)
            return f"https://{_UNIFIED_GATEWAY_HOST}/_auth/set-password?next={quote(full_next, safe='')}"
        full_url = _report_public_base(request) + nxt
        return f"{_hub_base_url(request)}/_auth/set-password?next={quote(full_url, safe='')}"

    def _hub_logout_url(request: Request) -> str:
        return f"{_hub_base_url(request)}/_auth/logout"

    def _clear_auth_cookies(request: Request, resp: Response) -> None:
        resp.delete_cookie(service.SESSION_COOKIE, path="/")
        cname = _sso_cookie_name()
        if _is_feishu_otp() or cname in request.cookies:
            sec = secure_cookie(request)
            dom = _sso_cookie_domain()
            if _clear_sso_cookie is not None:
                resp.headers.append("set-cookie", _clear_sso_cookie(secure=sec, cookie_name=cname, domain=dom, path="/"))
                if dom:
                    resp.headers.append("set-cookie", _clear_sso_cookie(secure=sec, cookie_name=cname, domain="", path="/"))
            else:
                resp.delete_cookie(cname, path="/")
                if dom:
                    resp.delete_cookie(cname, path="/", domain=dom)

    class Principal:
        def __init__(
            self,
            row,
            csrf: str,
            *,
            effective_role: str | None = None,
            regions: tuple[str, ...] = (),
            store_codes: tuple[str, ...] = (),
            store_names: tuple[str, ...] = (),
            policy_regions_explicit: bool = False,
            region_scope_mode: bool = True,
            apps: tuple[str, ...] = (),
            global_admin_override: bool | None = None,
        ):
            raw_role = _norm_role(row["role"])
            self.id = row["id"]
            self.username = row["username"]
            self.global_role = raw_role
            self.role = _norm_role(effective_role or raw_role)
            self.display_name = row["display_name"] or row["username"]
            self.auth_source = row["auth_source"]
            self.csrf = csrf
            self.supervisor_name = row["supervisor_name"] or ""
            keys = row.keys()
            ga_row = bool(row["global_admin"] if "global_admin" in keys else 0)
            self.global_admin = (
                bool(global_admin_override)
                if global_admin_override is not None
                else (self.role == "admin" and (row["auth_source"] == "local" or ga_row))
            )
            self.regions: tuple[str, ...] = tuple(regions or ())
            self.store_codes: tuple[str, ...] = tuple(
                str(c).strip().upper() for c in (store_codes or ()) if str(c).strip()
            )
            self.store_names: tuple[str, ...] = tuple(
                str(n).strip() for n in (store_names or ()) if str(n).strip()
            )
            self.policy_regions_explicit: bool = bool(policy_regions_explicit)
            self.region_scope_mode: bool = bool(region_scope_mode)
            self.apps: tuple[str, ...] = tuple(apps or ())
            self.full_detail = self.role in ("admin", "readonly_admin", "supervisor", "store")
            self.can_request = self.role in ("supervisor", "admin")
            self.can_view_admin = self.role in ("admin", "readonly_admin")
            self.preview_admin = ""
            if _MHeroSession is not None:
                self.session = _MHeroSession(
                    sub=str(self.id),
                    name=self.username,
                    display=self.display_name,
                    email="",
                    role=self.role,
                    exp=0.0,
                    via="session",
                    apps=self.apps,
                    ga=self.global_admin,
                    gr=(raw_role == "readonly_admin"),
                    global_role=raw_role,
                    regions=self.regions,
                    store_codes=self.store_codes,
                    store_names=self.store_names,
                )
            else:
                self.session = None

        @property
        def is_admin(self) -> bool:
            return self.role == "admin"

        @property
        def is_readonly_admin(self) -> bool:
            return self.role == "readonly_admin"

        @property
        def is_supervisor(self) -> bool:
            return self.role == "supervisor"

        @property
        def is_store(self) -> bool:
            return self.role == "store"

        @property
        def is_user(self) -> bool:
            return self.role == "user"

        @property
        def can_write(self) -> bool:
            return self.role in ("admin", "supervisor") and not self.preview_admin

        @property
        def can_write_global(self) -> bool:
            return self.role == "admin" and not self.preview_admin

        @property
        def can_view_config(self) -> bool:
            return self.role in ("admin", "readonly_admin")

        @property
        def can_view_details(self) -> bool:
            return self.role in ("admin", "readonly_admin", "supervisor", "store")

        def can_write_region(self, region: str | None, conn=None) -> bool:
            if self.preview_admin:
                return False
            if self.role == "admin":
                return True
            if self.role != "supervisor":
                return False
            norm = _norm_region_val(region)
            if not norm:
                return False
            if self.regions:
                return norm in {_norm_region_val(r) for r in self.regions if _norm_region_val(r)}
            if conn is not None and not self.policy_regions_explicit:
                sr = ex_mod.supervisor_stores(conn, self.username, self.supervisor_name or "")
                return norm in {_norm_region_val(r["region"]) for r in sr if r["region"]}
            return False

        def can_write_store(self, store_code_or_name: str | None, conn=None) -> bool:
            if self.preview_admin:
                return False
            if self.role == "admin":
                return True
            if self.role != "supervisor":
                return False
            raw = str(store_code_or_name or "").strip()
            if not raw:
                return False
            if conn is not None:
                scope = ex_mod.scope_for(conn, self)
                if scope is not None:
                    low = raw.casefold()
                    if low in scope["codes"] or low in scope["names"]:
                        return True
                    st_row = conn.execute(
                        "SELECT region FROM stores WHERE active=1 AND (lower(trim(code))=? OR lower(trim(name))=?) LIMIT 1",
                        (low, low),
                    ).fetchone()
                    if st_row and st_row["region"]:
                        return self.can_write_region(st_row["region"], conn=conn)
            if self.session is not None:
                return self.session.can_write_store(raw)
            return False

        def can_read_store(self, store_code: str | None, conn=None, *, host_header: str = "") -> bool:
            if self.role in ("admin", "readonly_admin", "supervisor"):
                return True
            if self.role != "store":
                return False
            raw = str(store_code or "").strip().upper()
            if not raw or not self.store_codes:
                return False
            allowed = set(self.store_codes)
            if raw in allowed:
                return True
            sg_detail = entity_links_mod.lookup_store_detail(raw, host_header=host_header)
            canon = str(sg_detail.get("code") or "").strip().upper()
            if canon and canon in allowed:
                return True
            if conn is not None:
                exp_codes, _ = stores_mod.expand_store_match_keys(conn, store=raw)
                if any(c.upper() in allowed for c in exp_codes):
                    return True
                for bound_code in allowed:
                    b_codes, _ = stores_mod.expand_store_match_keys(conn, store=bound_code)
                    if raw.casefold() in b_codes or (canon and canon.casefold() in b_codes):
                        return True
            if self.session is not None:
                return self.session.can_read_store(raw)
            return False

        def scope_badge(self) -> tuple[str, str]:
            if self.role == "supervisor":
                regs = [str(r).strip() for r in self.regions if str(r).strip()]
                if regs:
                    short = regs[0] if len(regs) == 1 else f"{regs[0]}等{len(regs)}区"
                    return short, "、".join(regs)
            if self.role == "store":
                names = [str(n).strip() for n in self.store_names if str(n).strip()]
                if names:
                    if len(names) == 1:
                        short = re.sub(r"^猛士汽车", "", names[0]).strip() or names[0]
                        return short, names[0]
                    return f"{len(names)}家门店", "、".join(names)
                if self.store_codes:
                    short = self.store_codes[0] if len(self.store_codes) == 1 else f"{len(self.store_codes)}家门店"
                    return short, "、".join(self.store_codes)
            return "", ""

    def _sso_payload_from_request(request: Request) -> tuple[dict[str, Any] | None, str, bool]:
        """校验跨系统共享 mh_sso Cookie；返回 (payload, raw_token, stale_or_revoked)。"""
        sso_tok = request.cookies.get(_sso_cookie_name()) or ""
        if not sso_tok:
            return None, "", False
        sso_sec = _sso_secret()
        if not sso_sec or _verify_sso_token is None:
            return None, "", False
        data = _verify_sso_token(sso_sec, sso_tok)
        if not data or not str(data.get("name") or "").strip():
            return None, "", True
        uname = str(data["name"]).strip()
        iat = float(data.get("iat") or 0)
        if iat < service.revoked_after(uname):
            return None, "", True
        return data, sso_tok, False

    def _sso_csrf_token(sso_secret: str, sso_token: str) -> str:
        return hmac.new(
            sso_secret.encode("utf-8"),
            ("reportdb_csrf:" + sso_token).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()[:32]

    def _provision_sso_payload(conn, data: dict[str, Any]):
        """将 mh_sso / ticket payload 映射并同步至 reportdb 本地 users 表（供豁免单外键引用）。"""
        uname = str(data.get("name") or "").strip()
        disp = str(data.get("dn") or uname).strip()
        role = _norm_role(data.get("role"))
        ga = bool(data.get("ga")) or role == "admin"
        full_detail = role in ("admin", "readonly_admin", "supervisor", "store")

        existing = service.get_user(conn, uname)
        if existing is not None:
            if existing["disabled"]:
                raise AccountDisabled("账号已被停用")
            if (
                existing["auth_source"] == "oidc"
                and existing["username"] == uname
                and (existing["display_name"] or "") == disp
                and _norm_role(existing["role"]) == role
                and int(existing["global_admin"] or 0) == int(ga)
                and int(existing["full_detail"] or 0) == int(full_detail)
            ):
                return existing
        ident = Identity(uname, disp, role, full_detail, "oidc", global_admin=ga)
        try:
            return service.provision_external(conn, ident)
        except AuthError as exc:
            if "停用" in str(exc):
                raise AccountDisabled(str(exc)) from exc
            raise HTTPException(exc.status if exc.status in (400, 401, 403) else 403, str(exc)) from exc

    def _build_live_principal(
        conn,
        row,
        csrf: str,
        *,
        token_apps: tuple[str, ...] | None = None,
        sso_payload: dict[str, Any] | None = None,
    ) -> Principal:
        raw_role = _norm_role(row["role"])
        uname = str(row["username"] or "").strip()
        disp = str(row["display_name"] or uname).strip()
        sup_name = str(row["supervisor_name"] or "").strip()
        keys = row.keys()
        ga = (raw_role == "admin") and (row["auth_source"] == "local" or bool(row["global_admin"] if "global_admin" in keys else 0))

        ov_path = os.getenv("MHERO_AUTH_ROLE_OVERRIDES_FILE", "").strip()
        pol_path = _mhero_policy.policy_path(os.environ, overrides_file=ov_path) if _mhero_policy is not None else ""
        has_pol = bool(pol_path and _mhero_policy is not None and _mhero_policy.policy_file_exists(pol_path))

        binding = (
            _mhero_policy.get_account_binding(uname, pol_path)
            if (has_pol and _mhero_policy is not None)
            else {"regions": [], "store_codes": [], "use_template_apps": True, "custom_apps": [], "global_role": ""}
        )
        # 策略文件里的 global_role 实时覆盖（黄页权限中心改角色免重登生效）
        pol_global_role = str(binding.get("global_role") or "").strip().lower()
        if pol_global_role in ("admin", "readonly_admin", "supervisor", "store", "user"):
            raw_role = pol_global_role
            ga = (raw_role == "admin")

        eff = raw_role
        if _mhero_roles is not None and ov_path:
            eff = _norm_role(_mhero_roles.effective_role(raw_role, uname, "report", global_admin=ga, path=ov_path))

        effective_apps: tuple[str, ...] = tuple(token_apps or ())
        if has_pol and _mhero_policy is not None:
            effective_apps = _mhero_policy.resolve_effective_apps(
                uname,
                raw_role,
                global_admin=ga,
                global_readonly_admin=(raw_role == "readonly_admin"),
                token_apps=effective_apps,
                path=pol_path,
            )
            if not ga and "report" not in effective_apps:
                raise NoAppAccess(disp)
        elif sso_payload is not None and os.getenv("MHERO_AUTH_REQUIRE_APP", "").strip().lower() in ("1", "true", "yes", "on"):
            if not ga and raw_role != "readonly_admin" and "report" not in effective_apps:
                raise NoAppAccess(disp)

        user_regions: tuple[str, ...] = ()
        policy_regions_explicit = False
        region_scope_mode = True
        user_store_codes: tuple[str, ...] = ()
        user_store_names: tuple[str, ...] = ()

        if eff == "supervisor":
            if binding["regions"]:
                user_regions = tuple(binding["regions"])
                policy_regions_explicit = True
                region_scope_mode = True
            else:
                found_regs: list[str] = []
                if _mhero_policy is not None:
                    found_regs = list(_mhero_policy.lookup_contacts_supervisor_regions(sup_name or disp, uname))
                if found_regs:
                    region_scope_mode = True
                else:
                    region_scope_mode = False
                    sr = ex_mod.supervisor_stores(conn, uname, sup_name)
                    seen_r: set[str] = set()
                    for r in sr:
                        nr = _norm_region_val(r["region"])
                        if nr and nr not in seen_r:
                            seen_r.add(nr)
                            found_regs.append(nr)
                user_regions = tuple(found_regs)
        elif eff == "store":
            if has_pol:
                codes = list(binding["store_codes"])
            else:
                codes = [
                    str(r[0]).strip().upper()
                    for r in conn.execute("SELECT store_code FROM user_stores WHERE user_id=? ORDER BY store_code", (row["id"],))
                    if str(r[0] or "").strip()
                ]
            user_store_codes = tuple(codes)
            if user_store_codes:
                names: list[str] = []
                db_names = {
                    str(r["code"]).strip().upper(): str(r["name"]).strip()
                    for r in conn.execute("SELECT code, name FROM stores")
                    if r["code"] and r["name"]
                }
                fallback_names = _mhero_policy.resolve_store_names(user_store_codes) if _mhero_policy is not None else user_store_codes
                for idx, c in enumerate(user_store_codes):
                    nm = db_names.get(c) or (fallback_names[idx] if idx < len(fallback_names) else c)
                    names.append(nm)
                user_store_names = tuple(names)

        return Principal(
            row,
            csrf,
            effective_role=eff,
            regions=user_regions,
            store_codes=user_store_codes,
            store_names=user_store_names,
            policy_regions_explicit=policy_regions_explicit,
            region_scope_mode=region_scope_mode,
            apps=effective_apps,
            global_admin_override=ga,
        )

    def client_ip(request: Request) -> str:
        h = request.headers
        return (h.get("cf-connecting-ip") or (h.get("x-forwarded-for") or "").split(",")[0].strip()
                or (request.client.host if request.client else "-"))

    def secure_cookie(request: Request) -> bool:
        return (os.getenv("REPORTDB_COOKIE_SECURE", "") == "1" or request.url.scheme == "https"
                or request.headers.get("x-forwarded-proto", "") == "https")

    _SAFE_WRITE_PATHS = {"/logout", "/account/password", "/admin/preview/exit"}

    _USER_SUMMARY_PREFIXES = ("/tables/", "/export/tables/", "/export/tables-view/", "/api/tables/", "/stores/")
    _USER_SUMMARY_EXACT = {
        "/",
        "/export/home.xlsx",
        "/api/snapshots",
        "/api/health",
        "/api/tables",
        "/api/stores",
        "/stores",
        "/export/stores.xlsx",
        "/reports/daily",
        "/reports/weekly",
        "/reports/weekly/demo",
        "/export/daily-history.xlsx",
        "/export/daily-report.xlsx",
        "/account/password",
        "/logout",
        "/admin/preview/exit",
    }

    def _user_summary_path(request: Request) -> bool:
        """用户（user）只看汇总：首页、各汇总表、门店汇总（不含单车明细与申请）、日报（不含明细版）、周报。"""
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path not in _SAFE_WRITE_PATHS:
            return False
        path = request.url.path
        if path == "/export/daily-report.xlsx" and request.query_params.get("detail") not in (None, "", "0"):
            return False
        return path in _USER_SUMMARY_EXACT or path.startswith(_USER_SUMMARY_PREFIXES)

    _STORE_ALLOWED_PREFIXES = (
        "/tables/",
        "/export/tables/",
        "/export/tables-view/",
        "/api/tables/",
        "/stores/",
        "/export/stores/",
        "/data/",
        "/api/data/",
        "/export/data/",
    )
    _STORE_ALLOWED_EXACT = {
        "/",
        "/export/home.xlsx",
        "/api/snapshots",
        "/api/health",
        "/api/tables",
        "/api/stores",
        "/stores",
        "/export/stores.xlsx",
        "/exemptions/mine",
        "/export/exemptions/mine.xlsx",
        "/reports/daily",
        "/reports/weekly",
        "/reports/weekly/demo",
        "/export/daily-history.xlsx",
        "/export/daily-report.xlsx",
        "/account/password",
        "/logout",
        "/admin/preview/exit",
    }

    def _store_allowed_path(request: Request) -> bool:
        """门店（store）严格按绑定门店行级隔离且全只读：允许汇总/本店明细/本店申请（只读），禁止申请提交、管理配置与通知管理。"""
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path not in _SAFE_WRITE_PATHS:
            return False
        path = request.url.path
        return path in _STORE_ALLOWED_EXACT or path.startswith(_STORE_ALLOWED_PREFIXES)

    def login_required(request: Request, conn=Depends(get_conn)) -> Principal:
        sso_data, sso_tok, sso_stale = _sso_payload_from_request(request)
        got = service.load_session(conn, request.cookies.get(service.SESSION_COOKIE))
        if sso_data is not None:
            if sso_data.get("npw") and request.url.path != "/logout":
                raise PasswordSetupRequired()
            row = _provision_sso_payload(conn, sso_data)
            if got is not None and got[0]["username"] == row["username"]:
                csrf_tok = got[1]
            else:
                csrf_tok = _sso_csrf_token(_sso_secret(), sso_tok)
            p = _build_live_principal(
                conn,
                row,
                csrf_tok,
                token_apps=tuple(sso_data.get("ap") or ()),
                sso_payload=sso_data,
            )
        else:
            if sso_stale:
                request.state.clear_stale_sso = True
                if got is not None and _is_feishu_otp():
                    service.destroy_session(conn, request.cookies.get(service.SESSION_COOKIE))
                    raise NotAuthenticated()
            if not got:
                raise NotAuthenticated()
            p = _build_live_principal(conn, *got)
        pv = request.cookies.get(PREVIEW_COOKIE)
        if pv and p.role == "admin" and pv.isdigit():
            t = conn.execute("SELECT * FROM users WHERE id=? AND role='supervisor' AND disabled=0", (int(pv),)).fetchone()
            if t:
                if request.method not in ("GET", "HEAD") and request.url.path not in ("/admin/preview/exit", "/logout"):
                    raise HTTPException(403, "预览模式只读：请先「退出预览」")
                q = _build_live_principal(conn, t, p.csrf)
                q.preview_admin = p.username
                p = q
        # 停用本地 /admin/users/* 写接口，GET /admin/users* 统一 302 跳转黄页权限中心
        if request.url.path == "/admin/users" or request.url.path.startswith("/admin/users/"):
            request.state.principal = p
            request.state.mhero_session = p.session
            return p
        # 全局写保护：只读管理员 / 门店 / 用户严禁写操作
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.url.path not in _SAFE_WRITE_PATHS:
            if p.role == "readonly_admin":
                raise HTTPException(403, "只读管理员只能查看，不能修改")
            if p.role == "store":
                raise HTTPException(403, "门店账号为只读权限，不能修改或提交")
            if p.role == "user":
                raise HTTPException(403, "当前账号为只读权限，不能修改或提交")
        if p.role == "user" and not _user_summary_path(request):
            raise HTTPException(403, "你的账号是「用户」，只能查看汇总报表，不能查看明细或配置")
        if p.role == "store" and not _store_allowed_path(request):
            raise HTTPException(403, "门店账号仅可查看已绑定门店的数据与申请，无权访问该页面")
        request.state.principal = p
        request.state.mhero_session = p.session
        return p

    def admin_required(p: Principal = Depends(login_required)) -> Principal:
        """写操作 / 审批 / 设置：本系统超级管理员（全局超级管理员，或黄页里给区域报表单独设为超级管理员）。"""
        if p.role != "admin" or p.preview_admin:
            raise HTTPException(403, "只读管理员只能查看，不能修改" if p.role == "readonly_admin" else "需要管理员权限")
        return p

    def admin_view_required(p: Principal = Depends(login_required)) -> Principal:
        """管理页的查看（审批列表、规则、备件设置及其导出）：超级管理员或只读管理员。"""
        if not p.can_view_admin:
            raise HTTPException(403, "需要管理员权限")
        return p

    def config_view_required(p: Principal = Depends(login_required)) -> Principal:
        """通知管理与收件人查看：仅超级管理员与只读管理员可见。"""
        if not p.can_view_config:
            raise HTTPException(403, "无权查看系统配置与通知管理")
        return p

    def account_admin_required(p: Principal = Depends(login_required)) -> Principal:
        """账号 / 权限管理：只有全局超级管理员（或本地应急管理员）。"""
        if not p.global_admin:
            raise HTTPException(403, "账号与权限管理只限全局超级管理员")
        return p

    def check_csrf(p: Principal, token: str) -> None:
        if not token or not hmac.compare_digest(token.encode(), p.csrf.encode()):
            raise HTTPException(403, "表单已过期或来源不合法，请刷新页面重试")

    @app.exception_handler(NotAuthenticated)
    def _unauth(request: Request, exc: NotAuthenticated):
        if request.url.path.startswith(("/api/", "/export/")):
            resp: Response = JSONResponse({"detail": "未登录"}, status_code=401)
        else:
            nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
            if _is_feishu_otp():
                resp = RedirectResponse(_hub_login_url(request, nxt), status_code=302)
            else:
                resp = RedirectResponse("/login?" + urlencode({"next": nxt}), status_code=303)
        if getattr(request.state, "clear_stale_sso", False):
            _clear_auth_cookies(request, resp)
        return resp

    @app.exception_handler(NoAppAccess)
    def _no_app_access(request: Request, exc: NoAppAccess):
        if request.url.path.startswith(("/api/", "/export/")):
            return JSONResponse({"detail": "当前账号未开通「区域报表」访问权限，请联系管理员在权限管理中心开通"}, status_code=403)
        return HTMLResponse(
            render_no_access(exc.display_name, "区域报表", _hub_base_url(request) + "/", "/auth/oidc/logout", ds_dir=_DS_DIR),
            status_code=403,
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(AccountDisabled)
    def _acct_disabled(request: Request, exc: AccountDisabled):
        if request.url.path.startswith(("/api/", "/export/")):
            resp: Response = JSONResponse({"detail": exc.message}, status_code=403)
        else:
            resp = HTMLResponse(
                render_no_access("", "区域报表", _hub_base_url(request) + "/", "/auth/oidc/logout", ds_dir=_DS_DIR),
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )
        _clear_auth_cookies(request, resp)
        return resp

    @app.exception_handler(PasswordSetupRequired)
    def _pwd_setup_required(request: Request, exc: PasswordSetupRequired):
        nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
        target = _hub_set_password_url(request, nxt)
        accept = (request.headers.get("accept") or "").lower()
        is_api = (
            request.url.path.startswith(("/api/", "/export/"))
            or ("application/json" in accept and "text/html" not in accept)
            or request.headers.get("x-requested-with", "").lower() == "xmlhttprequest"
        )
        if is_api:
            return JSONResponse(
                {"error": "password_setup_required", "message": "请先完成登录密码设置", "redirect": target},
                status_code=403,
            )
        return RedirectResponse(target, status_code=302)

    def safe_next(n: str | None) -> str:
        return n if n and n.startswith("/") and not n.startswith("//") and "\\" not in n else "/"

    def start_session(request: Request, conn, row, resp):
        token, _ = service.create_session(conn, row["id"], client_ip(request), request.headers.get("user-agent", ""))
        resp.set_cookie(service.SESSION_COOKIE, token, httponly=True, samesite="lax", secure=secure_cookie(request),
                        max_age=int(service.session_hours() * 3600), path="/")
        return resp

    def page(request, tpl, conn, user, status_code: int = 200, **kw):
        ctx = common(conn, request, None, user, need_snapshot=False, **kw)
        return _TPL.TemplateResponse(request, tpl, ctx, status_code=status_code)


    # ------------------------------------------------------------------ helpers
    def snapshots(conn) -> list[dict]:
        return [dict(r) for r in conn.execute("SELECT * FROM snapshots ORDER BY snapshot_date DESC")]

    def pick_date(conn, date: str | None) -> str:
        snaps = [s["snapshot_date"] for s in snapshots(conn)]
        if not snaps:
            raise HTTPException(404, "还没有任何快照，请先运行 python -m reportdb.ingest")
        if date:
            if date not in snaps:
                raise HTTPException(404, f"没有 {date} 的快照")
            picked = date
        else:
            picked = snaps[0]
        stores_mod.ensure_snapshot_mapped(conn, picked, recompute_results=True)
        return picked

    def load_sheet(conn, date: str, slug: str, mode: str | None) -> tuple[Sheet, str, str]:
        mode = mode or config.region_mode()
        row = conn.execute("SELECT payload, computed_at FROM report_results WHERE snapshot_date=? AND table_key=? "
                           "AND region_mode=?", (date, slug, mode)).fetchone()
        if row:
            try:
                return Sheet.from_dict(json.loads(row["payload"])), row["computed_at"], mode
            except KeyError:  # 旧版本落库的结果缺字段：现算
                pass
        sheets = calc.compute(conn, date, mode)  # 该口径尚未落库：现算（毫秒级）
        return sheets[slug], datetime.now().strftime("%Y-%m-%d %H:%M:%S"), mode

    def common(conn, request: Request, date: str | None, user=None, **kw) -> dict:
        ctx = _common(conn, request, date, user, **kw)
        flips = ex_mod.flipped_counts(conn, ctx["date"]) if ctx["date"] else {}
        ctx["exempt_total"] = sum(v["rows"] for v in flips.values())
        ctx["pending_exemptions"] = ex_mod.pending_count(conn) if user and user.role == "admin" else 0
        ctx["can_request_nav"] = bool(user and user.can_request)
        return ctx

    def _sso_account_url() -> str:
        return (os.getenv("REPORTDB_SSO_ACCOUNT_URL") or os.getenv("SSO_ACCOUNT_URL")
                or (os.getenv("REPORTDB_OIDC_ISSUER", "").rstrip("/") or "https://sso-m-hero.41box.com") + "/account").strip()

    def _common(conn, request: Request, date: str | None, user=None, *, need_snapshot: bool = True, **extra) -> dict:
        snaps = snapshots(conn)
        if need_snapshot or snaps:
            cur = pick_date(conn, date)
            info = next(s for s in snaps if s["snapshot_date"] == cur)
        else:
            cur, info = "", {}
        name_map = recip_mod.build_name_lookup(conn=conn)

        def _person_name(raw: Any, username: str = "") -> str:
            return recip_mod.resolve_person_name(raw, username=username, name_map=name_map)

        def _sanitize_detail(text: Any) -> str:
            return mask_sensitive_text(recip_mod.sanitize_phones_in_text(text, name_map))

        is_global_admin = bool(user and getattr(user, "global_admin", False))
        role_val = getattr(user, "role", "") if user else ""
        role_label = {
            "admin": "超级管理员" if is_global_admin else "本系统超级管理员",
            "readonly_admin": "只读管理员",
            "supervisor": "督导",
            "store": "门店",
            "user": "用户",
        }.get(role_val, "用户")
        scope_short, scope_title = user.scope_badge() if user and hasattr(user, "scope_badge") else ("", "")

        return {
            "request": request, "date": cur, "snaps": snaps, "snap": info, "user": user,
            "csrf": getattr(user, "csrf", ""),
            "is_admin": bool(user and user.role == "admin" and not getattr(user, "preview_admin", "")),
            "is_readonly_admin": bool(user and user.role == "readonly_admin"),
            "is_supervisor": bool(user and user.role == "supervisor"),
            "is_store": bool(user and user.role == "store"),
            "is_user": bool(user and user.role == "user"),
            "can_view_admin": bool(user and getattr(user, "can_view_admin", False)),
            "can_view_config": bool(user and getattr(user, "can_view_config", False)),
            "is_global_admin": is_global_admin,
            "summary_only": bool(user and user.role == "user"),
            "store_unbound": bool(user and user.role == "store" and not getattr(user, "store_codes", ())),
            "role_label": role_label,
            "scope_badge_short": scope_short,
            "scope_badge_title": scope_title,
            "hub_accounts_url": _hub_accounts_url(request),
            "stores_synced_at": get_meta(conn, "stores_directory_synced_at") or get_meta(conn, "stores_synced_at"),
            "can_change_password": (False if _is_feishu_otp() else bool(user and backend.manages_users and user.auth_source == "local")),
            # 飞书验证码模式下「账号设置」统一指向黄页 /account；Casdoor OIDC 模式下指向 IdP /account
            "account_url": ((_hub_base_url(request) + "/account") if (user and _is_feishu_otp()) else (_sso_account_url() if user and not backend.manages_users else "")),
            "mode": config.region_mode(), "table_titles": TABLE_TITLES, "datasets": DATASETS,
            "person_name": _person_name,
            "is_phone": recip_mod.is_mobile_phone,
            "sanitize_detail": _sanitize_detail,
            **entity_links_mod.build_template_helpers(request, enabled=bool(user), conn=conn, date=cur),
            **extra,
        }

    def _store_scope(conn, user: Principal) -> dict[str, Any] | None:
        """门店（store）角色的行级隔离上下文；非 store 角色返回 None。"""
        if not user or not user.is_store:
            return None
        raw_codes = {str(c).strip().upper() for c in (user.store_codes or ()) if str(c).strip()}
        if not raw_codes:
            return {
                "unbound": True,
                "raw_codes": set(),
                "codes": set(),
                "names": set(),
                "display_names": [],
                "regions": [],
            }
        codes_l: set[str] = {c.casefold() for c in raw_codes}
        names_l: set[str] = {n.casefold() for n in (user.store_names or ()) if n}
        display_names: list[str] = []
        regions_found: list[str] = []
        seen_dn: set[str] = set()
        seen_rg: set[str] = set()
        for c in sorted(raw_codes):
            ec, en = stores_mod.expand_store_match_keys(conn, store=c)
            codes_l.update(ec)
            names_l.update(en)
            row = conn.execute(
                "SELECT code, name, region FROM stores WHERE upper(trim(code))=? LIMIT 1",
                (c,),
            ).fetchone()
            if row:
                if row["code"]:
                    codes_l.add(str(row["code"]).strip().casefold())
                    raw_codes.add(str(row["code"]).strip().upper())
                if row["name"]:
                    nm = str(row["name"]).strip()
                    names_l.add(nm.casefold())
                    if nm not in seen_dn:
                        seen_dn.add(nm)
                        display_names.append(nm)
                if row["region"]:
                    rg = str(row["region"]).strip()
                    if rg not in seen_rg:
                        seen_rg.add(rg)
                        regions_found.append(rg)
        for nm in user.store_names or ():
            if nm and nm not in seen_dn:
                seen_dn.add(nm)
                display_names.append(nm)
        return {
            "unbound": False,
            "raw_codes": raw_codes,
            "codes": codes_l,
            "names": names_l,
            "display_names": sorted(display_names),
            "regions": sorted(regions_found),
        }

    def _matches_store_scope(st: dict[str, Any], st_scope: dict[str, Any] | None) -> bool:
        if st_scope is None:
            return True
        if st_scope["unbound"]:
            return False
        sc = str(st.get("code") or "").strip().casefold()
        sn = str(st.get("name") or "").strip().casefold()
        return bool((sc and sc in st_scope["codes"]) or (sn and sn in st_scope["names"]))

    _HOME_TO_IND = {
        "task": "task",
        "first": "first_service",
        "second": "second_service",
        "new": "new_policy",
        "renewal": "renewal",
    }

    def _store_home_table(conn, date: str, st_scope: dict[str, Any], sort: str = "") -> dict:
        """门店（store）角色的首页与总表：严格仅展示已绑定门店行，不含全国或其他门店。"""
        cols = []
        for k in HOME_ORDER:
            if k == "spare":
                cols.append({"key": "spare", "title": "常备件备库率", "sub": "/".join(reversed(HOME_SUB["spare"])), "rate_h": "备库率"})
            else:
                ind_k = _HOME_TO_IND[k]
                cols.append({
                    "key": k,
                    "title": ex_mod.INDICATORS[ind_k].title,
                    "sub": "/".join(reversed(HOME_SUB[k])),
                    "rate_h": ex_mod.INDICATORS[ind_k].title,
                })
        sort = sort if sort in HOME_ORDER else HOME_ORDER[0]
        sort_title = ("常备件备库率" if sort == "spare" else ex_mod.INDICATORS[_HOME_TO_IND[sort]].title) + "名次"
        if st_scope["unbound"]:
            return {"cols": cols, "rows": [], "sort": sort, "sort_title": sort_title, "entity_label": "门店"}
        data = _store_view(conn, date)
        bound = [_fmt_store(s) for s in data["stores"] if _matches_store_scope(s, st_scope)]
        rows = []
        for idx, s in enumerate(bound, 1):
            cells = []
            for k in HOME_ORDER:
                if k == "spare":
                    sp = s["spare"]
                    cells.append({
                        "v": sp["rate_t"],
                        "raw": sp["rate"],
                        "hit": 1 if sp["ok"] else (0 if sp["rate"] is not None else None),
                        "den": 1 if sp["rate"] is not None else None,
                        "rank": sp["rank"],
                        "tone": "",
                    })
                else:
                    c = s["ind"][_HOME_TO_IND[k]]
                    cells.append({
                        "v": c["rate_t"],
                        "raw": c["rate"],
                        "hit": c["num"],
                        "den": c["den"],
                        "rank": c["rank"],
                        "tone": "",
                    })
            rows.append({"label": s["name"], "total": False, "pos": idx, "cells": cells})
        return {"cols": cols, "rows": rows, "sort": sort, "sort_title": sort_title, "entity_label": "门店"}

    def _filter_sheet_for_store(conn, date: str, sheet: Sheet, st_scope: dict[str, Any]) -> Sheet:
        """门店角色查看 /tables/* /api/tables/* /export/tables/* 时，严格过滤为绑定门店数据（无全国及其他门店）。"""
        if sheet.slug == "spare-parts":
            m = dict(sheet.matrix or {})
            if st_scope["unbound"]:
                m["rows"] = []
            else:
                m["rows"] = [r for r in m.get("rows", []) if _matches_store_scope(r, st_scope)]
            return Sheet(sheet.slug, sheet.name, [], sheet.extra_cells, sheet.extra_fmts, m)
        if sheet.slug == "direct-stores":
            new_blocks = []
            for b in sheet.blocks:
                kept = [] if st_scope["unbound"] else [
                    r for r in b.rows if str(r[0] or "").strip().casefold() in st_scope["names"]
                ]
                new_blocks.append(replace(b, rows=kept, total=None))
            return Sheet(sheet.slug, sheet.name, new_blocks, sheet.extra_cells, sheet.extra_fmts, sheet.matrix)
        # summary / region-ranking：用绑定门店自身指标替代全国区域块，防止泄露其他门店或全国汇总
        data = _store_view(conn, date) if not st_scope["unbound"] else {"stores": []}
        bound = [_fmt_store(s) for s in data["stores"] if _matches_store_scope(s, st_scope)]
        new_blocks = []
        for b in sheet.blocks:
            key = b.key
            ind_k = _HOME_TO_IND.get(key, key)
            b_rows = []
            for st in bound:
                if key == "spare":
                    sp = st["spare"]
                    b_rows.append([st["name"], 1 if sp["rate"] is not None else 0, 1 if sp["ok"] else 0, sp["rate"], sp["rank"]])
                elif ind_k in st["ind"]:
                    c = st["ind"][ind_k]
                    col2 = (c["den"] - c["num"]) if ind_k == "task" else c["num"]
                    b_rows.append([st["name"], c["den"], col2, c["rate"], c["rank"]])
            headers = list(b.headers)
            if headers:
                headers[0] = "门店"
            new_blocks.append(replace(b, headers=headers, rows=b_rows, total=None))
        return Sheet(sheet.slug, sheet.name, new_blocks, sheet.extra_cells, sheet.extra_fmts, sheet.matrix)

    def _filter_weekly_for_store(model: dict[str, Any], st_scope: dict[str, Any]) -> dict[str, Any]:
        """门店角色周报视图：仅保留绑定门店所属区域或空态，移除全国及其他区域数据。"""
        allowed_regs = {_norm_region_val(r) for r in (st_scope.get("regions") or ())} if not st_scope["unbound"] else set()

        def _keep_reg(reg: Any) -> bool:
            return bool(allowed_regs and _norm_region_val(reg) in allowed_regs)

        m = json.loads(json.dumps(model, ensure_ascii=False))
        op = m.get("operation") or {}
        if isinstance(op.get("months"), dict) and isinstance(op["months"].get("rows"), list):
            op["months"]["rows"] = [r for r in op["months"]["rows"] if _keep_reg(r.get("region"))]
        if isinstance(op.get("quarter"), dict) and isinstance(op["quarter"].get("rows"), list):
            op["quarter"]["rows"] = [r for r in op["quarter"]["rows"] if _keep_reg(r.get("region"))]
        ind = m.get("indicators") or {}
        if isinstance(ind.get("metrics"), list):
            for metric in ind["metrics"]:
                if isinstance(metric.get("cells"), list):
                    metric["cells"] = [c for c in metric["cells"] if _keep_reg(c.get("region"))]
            if not any(metric.get("cells") for metric in ind["metrics"]):
                ind["status"] = "empty"
        if isinstance(m.get("commentary"), dict):
            m["commentary"] = {k: v for k, v in m["commentary"].items() if _keep_reg(k)}
        return m

    HOME_ORDER = ["task", "first", "second", "new", "renewal", "spare"]   # 首页列顺序：招揽、首保、二保、新保、续保、备库率
    HOME_SUB = {"task": ("应招揽", "已招揽"), "first": ("应保", "实绩"), "second": ("应保", "实绩"), "new": ("新车交付", "已投保"),
                "renewal": ("到期", "已续保"), "spare": ("应备店", "达标店")}

    def home_table(sheet: Sheet, sort: str = "", region: str = "") -> dict:
        """首页「像 Excel 一样」的总表：行 = 全国 + 各区域（顺序同总表 sheet），列 = 各指标的率，分子/分母作副行，排名作角标。"""
        blocks = {b.key: b for b in sheet.blocks}
        keys = [k for k in HOME_ORDER if k in blocks]
        labels = [r[0] for r in blocks[keys[0]].rows]

        def cell(key, row, is_total):
            b = blocks[key]
            den, hit = row[1], row[2]
            if key == "task":   # 总表里该块第 3 列是「未招揽数」
                hit = (row[1] - row[2]) if row[1] is not None and row[2] is not None else None
            return {"v": fmt_value(row[3], b.fmts[3]), "raw": row[3], "hit": hit, "den": den, "rank": None if is_total else row[4]}

        cols = [{"key": k, "title": blocks[k].title, "sub": "/".join(reversed(HOME_SUB[k])), "rate_h": blocks[k].headers[3]} for k in keys]
        rows = [{"label": lab, "total": False, "cells": [cell(k, blocks[k].rows[i], False) for k in keys]} for i, lab in enumerate(labels)]
        sort = sort if sort in keys else keys[0]   # 默认按第一个指标（招揽）名次；不再有综合排名

        def key_of(r):
            return r["cells"][keys.index(sort)]["rank"]
        order = sorted(range(len(rows)), key=lambda i: (key_of(rows[i]) is None, key_of(rows[i]) if key_of(rows[i]) is not None else 0, i))  # 并列：保持原区域顺序
        rows = [rows[i] for i in order]
        prev, pos = None, 0
        for n, r in enumerate(rows, 1):   # 名次：并列同号（竞赛排名 1,2,2,4）
            kv = key_of(r)
            if kv is None:
                r["pos"] = None
            else:
                if kv != prev:
                    pos = n
                    prev = kv
                r["pos"] = pos
        if region:   # 区域筛选：只留该区域一行（名次仍是全部区域里的名次），全国合计行保留作对照
            rows = [r for r in rows if r["label"].casefold() == region.casefold()]
        rows.insert(0, {"label": "全国", "total": True, "pos": None, "cells": [cell(k, blocks[k].total, True) for k in keys]})
        # 相对高低（非考核目标）：每列区域里最高=绿、最低=橙；并列取全部
        for j, _ in enumerate(keys):
            vals = [r["cells"][j]["raw"] for r in rows[1:] if r["cells"][j]["raw"] is not None]
            if len(set(vals)) > 1 and not region:
                hi, lo = max(vals), min(vals)
                for r in rows[1:]:
                    v = r["cells"][j]["raw"]
                    r["cells"][j]["tone"] = "hi" if v == hi else ("lo" if v == lo else "")
        return {"cols": cols, "rows": rows, "sort": sort,
                "sort_title": blocks[sort].title + "名次"}


    def store_regions(conn) -> dict[str, str]:
        return {(r["name"] or "").casefold(): r["region"] for r in conn.execute("SELECT name,region FROM stores")}

    def stores_of(conn, region: str = "") -> list[str]:
        q = "SELECT name FROM stores WHERE active=1" + (" AND region=?" if region else "") + " ORDER BY name"
        return [r[0] for r in conn.execute(q, (region,) if region else ())]

    def regions(conn) -> list[str]:
        return [r["name"] for r in conn.execute("SELECT name FROM regions ORDER BY sort_order")]

    def render_blocks(sheet: Sheet, region: str, q: str, srmap: dict[str, str]) -> list[dict]:
        out = []
        level_region = sheet.slug in ("summary", "region-ranking")
        for b in sheet.blocks:
            rows = []
            src_rows = b.rows
            if sheet.slug in ("summary", "direct-stores") and b.rank_col is not None:   # 展示按名次 1..N（并列保持原顺序，名次为空排最后）；库里与计算层的顺序不变
                src_rows = sorted(b.rows, key=lambda r: (r[b.rank_col] is None, r[b.rank_col] if r[b.rank_col] is not None else 0))
            for row in src_rows:
                label = str(row[0] or "")
                if region:
                    reg = label if level_region else srmap.get(label.casefold(), "")
                    if reg.casefold() != region.casefold():
                        continue
                if q and q.casefold() not in label.casefold():
                    continue
                rows.append(row)

            def cellify(row, is_total=False):
                cells = []
                for j, v in enumerate(row):
                    fm = b.fmts[j] if j < len(b.fmts) else None
                    cls = ""
                    if isinstance(v, (int, float)) and not isinstance(v, bool):
                        cls = "num"
                    cells.append({"t": fmt_value(v, fm), "v": v if cls else (v or ""), "cls": cls})
                return cells

            out.append({
                "title": b.title, "headers": b.headers, "rank_col": b.rank_col,
                "rows": [cellify(r) for r in rows],
                "total": cellify(b.total, True) if (b.total is not None and not (region or q)) else None,
            })
        return out

    def dataset_query(conn, ds: Dataset, date: str, q: str, region: str, store: str, sort: str, desc: bool,
                      origin: str = "", scope=None, decision: str = "", in_scope_only: bool = False,
                      store_scope: dict[str, Any] | None = None) -> tuple[str, list]:
        where, args = ["snapshot_date=?"], [date]
        if in_scope_only and ds.has_region:
            where.append("in_scope=1")
        if store_scope is not None:
            if store_scope["unbound"] or (not store_scope["codes"] and not store_scope["names"]):
                where.append("0")
            elif ds.key == "stock":
                sparts_s: list[str] = []
                if store_scope["codes"]:
                    sparts_s.append(f"(trim(COALESCE(store_code,''))<>'' AND lower(trim(store_code)) IN ({','.join('?' * len(store_scope['codes']))}))")
                    args.extend(sorted(store_scope["codes"]))
                if store_scope["names"]:
                    sparts_s.append(f"lower(trim(COALESCE(store_name,''))) IN ({','.join('?' * len(store_scope['names']))})")
                    args.extend(sorted(store_scope["names"]))
                where.append("(" + " OR ".join(sparts_s) + ")" if sparts_s else "0")
            else:
                sparts_s = []
                if ds.store_code_col and store_scope["codes"]:
                    sparts_s.append(f"lower(trim(COALESCE({ds.store_code_col},''))) IN ({','.join('?' * len(store_scope['codes']))})")
                    args.extend(sorted(store_scope["codes"]))
                if ds.store_name_col and store_scope["names"]:
                    sparts_s.append(f"lower(trim(COALESCE({ds.store_name_col},''))) IN ({','.join('?' * len(store_scope['names']))})")
                    args.extend(sorted(store_scope["names"]))
                where.append("(" + " OR ".join(sparts_s) + ")" if sparts_s else "0")
        ind = next((i for i in ex_mod.INDICATORS.values() if i.ds_key == ds.key), None)
        if decision and ind:   # done 已完成 / todo 未完成 / exempt 已修正 / excluded 已剔除
            clause = ex_mod.completion_where(ind, decision)
            if clause:
                where.append(clause[0])
                args.extend(clause[1])
            elif decision == "exempt":
                where.append(f"upper(trim(vin)) IN ({ex_mod.active_vin_sql(ind.key)})")
                args += [ind.key, date, date]
            elif decision == "excluded":
                xs, xa = excl_mod.excluded_expr(conn, ind.table, date)
                where.append(xs)
                args += xa
        sw, sa = ex_mod.scope_where(ds, scope)   # 督导只看自己负责的门店
        if sw:
            where.append(sw)
            args += sa
        if q:
            esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where.append("(" + " OR ".join(f"{c} LIKE ? ESCAPE '\\'" for c in ds.search_cols) + ")")
            args += [f"%{esc}%"] * len(ds.search_cols)
        if region and ds.has_region:
            where.append("region=?")
            args.append(region)
        elif region and ds.key == "stock":
            r_codes, r_names = stores_mod.expand_store_match_keys(conn, region=region)
            sparts: list[str] = []
            if r_codes:
                sparts.append(f"(trim(COALESCE(store_code,''))<>'' AND lower(trim(store_code)) IN ({','.join('?' * len(r_codes))}))")
                args.extend(sorted(r_codes))
            if r_names:
                sparts.append(f"(trim(COALESCE(store_code,''))='' AND lower(trim(COALESCE(store_name,''))) IN ({','.join('?' * len(r_names))}))")
                args.extend(sorted(r_names))
            where.append("(" + " OR ".join(sparts) + ")" if sparts else "0")
        elif region and ds.store_name_col:   # 没有 region 列、也没有门店编码的数据集：按门店简称
            _, r_names = stores_mod.expand_store_match_keys(conn, region=region)
            if r_names:
                where.append(f"lower(trim(COALESCE({ds.store_name_col},''))) IN ({','.join('?' * len(r_names))})")
                args.extend(sorted(r_names))
            else:
                where.append("0")
        if store and ds.key == "stock":
            s_codes, s_names = stores_mod.expand_store_match_keys(conn, store=store)
            sparts = [f"{ds.store_name_col}=?", "lower(trim(COALESCE(store_code,'')))=lower(trim(?))"]
            args.extend([store, store])
            if s_codes:
                sparts.append(f"(trim(COALESCE(store_code,''))<>'' AND lower(trim(store_code)) IN ({','.join('?' * len(s_codes))}))")
                args.extend(sorted(s_codes))
            if s_names:
                sparts.append(f"(trim(COALESCE(store_code,''))='' AND lower(trim(COALESCE(store_name,''))) IN ({','.join('?' * len(s_names))}))")
                args.extend(sorted(s_names))
            where.append("(" + " OR ".join(sparts) + ")")
        elif store and ds.store_name_col:
            s_codes, s_names = stores_mod.expand_store_match_keys(conn, store=store)
            sparts = [f"{ds.store_name_col}=?"]
            args.append(store)
            if s_names:
                sparts.append(f"lower(trim(COALESCE({ds.store_name_col},''))) IN ({','.join('?' * len(s_names))})")
                args.extend(sorted(s_names))
            if ds.store_code_col and s_codes:
                sparts.append(f"lower(trim(COALESCE({ds.store_code_col},''))) IN ({','.join('?' * len(s_codes))})")
                args.extend(sorted(s_codes))
            where.append("(" + " OR ".join(sparts) + ")")
        if origin and ds.key == "renewal":
            where.append("origin=?")
            args.append(origin)
        cols = ["row_no"] + [c for c, _ in ds.columns] + (["store_code"] if ds.key == "stock" else []) + (
            ["region"] if ds.has_region else []) + (["origin"] if ds.key == "renewal" else []) + (
            ["part_key"] if False else [])
        order = sort if sort in cols else "row_no"
        sql_from = f" FROM {ds.table} WHERE " + " AND ".join(where)
        return sql_from + f" ORDER BY {order} {'DESC' if desc else 'ASC'}, row_no", args

    def labels_for(ds: Dataset) -> list[tuple[str, str]]:
        cols = list(ds.columns)
        if ds.key == "stock":
            cols.insert(2, ("store_code", "门店编码"))
        if ds.has_region:
            cols.append(("region", "归属区域"))
        if ds.key == "renewal":
            cols.append(("origin", "来源"))
        return cols

    # ------------------------------------------------------------------ 页面
    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, date: str | None = None, sort: str = "", region: str = "", conn=Depends(get_conn), user=Depends(login_required)):
        ctx = common(conn, request, date, user)
        st_scope = _store_scope(conn, user)
        sheet, computed_at, _ = load_sheet(conn, ctx["date"], "summary", None)
        if st_scope is not None:
            home = _store_home_table(conn, ctx["date"], st_scope, sort)
            reg_opts = st_scope["regions"]
            quality = {}
            counts = {}
            for d in DATASETS:
                sf, sa = dataset_query(conn, d, ctx["date"], "", "", "", "row_no", False, store_scope=st_scope)
                counts[d.key] = conn.execute("SELECT COUNT(*)" + sf.split(" ORDER BY")[0], sa).fetchone()[0]
        else:
            home = home_table(sheet, sort, region)
            reg_opts = regions(conn)
            quality = quality_report(conn, ctx["date"]) if not user.is_user else {}
            counts = json.loads(ctx["snap"]["row_counts"] or "{}")
        kpis = []
        return _TPL.TemplateResponse(request, "index.html", {**ctx, "region": region, "regions": reg_opts, "kpis": kpis, "spare_threshold": float(get_meta(conn, "spare_threshold", "0.8") or 0.8), "home": home, "indicator_cn": ex_mod.INDICATORS, "computed_at": computed_at,
                                                             "quality": quality, "authorized": user.full_detail,
                                                             "rule_ds_titles": {d.key: d.title for d in DATASETS},
                                                             "rule_col_labels": {d.key: dict(d.columns) for d in DATASETS},
                                                             "counts": counts})

    @app.get("/tables/{slug}", response_class=HTMLResponse)
    def table_page(slug: str, request: Request, date: str | None = None, region: str = "", q: str = "",
                   mode: str | None = None, sort: str = "", conn=Depends(get_conn), user=Depends(login_required)):
        if slug in LEGACY_PAGES:
            qs = request.url.query
            return RedirectResponse(f"/tables/{LEGACY_PAGES[slug]}" + (f"?{qs}" if qs else ""), status_code=307)
        if slug not in TABLE_TITLES:
            raise HTTPException(404, "没有这张表")
        ctx = common(conn, request, date, user)
        st_scope = _store_scope(conn, user)
        sheet, computed_at, mode = load_sheet(conn, ctx["date"], CALC_SLUG.get(slug, slug), mode)
        if st_scope is not None:
            sheet = _filter_sheet_for_store(conn, ctx["date"], sheet, st_scope)
            reg_opts = st_scope["regions"]
        else:
            reg_opts = regions(conn)
        if slug == "summary":
            home_data = _store_home_table(conn, ctx["date"], st_scope, sort) if st_scope is not None else home_table(sheet, sort, region)
            return _TPL.TemplateResponse(request, "summary.html", {**ctx, "slug": slug, "title": TABLE_TITLES[slug][0],
                                         "desc": TABLE_TITLES[slug][1], "computed_at": computed_at, "home": home_data,
                                         "region": region, "regions": reg_opts, "base_url": "/tables/summary", "region_mode": mode,
                                         "spare_threshold": float(get_meta(conn, "spare_threshold", "0.8") or 0.8),
                                         "export_url": f"/export/tables/summary.xlsx?date={ctx['date']}"})
        base = {"slug": slug, "title": TABLE_TITLES[slug][0], "desc": TABLE_TITLES[slug][1], "region": region, "q": q,
                "regions": reg_opts, "computed_at": computed_at, "region_mode": mode,
                "export_url": f"/export/tables-view/{slug}.xlsx?" + urlencode({k: v for k, v in {"date": ctx["date"], "region": region, "q": q}.items() if v})}
        if slug == "spare-parts":
            m = sheet.matrix or {}
            rows = [r for r in m.get("rows", [])
                    if (not region or (r["region"] or "").casefold() == region.casefold())
                    and (not q or q.casefold() in (r["name"] or "").casefold() or q.casefold() in (r["code"] or "").casefold())]
            cells = []
            for r in rows:
                cells.append({**r, "rate_t": fmt_value(r["rate"], "0%"), "ok": r["rate"] is not None and r["rate"] >= m["threshold"]})
            return _TPL.TemplateResponse(request, "spare.html", {**ctx, **base, "m": m, "rows": cells})
        blocks = render_blocks(sheet, "" if st_scope is not None else region, q, store_regions(conn))
        return _TPL.TemplateResponse(request, "table.html", {**ctx, **base, "blocks": blocks})

    def _store_view(conn, date: str) -> dict:
        data = si_mod.compute(conn, date)
        return data

    def _fmt_store(st: dict) -> dict:
        for k in si_mod.ORDER:
            c = st["ind"][k]
            c["rate_t"] = fmt_value(c["rate"], PCT1_FMT)
            c["ex_total"] = c["ex_rule"] + c["ex_noregion"] + c["ex_vin"]
        st["spare"]["rate_t"] = fmt_value(st["spare"]["rate"], PCT1_FMT)
        return st

    @app.get("/stores", response_class=HTMLResponse)
    def stores_page(request: Request, date: str | None = None, region: str = "", q: str = "", sort: str = "region",
                    conn=Depends(get_conn), user=Depends(login_required)):
        ctx = common(conn, request, date, user)
        st_scope = _store_scope(conn, user)
        data = _store_view(conn, ctx["date"])
        pool = [s for s in data["stores"] if _matches_store_scope(s, st_scope)] if st_scope is not None else data["stores"]
        rows = [_fmt_store(s) for s in pool
                if (not region or (s["region"] or "").casefold() == region.casefold())
                and (not q or q.casefold() in (s["name"] or "").casefold() or q.casefold() in (s["code"] or "").casefold())]
        if sort in si_mod.ORDER:
            rows.sort(key=lambda s: (s["ind"][sort]["rank"] is None, s["ind"][sort]["rank"] or 0, s["name"] or ""))
        elif sort == "spare":
            rows.sort(key=lambda s: (s["spare"]["rank"] is None, s["spare"]["rank"] or 0, s["name"] or ""))
        return _TPL.TemplateResponse(request, "stores.html", {
            **ctx, "rows": rows, "region": region, "q": q, "sort": sort,
            "regions": st_scope["regions"] if st_scope is not None else regions(conn),
            "heads": si_mod.HEADS, "order": si_mod.ORDER,
            "titles": {k: i.title for k, i in ex_mod.INDICATORS.items()}, "threshold": data["threshold"],
            "n_all": len(pool)})

    @app.get("/stores/{code}", response_class=HTMLResponse)
    def store_detail(code: str, request: Request, date: str | None = None, conn=Depends(get_conn), user=Depends(login_required)):
        ctx = common(conn, request, date, user, need_snapshot=False)
        host = entity_links_mod.host_header_from_request(request)
        raw_code = str(code or "").strip().upper()
        sg_detail = entity_links_mod.lookup_store_detail(raw_code, host_header=host)
        canon_code = str(sg_detail.get("code") or raw_code).strip().upper()

        if user.is_store and not user.can_read_store(raw_code, conn=conn, host_header=host):
            raise HTTPException(403, "门店账号仅可查看已绑定门店的数据")

        st = None
        if ctx["date"]:
            data = _store_view(conn, ctx["date"])
            st = next(
                (
                    s
                    for s in data["stores"]
                    if (s["code"] or "").strip().upper() in {canon_code, raw_code}
                ),
                None,
            )

        inds = []
        if st is not None:
            _fmt_store(st)
            st = dict(st)
            st["has_metrics"] = True
            st["store_type"] = str(sg_detail.get("store_type") or ("直营店" if st.get("direct") else "")).strip()
            st["store_func"] = str(sg_detail.get("store_func") or "").strip()
            st["status"] = str(sg_detail.get("status") or "active").strip()
            if not st.get("supervisor") and sg_detail.get("supervisor_name"):
                st["supervisor"] = str(sg_detail["supervisor_name"]).strip()
            for k in si_mod.ORDER:
                i = ex_mod.INDICATORS[k]
                c = st["ind"][k]
                inds.append({
                    "key": k,
                    "title": i.title,
                    "ds_key": i.ds_key,
                    "head": si_mod.HEADS[k],
                    "c": c,
                    "url": f"/data/{i.ds_key}?" + urlencode({"date": ctx["date"], "store": st["name"]}),
                })
        else:
            db_row = conn.execute(
                "SELECT code,name,region,direct_order,supervisor,active FROM stores WHERE upper(trim(code)) IN (?,?) LIMIT 1",
                (canon_code, raw_code),
            ).fetchone()
            eff_code = str((db_row["code"] if db_row else "") or canon_code or raw_code).strip().upper()
            eff_name = str(sg_detail.get("name") or (db_row["name"] if db_row else "") or eff_code).strip()
            eff_region = str(sg_detail.get("region") or (db_row["region"] if db_row else "") or "").strip()
            eff_sup = str(sg_detail.get("supervisor_name") or (db_row["supervisor"] if db_row else "") or "").strip()
            eff_type = str(sg_detail.get("store_type") or ("直营店" if (db_row and db_row["direct_order"]) else "")).strip()
            eff_func = str(sg_detail.get("store_func") or "").strip()
            eff_status = str(sg_detail.get("status") or ("retired" if (db_row and not db_row["active"]) else "")).strip()
            st = {
                "code": eff_code,
                "name": eff_name,
                "region": eff_region,
                "direct": bool(eff_type == "直营店" or (db_row and db_row["direct_order"])),
                "supervisor": eff_sup,
                "store_type": eff_type,
                "store_func": eff_func,
                "status": eff_status,
                "pending_exclude": 0,
                "has_metrics": False,
            }

        apps = []
        if not user.is_user:
            app_lookup_store = st["name"] if st["name"] != st["code"] else ""
            ex_rows = ex_mod.list_exemptions(conn, store=app_lookup_store, limit=200) if app_lookup_store else []
            if not ex_rows and st["code"]:
                ex_rows = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT * FROM exemptions WHERE upper(trim(COALESCE(store_code,'')))=? ORDER BY id DESC LIMIT 200",
                        (st["code"],),
                    )
                ]
            for r in ex_rows:
                if r["status"] in ("withdrawn",):
                    continue
                r = mask_exemption_row(r)
                r["vin_show"] = r["vin"]
                r["ind_cn"] = "整车（所有指标）" if r["indicator"] == ex_mod.EXCLUDE_ALL else ex_mod.INDICATORS[r["indicator"]].title
                apps.append(r)

        store_cross_links = entity_links_mod.build_store_cross_links(
            st["code"],
            current_system="report",
            host_header=host,
        )
        entity_ctx = entity_links_mod.build_template_helpers(
            request,
            vins=[a.get("vin_show") for a in apps],
            enabled=not user.is_user,
            conn=conn,
            date=ctx["date"],
        )
        return _TPL.TemplateResponse(request, "store_detail.html", {
            **ctx, **entity_ctx, "st": st, "inds": inds, "apps": apps,
            "store_cross_links": store_cross_links,
            "status_cn": ex_mod.STATUS_CN, "kind_cn": ex_mod.KIND_CN,
            "spare_url": "/tables/spare-parts?" + urlencode({"date": ctx["date"], "q": st["name"]}) if ctx["date"] else "/tables/spare-parts"})

    @app.get("/data/{key}", response_class=HTMLResponse)
    def data_page(key: str, request: Request, date: str | None = None, q: str = "", region: str = "", store: str = "",
                  origin: str = "", decision: str = "", scope_only: int = 0, page: int = 1, size: int = 50,
                  sort: str = "row_no", dir: str = "asc", conn=Depends(get_conn), user=Depends(login_required)):
        ds = BY_KEY.get(key)
        if not ds:
            raise HTTPException(404, "没有这个数据集")
        ctx = common(conn, request, date, user)
        st_scope = _store_scope(conn, user)
        authorized = user.full_detail
        size = max(10, min(size, 500))
        scope = ex_mod.scope_for(conn, user)   # 督导：只用于「能对哪些行申请」，不限制可见范围
        sql_from, args = dataset_query(conn, ds, ctx["date"], q, region, store, sort, dir == "desc", origin, None, decision, bool(scope_only), store_scope=st_scope)
        total = conn.execute("SELECT COUNT(*)" + sql_from.split(" ORDER BY")[0], args).fetchone()[0]
        pages = max(1, math.ceil(total / size))
        page = max(1, min(page, pages))
        cols = labels_for(ds)
        sel = ",".join(c for c, _ in cols)
        ind = next((i for i in ex_mod.INDICATORS.values() if i.ds_key == ds.key), None)
        flag_sql, flag_args = ex_mod.row_flag_select(conn, ind.key, ctx["date"]) if ind else ("0 AS _ex, 0 AS _xc, 0 AS _done", [])
        rows = [mask_row(ds, dict(r), True) for r in conn.execute(
            f"SELECT row_no,{sel},{flag_sql}" + sql_from + " LIMIT ? OFFSET ?", [*flag_args, *args, size, (page - 1) * size])]
        if scope is not None and ds.key != "stock":   # 标记哪些行属于本督导的门店（只有这些行能勾选申请）
            codes, names = scope["codes"], scope["names"]
            for r in rows:
                r["_mine"] = (str(r.get(ds.store_code_col) or "").casefold() in codes if ds.store_code_col else False) or \
                    str(r.get(ds.store_name_col) or "").casefold() in names
        else:
            for r in rows:
                r["_mine"] = not user.is_store and user.can_request
        st = ex_mod.status_map(conn, ind.key, [ex_mod.vin_key(r.get("vin")) for r in rows]) if ind else {}
        for r in rows:
            r["_req"] = st.get(ex_mod.vin_key(r.get("vin")))
        if st_scope is not None:
            stores_list = list(st_scope["display_names"])
            reg_opts = list(st_scope["regions"])
        else:
            reg_sql, reg_args = "", []
            if region and ds.has_region:   # 门店下拉随区域联动
                reg_sql, reg_args = (" AND region=?", [region])
            if ds.key == "stock":
                stores_list = stock_store_options(conn, ctx["date"], region)
            elif ds.store_name_col:
                resolver = stores_mod.build_store_resolver(conn)
                opts: set[str] = set()
                sc_sel = ds.store_code_col if ds.store_code_col else "NULL"
                for r_opt in conn.execute(
                    f"SELECT DISTINCT {sc_sel} AS c, {ds.store_name_col} AS n FROM {ds.table} "
                    f"WHERE snapshot_date=? AND {ds.store_name_col} IS NOT NULL{reg_sql}",
                    (ctx["date"], *reg_args),
                ):
                    if r_opt["n"]:
                        opts.add(r_opt["n"])
                    st_opt = resolver(r_opt["c"], r_opt["n"], allow_name_fallback=True)
                    if st_opt is not None and st_opt.get("name"):
                        opts.add(st_opt["name"])
                stores_list = sorted(opts)
            else:
                stores_list = []
            reg_opts = regions(conn)
        params = {"date": ctx["date"], "q": q, "region": region, "store": store, "origin": origin, "size": size,
                  "decision": decision, "scope_only": scope_only or ""}

        def qs(**over):
            d = {**params, "sort": sort, "dir": dir, **over}
            return urlencode({k: v for k, v in d.items() if v not in ("", None)})

        vin_cols = [c for c, l in cols if entity_links_mod.is_vin_col(c, l)]
        oid_cols = [c for c, l in cols if entity_links_mod.is_owner_id_col(c, l)]
        page_vins = [r.get(vc) for r in rows for vc in vin_cols if r.get(vc)]
        page_oids = [r.get(oc) for r in rows for oc in oid_cols if r.get(oc)]
        entity_ctx = entity_links_mod.build_template_helpers(
            request,
            vins=page_vins,
            owner_ids=page_oids,
            enabled=True,
            conn=conn,
            date=ctx["date"],
        )
        resp = _TPL.TemplateResponse(request, "data.html", {
            **ctx, **entity_ctx, "ds": ds, "cols": cols, "rows": rows, "total": total, "page": page, "pages": pages, "size": size,
            "has_owner_col": entity_links_mod.cols_have_owner_link_col(cols),
            "q": q, "region": region, "store": store, "origin": origin, "sort": sort, "dir": dir, "qs": qs,
            "my_rows": [mask_exemption_row(x) for x in ex_mod.list_exemptions(conn, requester=user.username, indicator=ind.key, region=region, store=store, limit=100)] if (ind and user.can_request) else [],
            "status_cn": ex_mod.STATUS_CN, "kind_cn": ex_mod.KIND_CN,
            "decision": decision, "scope_only": scope_only, "stores_list": stores_list, "filters_on": any([q, region, store, origin, decision, scope_only]),
            "regions": reg_opts, "authorized": authorized, "ind": ind, "can_request": bool(ind and user.can_request),
            "categories": ex_mod.CATEGORIES, "scoped": scope is not None, "scope_n": scope.get("store_count", len(scope["names"])) if scope is not None else None, "ex_note": ex_mod.EXEMPTION_NOTE, "EXPLAIN": ex_mod.EXPLAIN,
            "export_url": "/export/data/%s.xlsx?%s" % (ds.key, urlencode({k: v for k, v in params.items() if v not in ("", None)}))})
        return resp

    # ------------------------------------------------------------------ 导出
    @app.get("/export/tables/{slug}.xlsx")
    def export_table(slug: str, date: str | None = None, mode: str | None = None, conn=Depends(get_conn), user=Depends(login_required)):
        date = pick_date(conn, date)
        st_scope = _store_scope(conn, user)
        if slug == "all":
            raw_sheets = [replace(load_sheet(conn, date, s, mode)[0], name=EXPORT_NAMES[s]) for s in EXPORT_NAMES]
            sheets = [_filter_sheet_for_store(conn, date, sh, st_scope) for sh in raw_sheets] if st_scope is not None else raw_sheets
            name = f"区域各指标情况一览_{date}.xlsx"
        elif slug in TABLE_TITLES or slug in LEGACY_PAGES or slug in EXPORT_NAMES:
            slug = CALC_SLUG.get(LEGACY_PAGES.get(slug, slug), LEGACY_PAGES.get(slug, slug))
            sh = load_sheet(conn, date, slug, mode)[0]
            sheets = [_filter_sheet_for_store(conn, date, sh, st_scope)] if st_scope is not None else [sh]
            name = f"{EXPORT_NAMES[slug]}_{date}.xlsx"
        else:
            raise HTTPException(404)
        return Response(sheets_to_xlsx(sheets), media_type=XLSX_MIME,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @app.get("/export/data/{key}.xlsx")
    def export_data(key: str, request: Request, date: str | None = None, q: str = "", region: str = "", store: str = "",
                    origin: str = "", decision: str = "", scope_only: int = 0, conn=Depends(get_conn), user=Depends(login_required)):
        ds = BY_KEY.get(key)
        if not ds:
            raise HTTPException(404)
        date = pick_date(conn, date)
        st_scope = _store_scope(conn, user)
        sql_from, args = dataset_query(conn, ds, date, q, region, store, "row_no", False, origin, None, decision, bool(scope_only), store_scope=st_scope)
        cols = labels_for(ds)
        rows = (mask_row(ds, dict(r), True) for r in conn.execute(
            "SELECT " + ",".join(c for c, _ in cols) + sql_from + " LIMIT 200000", args))
        body = rows_to_xlsx(ds.title, [l for _, l in cols], ([r[c] for c, _ in cols] for r in rows))
        name = f"{ds.title}_{date}.xlsx"
        return Response(body, media_type=XLSX_MIME,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    # ------------------------------------------------------------------ API
    @app.get("/api/health")
    def health():
        return {"status": "ok"}  # 免登录，仅供探活，不含任何数据

    @app.get("/api/snapshots")
    def api_snapshots(conn=Depends(get_conn), user=Depends(login_required)):
        out = snapshots(conn)
        for s in out:
            s["row_counts"] = json.loads(s["row_counts"] or "{}")
            s["files"] = json.loads(s["files"] or "{}")
        return out

    @app.get("/api/tables")
    def api_tables(user=Depends(login_required)):
        return [{"slug": k, "title": v[0], "description": v[1], "url": f"/tables/{k}", "api": f"/api/tables/{k}"}
                for k, v in TABLE_TITLES.items()]

    @app.get("/api/tables/{slug}")
    def api_table(slug: str, date: str | None = None, mode: str | None = None, conn=Depends(get_conn), user=Depends(login_required)):
        slug = CALC_SLUG.get(slug, slug)
        if slug not in calc.SLUG_ORDER:   # 含旧键 region-ranking / direct-ranking
            raise HTTPException(404)
        date = pick_date(conn, date)
        st_scope = _store_scope(conn, user)
        sheet, computed_at, mode = load_sheet(conn, date, slug, mode)
        if st_scope is not None:
            sheet = _filter_sheet_for_store(conn, date, sheet, st_scope)
        d = sheet.to_dict()
        d.pop("cells", None)
        if d.get("matrix"):
            d["matrix"] = {**d["matrix"]}
        return {"snapshot_date": date, "computed_at": computed_at, "region_mode": mode, **d}

    @app.get("/api/stores")
    def api_stores(conn=Depends(get_conn), user=Depends(login_required)):
        st_scope = _store_scope(conn, user)
        all_rows = [dict(r) for r in conn.execute(
            "SELECT code,name,region,province,city,district,seq,direct_order,active,source,in_bitable,updated_at "
            "FROM stores ORDER BY seq")]
        if st_scope is not None:
            return [r for r in all_rows if _matches_store_scope(r, st_scope)]
        return all_rows

    @app.get("/api/quality")
    def api_quality(date: str | None = None, conn=Depends(get_conn), user=Depends(login_required)):
        return quality_report(conn, pick_date(conn, date))

    @app.get("/api/data/{key}")
    def api_data(key: str, request: Request, date: str | None = None, q: str = "", region: str = "", store: str = "",
                 origin: str = "", decision: str = "", scope_only: int = 0, page: int = 1, size: int = Query(50, ge=1, le=500),
                 sort: str = "row_no", dir: str = "asc", conn=Depends(get_conn), user=Depends(login_required)):
        ds = BY_KEY.get(key)
        if not ds:
            raise HTTPException(404)
        date = pick_date(conn, date)
        st_scope = _store_scope(conn, user)
        sql_from, args = dataset_query(conn, ds, date, q, region, store, sort, dir == "desc", origin, None, decision, bool(scope_only), store_scope=st_scope)
        total = conn.execute("SELECT COUNT(*)" + sql_from.split(" ORDER BY")[0], args).fetchone()[0]
        cols = labels_for(ds)
        page = max(1, page)
        rows = [mask_row(ds, dict(r), True) for r in conn.execute(
            "SELECT row_no," + ",".join(c for c, _ in cols) + sql_from + " LIMIT ? OFFSET ?", [*args, size, (page - 1) * size])]
        return {"snapshot_date": date, "total": total, "page": page, "size": size, "masked": False,
                "columns": [{"key": c, "label": l} for c, l in cols], "rows": rows}

    def quality_report(conn, date: str) -> dict:
        """被剔除的明细：门店不在门店表（多维表格，启用中）内的行，不计入任何指标（区域、直营店、全国）。"""
        out = {}
        for ds in DATASETS:
            if not ds.has_region:
                continue
            tot = conn.execute(f"SELECT COUNT(*) FROM {ds.table} WHERE snapshot_date=?", (date,)).fetchone()[0]
            ex = conn.execute(f"SELECT COUNT(*) FROM {ds.table} WHERE snapshot_date=? AND in_scope=0", (date,)).fetchone()[0]
            stores = [{"store": r[0], "rows": r[1]} for r in conn.execute(
                f"SELECT COALESCE({ds.store_name_col},'(空)'), COUNT(*) c FROM {ds.table} WHERE snapshot_date=? AND in_scope=0 "
                f"GROUP BY 1 ORDER BY c DESC LIMIT 50", (date,))]
            out[ds.key] = {"title": ds.title, "rows": tot, "excluded_rows": ex, "in_scope_rows": tot - ex,
                           "excluded_stores": stores}
        stock_tot = conn.execute(
            "SELECT COUNT(*) FROM (SELECT DISTINCT CASE WHEN trim(COALESCE(store_code,''))<>'' "
            "THEN 'c:'||lower(trim(store_code)) ELSE 'n:'||lower(trim(COALESCE(store_name,''))) END AS k "
            "FROM stock_items WHERE snapshot_date=?) WHERE k NOT IN ('c:','n:')", (date,)).fetchone()[0]
        resolver = stores_mod.build_store_resolver(conn)
        matched_codes: set[str] = set()
        for r_st in conn.execute(
            "SELECT DISTINCT store_code, store_name FROM stock_items WHERE snapshot_date=?",
            (date,),
        ):
            rc = str(r_st["store_code"] or "").strip()
            rn = str(r_st["store_name"] or "").strip()
            st_hit = resolver(rc, None, allow_name_fallback=False) if rc else resolver(None, rn, allow_name_fallback=True)
            if st_hit is not None and st_hit.get("code"):
                matched_codes.add(st_hit["code"])
        active_total = conn.execute("SELECT COUNT(*) FROM stores WHERE active=1").fetchone()[0]
        stock_hit = len(matched_codes)
        out["exemptions"] = ex_mod.flipped_counts(conn, date)
        out["exclusions"] = excl_mod.excluded_counts(conn, date)
        out["exclusion_rules"] = excl_mod.list_rules(conn)
        out["stock"] = {"title": "门店备件库存", "stores_in_stock": stock_tot, "stores_matched_to_store_table": stock_hit,
                        "active_stores_without_stock": max(0, active_total - stock_hit)}
        return out

    def _handle_sso_ticket(request: Request, conn, ticket: str) -> Response:
        """旧独立域名跨子域一次性 SSO ticket 回调：验签 -> 同步本地映射 -> 校验准入 -> 签发 reportdb_session 并回跳。"""
        sso_sec = _sso_secret()
        data = _verify_sso_ticket(sso_sec, ticket) if (sso_sec and _verify_sso_ticket is not None) else None
        if not data or not str(data.get("name") or "").strip():
            return HTMLResponse(
                "<meta name='viewport' content='width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover'>"
                "<meta charset=utf-8><p>登录凭证已过期或无效，请重新登录</p><p><a href='/login'>重新登录</a></p>",
                status_code=401,
            )
        uname = str(data["name"]).strip()
        if float(data.get("iat") or 0) < service.revoked_after(uname):
            return HTMLResponse(
                "<meta name='viewport' content='width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover'>"
                "<meta charset=utf-8><p>登录状态已失效，请重新登录</p><p><a href='/login'>重新登录</a></p>",
                status_code=401,
            )
        nxt = safe_next(str(data.get("next") or request.query_params.get("next") or "/"))
        if data.get("npw"):
            return RedirectResponse(_hub_set_password_url(request, nxt), status_code=302)
        row = _provision_sso_payload(conn, data)
        # 校验是否有权进入「区域报表」（无权时抛出 NoAppAccess 返回友好 403 页）
        _build_live_principal(
            conn,
            row,
            "ticket-check",
            token_apps=tuple(data.get("ap") or ()),
            sso_payload=data,
        )
        resp = RedirectResponse(nxt, status_code=303)
        resp.delete_cookie(STATE_COOKIE, path="/")
        return start_session(request, conn, row, resp)

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request, next: str = "/", conn=Depends(get_conn)):
        sso_data, _sso_tok, sso_stale = _sso_payload_from_request(request)
        if sso_data is not None:
            if sso_data.get("npw"):
                return RedirectResponse(_hub_set_password_url(request, safe_next(next)), status_code=302)
            row = _provision_sso_payload(conn, sso_data)
            _build_live_principal(conn, row, "login-check", token_apps=tuple(sso_data.get("ap") or ()), sso_payload=sso_data)
            return RedirectResponse(safe_next(next), status_code=303)
        if not (sso_stale and _is_feishu_otp()) and service.load_session(conn, request.cookies.get(service.SESSION_COOKIE)):
            return RedirectResponse(safe_next(next), status_code=303)
        if _is_feishu_otp():
            resp = RedirectResponse(_hub_login_url(request, safe_next(next)), status_code=302)
            if sso_stale:
                _clear_auth_cookies(request, resp)
            return resp
        if not backend.supports_password_login:
            r = backend.login_redirect(request, safe_next(next))
            if r:
                resp = RedirectResponse(r[0], status_code=303)
                for k, v in r[1].items():
                    resp.set_cookie(k, v, httponly=True, samesite="lax", secure=secure_cookie(request), max_age=600, path="/")
                return resp
        import secrets as _s
        lc = _s.token_urlsafe(24)
        resp = _TPL.TemplateResponse(request, "login.html", {"next": safe_next(next), "csrf": lc, "error": "",
                                                              "password_login": backend.supports_password_login})
        resp.set_cookie("reportdb_lcsrf", lc, httponly=True, samesite="strict", secure=secure_cookie(request), max_age=1800, path="/login")
        return resp

    @app.post("/login", response_class=HTMLResponse)
    def login_submit(request: Request, username: str = Form(""), password: str = Form(""), csrf: str = Form(""),
                     next: str = Form("/"), conn=Depends(get_conn)):
        cookie = request.cookies.get("reportdb_lcsrf", "")
        if not cookie or not hmac.compare_digest(cookie.encode(), csrf.encode()):
            raise HTTPException(403, "表单已过期，请刷新登录页重试")
        if _is_feishu_otp() or not backend.supports_password_login:
            raise HTTPException(400, "当前使用单点登录，不支持账号密码")
        try:
            ident = backend.authenticate_password(conn, username, password, client_ip(request))
        except AuthError as exc:
            import secrets as _s
            lc = _s.token_urlsafe(24)
            resp = _TPL.TemplateResponse(request, "login.html", {"next": safe_next(next), "csrf": lc, "error": str(exc),
                                                                  "username": username, "password_login": True},
                                         status_code=exc.status if exc.status in (401, 429) else 400)
            resp.set_cookie("reportdb_lcsrf", lc, httponly=True, samesite="strict", secure=secure_cookie(request), max_age=1800, path="/login")
            return resp
        row = service.get_user(conn, ident.username)
        resp = RedirectResponse(safe_next(next), status_code=303)
        resp.delete_cookie("reportdb_lcsrf", path="/login")
        return start_session(request, conn, row, resp)

    @app.get("/_auth/login")
    def unified_auth_login(request: Request, next: str = "/"):
        if _is_feishu_otp():
            return RedirectResponse(_hub_login_url(request, safe_next(next)), status_code=302)
        return RedirectResponse("/login?" + urlencode({"next": safe_next(next)}), status_code=303)

    @app.get("/_auth/callback")
    def unified_auth_callback(request: Request, conn=Depends(get_conn)):
        ticket = request.query_params.get("ticket", "")
        if ticket:
            return _handle_sso_ticket(request, conn, ticket)
        return RedirectResponse("/login", status_code=303)

    @app.get("/_auth/logout")
    def unified_auth_logout(request: Request, conn=Depends(get_conn)):
        service.destroy_session(conn, request.cookies.get(service.SESSION_COOKIE))
        target = _hub_logout_url(request) if _is_feishu_otp() else (backend.logout_redirect(request) or "/login")
        resp = RedirectResponse(target, status_code=303)
        _clear_auth_cookies(request, resp)
        return resp

    @app.get("/auth/oidc/login")
    def oidc_login(request: Request, next: str = "/"):
        if _is_feishu_otp():
            return RedirectResponse(_hub_login_url(request, safe_next(next)), status_code=302)
        r = backend.login_redirect(request, safe_next(next))
        if not r:
            raise HTTPException(404)
        resp = RedirectResponse(r[0], status_code=303)
        for k, v in r[1].items():
            resp.set_cookie(k, v, httponly=True, samesite="lax", secure=secure_cookie(request), max_age=600, path="/")
        return resp

    @app.get("/auth/oidc/logout")
    def oidc_logout_link(request: Request, conn=Depends(get_conn)):
        """403 友好页的「退出登录」：结束统一登录会话后回到登录页（不需要本系统会话）。"""
        service.destroy_session(conn, request.cookies.get(service.SESSION_COOKIE))
        target = _hub_logout_url(request) if _is_feishu_otp() else (backend.logout_redirect(request) or "/login")
        resp = RedirectResponse(target, status_code=303)
        _clear_auth_cookies(request, resp)
        return resp

    @app.get("/auth/oidc/callback")
    def oidc_callback(request: Request, conn=Depends(get_conn)):
        ticket = request.query_params.get("ticket", "")
        if ticket:
            return _handle_sso_ticket(request, conn, ticket)
        if not request.query_params.get("code") and not request.query_params.get("error") and not request.query_params.get("state"):
            return RedirectResponse("/login", status_code=303)      # back from the IdP logout
        try:
            ident, nxt = backend.complete_login(conn, request)
            row = service.provision_external(conn, ident)
        except AuthError as exc:
            if exc.status == 403:       # 账号已通过统一登录但没有开通本系统：友好页（返回黄页 / 退出登录），状态码仍为 403
                return HTMLResponse(render_no_access(exc.display_name, "区域报表", _hub_base_url(request) + "/",
                                                     "/auth/oidc/logout", ds_dir=_DS_DIR), status_code=403, headers={"Cache-Control": "no-store"})
            return HTMLResponse(f"<meta name='viewport' content='width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover'><meta charset=utf-8><p>登录失败：{str(exc)[:200]}</p><p><a href='/login'>重新登录</a></p>", status_code=401)
        resp = RedirectResponse(safe_next(nxt), status_code=303)
        resp.delete_cookie(STATE_COOKIE, path="/")
        return start_session(request, conn, row, resp)

    @app.post("/logout")
    def logout(request: Request, csrf: str = Form(""), conn=Depends(get_conn), p: Principal = Depends(login_required)):
        check_csrf(p, csrf)
        service.destroy_session(conn, request.cookies.get(service.SESSION_COOKIE))
        target = _hub_logout_url(request) if _is_feishu_otp() else (backend.logout_redirect(request) or "/login")
        resp = RedirectResponse(target, status_code=303)
        _clear_auth_cookies(request, resp)
        return resp

    # ---- 修改自己的密码
    @app.get("/account/password", response_class=HTMLResponse)
    def account_page(request: Request, msg: str = "", err: str = "", conn=Depends(get_conn), user=Depends(login_required)):
        if _is_feishu_otp():
            return RedirectResponse(_hub_base_url(request) + "/account", status_code=302)
        return page(request, "account.html", conn, user, msg=msg, err=err, can_change=backend.manages_users and user.auth_source == "local")

    @app.post("/account/password")
    def account_change(request: Request, old: str = Form(""), new: str = Form(""), new2: str = Form(""), csrf: str = Form(""),
                       conn=Depends(get_conn), user=Depends(login_required)):
        check_csrf(user, csrf)
        if _is_feishu_otp():
            raise HTTPException(403, "当前使用飞书验证码统一登录，无需修改密码")
        row = service.get_user(conn, user.username)
        if user.auth_source != "local" or not service.verify_password(old, row["password_hash"]):
            return RedirectResponse("/account/password?" + urlencode({"err": "原密码不正确"}), status_code=303)
        if new != new2:
            return RedirectResponse("/account/password?" + urlencode({"err": "两次输入的新密码不一致"}), status_code=303)
        try:
            service.set_password(conn, user.username, new, user.username)
        except AuthError as exc:
            return RedirectResponse("/account/password?" + urlencode({"err": str(exc)}), status_code=303)
        resp = RedirectResponse("/login?" + urlencode({"next": "/"}), status_code=303)  # 改密码后所有会话失效，需重新登录
        resp.delete_cookie(service.SESSION_COOKIE, path="/")
        return resp

    # ---- 管理员：本地用户管理已停用，统一迁入黄页「权限管理中心」
    _LOCAL_USER_MGMT_RETIRED = "本地用户管理已停用，请前往黄页「权限管理中心」统一维护"

    @app.get("/admin/users")
    def admin_users_redirect(request: Request, user=Depends(login_required)):
        return RedirectResponse(_hub_accounts_url(request), status_code=302)

    @app.get("/admin/users/{subpath:path}")
    def admin_users_subpath_redirect(subpath: str, request: Request, user=Depends(login_required)):
        return RedirectResponse(_hub_accounts_url(request), status_code=302)

    @app.api_route("/admin/users", methods=["POST", "PUT", "PATCH", "DELETE"])
    @app.api_route("/admin/users/{subpath:path}", methods=["POST", "PUT", "PATCH", "DELETE"])
    def admin_users_write_retired(subpath: str = "", user=Depends(login_required)):
        raise HTTPException(403, _LOCAL_USER_MGMT_RETIRED)

    @app.post("/admin/preview/{uid}/start")
    def preview_start(uid: int, user=Depends(login_required)):
        raise HTTPException(403, _LOCAL_USER_MGMT_RETIRED)

    @app.post("/admin/preview/exit")
    def preview_exit(request: Request, csrf: str = Form(""), conn=Depends(get_conn), user=Depends(login_required)):
        check_csrf(user, csrf)
        if user.preview_admin:
            service.audit(conn, user.preview_admin, "preview.exit", user.username)
        resp = RedirectResponse("/", status_code=303)
        resp.delete_cookie(PREVIEW_COOKIE, path="/")
        return resp

    def _back(path, **q):
        return RedirectResponse(path + ("&" if "?" in path else "?") + urlencode(q), status_code=303)

    # ------------------------------------------------------------------ 设置：常备件名单（管理员）
    def latest_snapshot(conn):
        r = conn.execute("SELECT MAX(snapshot_date) FROM snapshots").fetchone()
        return r[0] if r else None

    @app.get("/settings/spare-parts", response_class=HTMLResponse)
    def spare_settings(request: Request, msg: str = "", err: str = "", conn=Depends(get_conn), user=Depends(admin_view_required)):
        snap = latest_snapshot(conn)
        today = datetime.now().strftime("%Y-%m-%d")
        active = spare_mod.list_for_date(conn, today if not snap or today >= snap else snap)
        return page(request, "spare_settings.html", conn, user, active=active, history=spare_mod.history(conn), msg=msg,
                    err=err, today=today, snap=snap, regions=regions(conn))

    @app.get("/settings/spare-parts/template.xlsx")
    def spare_template(version: int | None = None, conn=Depends(get_conn), user=Depends(admin_view_required)):
        lst = spare_mod.get_list(conn, version) if version else spare_mod.list_for_date(conn, datetime.now().strftime("%Y-%m-%d"))
        name = f"常备件名单模板_v{lst['id']}.xlsx"
        return Response(spare_mod.template_xlsx(lst["items"]), media_type=XLSX_MIME,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @app.post("/settings/spare-parts/upload")
    def spare_upload(csrf: str = Form(""), file: UploadFile = File(...), conn=Depends(get_conn), user=Depends(admin_required)):
        check_csrf(user, csrf)
        raw = file.file.read(5 * 1024 * 1024 + 1)
        if len(raw) > 5 * 1024 * 1024:
            return _back("/settings/spare-parts", err="文件超过 5MB")
        try:
            parts = spare_mod.parse_upload(file.filename or "", raw)
            spare_mod.preview(conn, [dict(p) for p in parts], latest_snapshot(conn))  # 先校验（重复/全不计入等）
        except spare_mod.SpareListError as exc:
            return _back("/settings/spare-parts", err=str(exc))
        did = spare_mod.save_draft(conn, user.username, file.filename or "", parts)
        return RedirectResponse(f"/settings/spare-parts/preview/{did}", status_code=303)

    @app.get("/settings/spare-parts/preview/{draft_id}", response_class=HTMLResponse)
    def spare_preview(draft_id: int, request: Request, conn=Depends(get_conn), user=Depends(admin_view_required)):
        try:
            d = spare_mod.load_draft(conn, draft_id)
            pv = spare_mod.preview(conn, d["parts"], latest_snapshot(conn))
        except spare_mod.SpareListError as exc:
            return _back("/settings/spare-parts", err=str(exc))
        return page(request, "spare_preview.html", conn, user, pv=pv, draft=d, today=datetime.now().strftime("%Y-%m-%d"))

    @app.post("/settings/spare-parts/confirm")
    def spare_confirm(draft_id: int = Form(...), effective_from: str = Form(""), note: str = Form(""), csrf: str = Form(""),
                      conn=Depends(get_conn), user=Depends(admin_required)):
        check_csrf(user, csrf)
        try:
            d = spare_mod.load_draft(conn, draft_id)
            lid = spare_mod.create_version(conn, d["parts"], effective_from, user.username, note=note[:200],
                                           source=f"upload:{d['filename']}", filename=d["filename"])
        except spare_mod.SpareListError as exc:
            return _back("/settings/spare-parts", err=str(exc))
        done = spare_mod.recompute_from(conn, effective_from)
        service.audit(conn, user.username, "spare.create", f"v{lid} from {effective_from}; recomputed {len(done)}")
        return _back("/settings/spare-parts", msg=f"已生效：v{lid}（自 {effective_from} 起），重算了 {len(done)} 个快照")

    @app.post("/settings/spare-parts/rollback")
    def spare_rollback(list_id: int = Form(...), effective_from: str = Form(""), csrf: str = Form(""),
                       conn=Depends(get_conn), user=Depends(admin_required)):
        check_csrf(user, csrf)
        try:
            lid = spare_mod.rollback(conn, list_id, effective_from, user.username)
        except spare_mod.SpareListError as exc:
            return _back("/settings/spare-parts", err=str(exc))
        done = spare_mod.recompute_from(conn, effective_from)
        service.audit(conn, user.username, "spare.rollback", f"v{list_id} -> v{lid} from {effective_from}")
        return _back("/settings/spare-parts", msg=f"已回滚：v{list_id} 的内容生成新版本 v{lid}（自 {effective_from} 起），重算了 {len(done)} 个快照")

    # ------------------------------------------------------------------ 豁免：督导申请
    def requester_required(p: Principal = Depends(login_required)) -> Principal:
        if not p.can_request:
            raise HTTPException(403, "只有督导/管理员可以申请修正结果 / 剔除")
        return p

    def exemption_mine_required(p: Principal = Depends(login_required)) -> Principal:
        """查看申请列表：管理员/督导看本人申请；门店只读看已绑定门店申请。"""
        if p.can_request or p.is_store:
            return p
        raise HTTPException(403, "无权查看申请记录")

    def _scope_filter_options(conn, scope: dict[str, Any] | None, region: str = "") -> tuple[list[str], list[str]]:
        """督导在申请页的区域/门店下拉严格限定为本人所辖区域与门店。"""
        if scope is None:
            return regions(conn), stores_of(conn, region)
        reg_list = list(scope.get("region_list") or [])
        store_rows = list(scope.get("store_rows") or [])
        if region:
            rn = _norm_region_val(region)
            store_names = sorted({
                s["name"] for s in store_rows
                if isinstance(s, dict) and s.get("name") and _norm_region_val(s.get("region")) == rn
            })
        else:
            store_names = list(scope.get("store_list") or [])
        return reg_list, store_names

    @app.get("/exemptions/new", response_class=HTMLResponse)
    def exemption_new(request: Request, indicator: str = "first_service", kind: str = "exempt", date: str | None = None,
                      q: str = "", store: str = "", region: str = "", msg: str = "", err: str = "", row: str = "", ok: str = "", conn=Depends(get_conn), user=Depends(requester_required)):
        if indicator not in ex_mod.INDICATORS:
            raise HTTPException(404)
        ctx = common(conn, request, date, user)
        scope = ex_mod.scope_for(conn, user)
        if kind == "exclude":
            return RedirectResponse("/exclusions/new", status_code=303)
        cands = ex_mod.candidates(conn, indicator, ctx["date"], scope, q=q, store=store, limit=200, region=region)
        mine = [mask_exemption_row(x) for x in ex_mod.list_exemptions(conn, requester=user.username, indicator=indicator, region=region, kind="exempt", limit=200)]
        ds_ = BY_KEY[ex_mod.INDICATORS[indicator].ds_key]
        cols = labels_for(ds_)   # 与 /data/* 明细页同样的列、顺序、标签
        full = {}
        if cands:
            rn = [c["row_no"] for c in cands]
            for r in conn.execute(f"SELECT row_no,{','.join(c for c, _ in cols)} FROM {ds_.table} WHERE snapshot_date=? AND row_no IN ({','.join('?' * len(rn))})", (ctx["date"], *rn)):
                full[r["row_no"]] = mask_row(ds_, dict(r), True)
        for c in cands:
            c["full"] = full.get(c["row_no"], {})
        ex_vins = [c["full"].get("vin") for c in cands] + [r.get("vin") for r in mine]
        entity_ctx = entity_links_mod.build_template_helpers(
            request,
            vins=ex_vins,
            enabled=True,
            conn=conn,
            date=ctx["date"],
        )
        reg_opts, store_opts = _scope_filter_options(conn, scope, region)
        return _TPL.TemplateResponse(request, "exemption_new.html", {
            **ctx, **entity_ctx, "has_owner_col": entity_links_mod.cols_have_owner_link_col(cols), "region": region, "regions": reg_opts, "stores_list": store_opts, "my_rows": mine, "req_kind": "exempt", "status_cn": ex_mod.STATUS_CN, "indicator": indicator, "kind": "exempt", "kind_cn": ex_mod.KIND_CN, "inds": ex_mod.INDICATORS, "ind": ex_mod.INDICATORS[indicator], "cands": cands, "q": q,
            "store": store, "categories": ex_mod.CATEGORIES, "msg": msg, "err": err, "scoped": scope is not None,
            "scope_n": scope.get("store_count", len(scope["names"])) if scope is not None else None, "ex_note": ex_mod.EXEMPTION_NOTE, "EXPLAIN": ex_mod.EXPLAIN, "cols": cols,
            "back_url": "/exemptions/new?" + urlencode({k: v for k, v in dict(indicator=indicator, date=ctx["date"], region=region, store=store, q=q).items() if v}),
            "row": row, "ok": ok})

    @app.get("/exclusions/new", response_class=HTMLResponse)
    def exclusion_new(request: Request, date: str | None = None, q: str = "", store: str = "", region: str = "", msg: str = "", err: str = "", row: str = "", ok: str = "",
                      conn=Depends(get_conn), user=Depends(requester_required)):
        ctx = common(conn, request, date, user)
        scope = ex_mod.scope_for(conn, user)
        cands = ex_mod.vehicle_candidates(conn, ctx["date"], scope, q=q, store=store, region=region, limit=200)
        for c in cands:
            c["vin_show"] = c["vin"]
        mine = [mask_exemption_row(x) for x in ex_mod.list_exemptions(conn, requester=user.username, region=region, kind="exclude", limit=200)]
        excl_vins = [c.get("vin_show") for c in cands] + [r.get("vin") for r in mine]
        entity_ctx = entity_links_mod.build_template_helpers(
            request,
            vins=excl_vins,
            enabled=True,
            conn=conn,
            date=ctx["date"],
        )
        reg_opts, store_opts = _scope_filter_options(conn, scope, region)
        return _TPL.TemplateResponse(request, "exclusion_new.html", {
            **ctx, **entity_ctx, "region": region, "regions": reg_opts, "stores_list": store_opts, "my_rows": mine, "req_kind": "exclude",
            "status_cn": ex_mod.STATUS_CN, "kind_cn": ex_mod.KIND_CN, "inds": ex_mod.INDICATORS, "cands": cands, "q": q, "store": store,
            "msg": msg, "err": err, "scoped": scope is not None, "scope_n": scope.get("store_count", len(scope["names"])) if scope is not None else None,
            "EXPLAIN_EXCLUDE": ex_mod.EXPLAIN_EXCLUDE,
            "back_url": "/exclusions/new?" + urlencode({k: v for k, v in dict(date=ctx["date"], region=region, store=store, q=q).items() if v}),
            "row": row, "ok": ok})

    ONE_ONLY = "每次只能提交 1 辆车的申请，不支持批量提交；请在对应车辆那一行点「提交申请」"

    def _safe_back(f, default):
        b = f.get("back") or ""
        return b if b.startswith("/") and not b.startswith("//") else default

    def _row_back(back, anchor, **q):
        base, _, frag = back.partition("#")
        return _back(base, **q) if not anchor else RedirectResponse(
            base + ("&" if "?" in base else "?") + urlencode(q) + "#" + anchor, status_code=303)

    @app.post("/exclusions/request")
    async def exclusion_request(request: Request, user=Depends(requester_required)):
        """整车剔除，单条提交：表单字段 xreason_<VIN>（该车理由，必填）。一次请求只允许 1 辆车，多于 1 辆整体拒绝。"""
        f = await request.form()
        check_csrf(user, f.get("csrf", ""))
        back = _safe_back(f, "/exclusions/new")
        keys = {k[8:] for k in f.keys() if k.startswith("xreason_")} | {k[6:] for k in f.keys() if k.startswith("xpick_")}
        conn = connect(path)
        try:
            if len(keys) == 1 and user.is_supervisor:
                v_chk = next(iter(keys))
                snap_chk = pick_date(conn, f.get("date"))
                scope_chk = ex_mod.scope_for(conn, user)
                if ex_mod.supervisor_target_out_of_scope(conn, user, scope_chk, ind_key="", snap=snap_chk, vins=[v_chk]):
                    raise HTTPException(403, "仅允许对本所辖区域内的门店提交申请")
            try:
                if len(keys) > 1:
                    raise ex_mod.ExemptionError(ONE_ONLY)
                if not keys:
                    raise ex_mod.ExemptionError("没有可提交的车辆：请在要申请的车辆那一行填写理由并点「提交申请」")
                v = next(iter(keys))
                why = (f.get("xreason_" + v) or "").strip()
                if not why:
                    raise ex_mod.ExemptionError("请填写申请理由（必填）")
                snap = pick_date(conn, f.get("date"))
                res = ex_mod.request_exclusions(conn, user, snap, items=[(v, why)])
            except (ex_mod.ExemptionError, HTTPException) as exc:
                if isinstance(exc, HTTPException) and exc.status_code == 403:
                    raise
                return _row_back(back, "r-" + (next(iter(keys)) if len(keys) == 1 else ""), err=str(getattr(exc, "detail", exc)),
                                 row=next(iter(keys)) if len(keys) == 1 else "")
            if not res["created"]:
                notes = [f"{v}（{w}）" for v, w in res["skipped"][:1]] + res["problems"][:1]
                return _row_back(back, "r-" + v, err="未提交：" + "；".join(notes), row=v)
            _dispatch_report_exemption_notify(conn, "exemption_submitted", res["created"], actor_name=user.display_name or user.username)
            return _row_back(back, "r-" + v, msg="已提交 1 条剔除申请（整车），等待管理员审批；批准前不生效", row=v, ok="1")
        finally:
            conn.close()

    @app.post("/exemptions/request")
    async def exemption_request(request: Request, user=Depends(requester_required)):
        """修正结果，单条提交：表单字段 reason_<行号>（该车理由，必填）。一次请求只允许 1 辆车，多于 1 辆整体拒绝。
        （脚本用的 row_nos/vins + 共用 reason 也只接受 1 辆。）"""
        f = await request.form()
        check_csrf(user, f.get("csrf", ""))
        conn = connect(path)   # async 路由里自己开连接（依赖注入的连接属于线程池线程）
        try:
            return _do_exemption_request(f, conn, user)
        finally:
            conn.close()

    def _do_exemption_request(f, conn, user):
        indicator, kind = f.get("indicator", ""), "exempt"
        back = _safe_back(f, "/exemptions/new")
        row = ""
        try:
            snap = pick_date(conn, f.get("date"))
            rows = {k[7:] for k in f.keys() if k.startswith("reason_") and k[7:].isdigit()} | \
                   {k[5:] for k in f.keys() if k.startswith("pick_") and k[5:].isdigit()}
            legacy_rows = [x for x in f.getlist("row_nos") if str(x).strip()]
            legacy_vins = [x for x in re.split(r"[\s,;，；]+", (f.get("vins") or "").strip()) if x]
            if len(rows) + len(legacy_rows) + len(legacy_vins) > 1:
                raise ex_mod.ExemptionError(ONE_ONLY)
            if user.is_supervisor and indicator in ex_mod.INDICATORS:
                chk_rows = [int(x) for x in rows] + [int(x) for x in legacy_rows if str(x).isdigit()]
                scope_chk = ex_mod.scope_for(conn, user)
                if ex_mod.supervisor_target_out_of_scope(
                    conn,
                    user,
                    scope_chk,
                    ind_key=indicator,
                    snap=snap,
                    row_nos=chk_rows,
                    vins=legacy_vins,
                ):
                    raise HTTPException(403, "仅允许对本所辖区域内的门店提交申请")
            if rows:
                row = next(iter(rows))
                why = (f.get("reason_" + row) or "").strip()
                if not why:
                    raise ex_mod.ExemptionError("请填写申请理由（必填）")
                res = ex_mod.request_exemptions(conn, user, indicator, snap, items=[(int(row), why)], kind=kind)
            elif legacy_rows or legacy_vins:
                row = legacy_rows[0] if legacy_rows else ""
                res = ex_mod.request_exemptions(
                    conn, user, indicator, snap, row_nos=[int(x) for x in legacy_rows], vins=legacy_vins,
                    category=f.get("category", ""), reason=f.get("reason", ""), kind=kind)
            else:
                raise ex_mod.ExemptionError("没有可提交的车辆：请在要申请的车辆那一行填写理由并点「提交申请」")
            if not res["created"]:
                notes = [f"{v}（{w}）" for v, w in res["skipped"][:1]] + res["problems"][:1]
                raise ex_mod.ExemptionError("未提交：" + "；".join(notes))
        except (ex_mod.ExemptionError, HTTPException) as exc:
            if isinstance(exc, HTTPException) and exc.status_code == 403:
                raise
            return _row_back(back, ("r-" + row) if row else "", err=str(getattr(exc, "detail", exc)), row=row)
        _dispatch_report_exemption_notify(conn, "exemption_submitted", res["created"], actor_name=user.display_name or user.username)
        return _row_back(back, ("r-" + row) if row else "", msg="已提交 1 条修正结果申请，等待管理员审批", row=row, ok="1")

    def _list_mine_exemptions(
        conn,
        user: Principal,
        *,
        status: str = "",
        indicator: str = "",
        kind: str = "",
        q: str = "",
        region: str = "",
        store: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        st_scope = _store_scope(conn, user)
        if st_scope is not None:
            if st_scope["unbound"]:
                return []
            all_rows = ex_mod.list_exemptions(
                conn,
                status=status,
                indicator=indicator,
                kind=kind,
                q=q,
                region=region,
                store=store,
                date_from=date_from,
                date_to=date_to,
                limit=limit,
            )
            return [
                r
                for r in all_rows
                if (str(r.get("store_code") or "").strip().casefold() in st_scope["codes"])
                or (str(r.get("store_name") or "").strip().casefold() in st_scope["names"])
            ]
        return ex_mod.list_exemptions(
            conn,
            requester=user.username,
            status=status,
            indicator=indicator,
            kind=kind,
            q=q,
            region=region,
            store=store,
            date_from=date_from,
            date_to=date_to,
            limit=limit,
        )

    @app.get("/exemptions/mine", response_class=HTMLResponse)
    def exemption_mine(request: Request, msg: str = "", err: str = "", status: str = "", indicator: str = "", kind: str = "",
                       q: str = "", region: str = "", store: str = "", date_from: str = "", date_to: str = "",
                       conn=Depends(get_conn), user=Depends(exemption_mine_required)):
        st_scope = _store_scope(conn, user)
        rows = [mask_exemption_row(x) for x in _list_mine_exemptions(
            conn, user, status=status, indicator=indicator, kind=kind, q=q,
            region=region, store=store, date_from=date_from, date_to=date_to,
        )]
        entity_ctx = entity_links_mod.build_template_helpers(
            request,
            vins=[r.get("vin") for r in rows],
            enabled=True,
            conn=conn,
        )
        reg_opts = st_scope["regions"] if st_scope is not None else regions(conn)
        store_opts = st_scope["display_names"] if st_scope is not None else stores_of(conn, region)
        return page(request, "exemption_mine.html", conn, user, rows=rows, msg=msg, err=err, status_cn=ex_mod.STATUS_CN, inds=ex_mod.INDICATORS,
                    kind_cn=ex_mod.KIND_CN, status=status, indicator=indicator, kind=kind, q=q, date_from=date_from, date_to=date_to,
                    region=region, store=store, regions=reg_opts, stores_list=store_opts, **entity_ctx)

    @app.post("/exemptions/{ex_id}/withdraw")
    def exemption_withdraw(ex_id: int, csrf: str = Form(""), conn=Depends(get_conn), user=Depends(requester_required)):
        check_csrf(user, csrf)
        try:
            ex_mod.withdraw(conn, user, ex_id)
        except ex_mod.ExemptionError as exc:
            return _back("/exemptions/mine", err=str(exc))
        return _back("/exemptions/mine", msg="已撤回")

    # ------------------------------------------------------------------ 豁免：管理员审批
    def _clean_review_back(raw: str) -> str:
        """保留 /admin/exemptions 的筛选参数，去掉旧的 msg/err，防止开放重定向。"""
        if not raw or not raw.startswith("/admin/exemptions") or raw.startswith("//") or "\\" in raw:
            return "/admin/exemptions"
        parts = urlsplit(raw)
        if parts.scheme or parts.netloc or parts.path != "/admin/exemptions":
            return "/admin/exemptions"
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k not in ("msg", "err")]
        return "/admin/exemptions" + (("?" + urlencode(kept)) if kept else "")

    @app.get("/admin/exemptions", response_class=HTMLResponse)
    def admin_exemptions(request: Request, status: str = "pending", indicator: str = "", kind: str = "", q: str = "",
                         requester: str = "", store: str = "", region: str = "", date_from: str = "", date_to: str = "",
                         msg: str = "", err: str = "", conn=Depends(get_conn), user=Depends(admin_view_required)):
        rows = [mask_exemption_row(x) for x in ex_mod.list_exemptions(conn, status=status, indicator=indicator, q=q, requester=requester, store=store, kind=kind,
                                      region=region, date_from=date_from, date_to=date_to)]
        counts = ex_mod.status_counts(conn, kind=kind)
        superseded = ex_mod.superseded_by_active(conn, rows)
        filter_q = {k: v for k, v in dict(indicator=indicator, kind=kind, q=q, requester=requester, store=store, region=region,
                                          date_from=date_from, date_to=date_to).items() if v}
        if status != "pending":
            filter_q["status"] = status
        back_url = "/admin/exemptions" + (("?" + urlencode(filter_q)) if filter_q else "")
        entity_ctx = entity_links_mod.build_template_helpers(
            request,
            vins=[r.get("vin") for r in rows],
            enabled=True,
            conn=conn,
        )
        return page(request, "admin_exemptions.html", conn, user, rows=rows, msg=msg, err=err, status=status, indicator=indicator, kind=kind, kind_cn=ex_mod.KIND_CN,
                    q=q, requester=requester, store=store, region=region, date_from=date_from, date_to=date_to, regions=regions(conn), stores_list=stores_of(conn, region),
                    counts=counts, superseded=superseded, back_url=back_url, status_cn=ex_mod.STATUS_CN, inds=ex_mod.INDICATORS,
                    export_qs=urlencode({k: v for k, v in dict(status=status, indicator=indicator, kind=kind, q=q, requester=requester, store=store, region=region, date_from=date_from, date_to=date_to).items() if v}),
                    **entity_ctx)

    @app.get("/admin/exemptions.xlsx")
    def admin_exemptions_xlsx(status: str = "", indicator: str = "", kind: str = "", q: str = "", requester: str = "", store: str = "",
                              region: str = "", date_from: str = "", date_to: str = "", conn=Depends(get_conn), user=Depends(admin_view_required)):
        name_map = recip_mod.build_name_lookup(conn=conn)
        body = ex_mod.export_xlsx(
            ex_mod.list_exemptions(conn, status=status, indicator=indicator, kind=kind, q=q, requester=requester, store=store,
                                   region=region, date_from=date_from, date_to=date_to, limit=100000),
            name_map=name_map,
        )
        return Response(body, media_type=XLSX_MIME,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote('修正结果与剔除清单.xlsx')}"})

    @app.post("/admin/exemptions/review")
    def admin_exemptions_review(action: str = Form(...), ids: list[int] = Form([]), comment: str = Form(""),
                                effective_from: str = Form(""), expires_at: str = Form(""), csrf: str = Form(""),
                                back: str = Form("/admin/exemptions"), conn=Depends(get_conn), user=Depends(admin_required)):
        check_csrf(user, csrf)
        target_back = _clean_review_back(back)
        try:
            res = ex_mod.review(conn, user, ids, action, comment.strip(), effective_from=effective_from, expires_at=expires_at)
        except ex_mod.ExemptionError as exc:
            return _back(target_back, err=str(exc))
        word = {"approve": "批准", "reject": "驳回", "revoke": "撤销"}[action]
        skip_note = ""
        if res["skipped"]:
            n_conf = len(res.get("conflicts") or [])
            n_other = len(res["skipped"]) - n_conf
            if n_conf and n_other:
                skip_note = f"跳过 {len(res['skipped'])} 条（其中 {n_conf} 条已有待审批或已批准的同类申请，{n_other} 条状态不符）"
            elif n_conf:
                skip_note = f"跳过 {n_conf} 条（该车已有待审批或已批准的同类申请）"
            else:
                skip_note = f"跳过 {n_other} 条（状态不符）"
        if not res["changed"]:
            return _back(target_back, err=f"未{word}任何申请：{skip_note or '状态不符'}")
        _dispatch_report_exemption_notify(conn, "exemption_reviewed", res["changed"], actor_name=user.display_name or user.username, decision_label=f"已{word}", review_note=comment.strip())
        msg = f"已{word} {len(res['changed'])} 条" + (f"，{skip_note}" if skip_note else "")
        if res["recomputed"]:
            msg += f"；已重算 {len(res['recomputed'])} 个快照（{res['recomputed'][0]} 起）"
        return _back(target_back, msg=msg)

    @app.get("/admin/exemptions/{ex_id}", response_class=HTMLResponse)
    def admin_exemption_detail(
        ex_id: int,
        request: Request,
        msg: str = "",
        err: str = "",
        conn=Depends(get_conn),
        user=Depends(admin_view_required),
    ):
        r = conn.execute("SELECT * FROM exemptions WHERE id=?", (ex_id,)).fetchone()
        if not r:
            raise HTTPException(404)
        r_dict = mask_exemption_row(dict(r))
        entity_ctx = entity_links_mod.build_template_helpers(
            request,
            vins=[r_dict.get("vin")],
            enabled=True,
            conn=conn,
        )
        log_rows = [mask_exemption_log_row(x) for x in ex_mod.history(conn, ex_id)]
        return page(request, "admin_exemption_detail.html", conn, user, r=r_dict, log=log_rows, msg=msg, err=err,
                    status_cn=ex_mod.STATUS_CN, kind_cn=ex_mod.KIND_CN, inds=ex_mod.INDICATORS, **entity_ctx)

    def _render_quick_action_page(
        request: Request,
        conn,
        user,
        ex_id: int,
        *,
        decision: str,
        token: str,
        err: str = "",
        msg: str = "",
        comment_val: str = "",
        effective_from_val: str = "",
        expires_at_val: str = "",
        status_code: int = 200,
    ):
        dec = str(decision or "").strip().lower()
        r = conn.execute("SELECT * FROM exemptions WHERE id=?", (ex_id,)).fetchone()
        if not r:
            return page(
                request,
                "exemption_quick_action.html",
                conn,
                user,
                status_code=404,
                not_found=True,
                token_valid=False,
                token_error="",
                r=None,
                decision=dec,
                token=token,
                err=err,
                msg=msg,
                status_cn=ex_mod.STATUS_CN,
                kind_cn=ex_mod.KIND_CN,
                inds=ex_mod.INDICATORS,
                **entity_links_mod.build_template_helpers(request, vins=[], enabled=True, conn=conn),
            )
        r_dict = mask_exemption_row(dict(r))
        entity_ctx = entity_links_mod.build_template_helpers(
            request,
            vins=[r_dict.get("vin")],
            enabled=True,
            conn=conn,
        )
        secret = _action_token_secret(conn)
        token_valid = False
        token_error = ""
        if dec not in ("approve", "reject"):
            token_error = "不支持的审批动作，请前往审批列表处理。"
        elif not secret or _verify_action_token is None:
            token_error = "快速审批服务暂未就绪，请前往审批列表处理。"
        else:
            verified = _verify_action_token(
                secret,
                str(token or "").strip(),
                expected_action=f"exemption_{dec}",
                expected_target=str(ex_id),
            )
            if verified is not None:
                token_valid = True
            else:
                token_error = "当前操作链接已失效、与审批单不匹配或已超出有效期（72 小时），请在审批列表中继续处理。"
        eff_status = status_code if token_valid else 400
        return page(
            request,
            "exemption_quick_action.html",
            conn,
            user,
            status_code=eff_status,
            not_found=False,
            token_valid=token_valid,
            token_error=token_error,
            r=r_dict,
            decision=dec,
            token=token,
            err=err,
            msg=msg,
            comment_val=comment_val,
            effective_from_val=effective_from_val,
            expires_at_val=expires_at_val,
            status_cn=ex_mod.STATUS_CN,
            kind_cn=ex_mod.KIND_CN,
            inds=ex_mod.INDICATORS,
            **entity_ctx,
        )

    @app.get("/admin/exemptions/{ex_id}/quick-action", response_class=HTMLResponse)
    @app.get("/admin/exclusions/{ex_id}/quick-action", response_class=HTMLResponse)
    def admin_exemption_quick_action_get(
        ex_id: int,
        request: Request,
        decision: str = "",
        token: str = "",
        conn=Depends(get_conn),
        user=Depends(admin_required),
    ):
        """飞书卡片一键审批落地页（GET 严禁写库，防止链接预加载误审批）。"""
        return _render_quick_action_page(request, conn, user, ex_id, decision=decision, token=token)

    @app.post("/admin/exemptions/{ex_id}/quick-action", response_class=HTMLResponse)
    @app.post("/admin/exclusions/{ex_id}/quick-action", response_class=HTMLResponse)
    def admin_exemption_quick_action_post(
        ex_id: int,
        request: Request,
        decision: str = Form(""),
        token: str = Form(""),
        comment: str = Form(""),
        effective_from: str = Form(""),
        expires_at: str = Form(""),
        csrf: str = Form(""),
        conn=Depends(get_conn),
        user=Depends(admin_required),
    ):
        """飞书卡片一键审批确认提交：双重校验超级管理员登录态 + HMAC-SHA256 签名令牌后落库并回发 HeroClaw 结果卡片。"""
        check_csrf(user, csrf)
        dec = str(decision or "").strip().lower()
        tok = str(token or "").strip()
        r = conn.execute("SELECT * FROM exemptions WHERE id=?", (ex_id,)).fetchone()
        if not r:
            return _render_quick_action_page(request, conn, user, ex_id, decision=dec, token=tok)
        secret = _action_token_secret(conn)
        verified = (
            _verify_action_token(secret, tok, expected_action=f"exemption_{dec}", expected_target=str(ex_id))
            if (dec in ("approve", "reject") and secret and _verify_action_token is not None)
            else None
        )
        if verified is None:
            return _render_quick_action_page(
                request,
                conn,
                user,
                ex_id,
                decision=dec,
                token=tok,
                comment_val=comment,
                effective_from_val=effective_from,
                expires_at_val=expires_at,
                status_code=400,
            )
        if r["status"] != "pending":
            return _render_quick_action_page(
                request,
                conn,
                user,
                ex_id,
                decision=dec,
                token=tok,
                msg=f"该申请当前状态为「{ex_mod.STATUS_CN.get(r['status'], r['status'])}」，无需重复处理",
            )
        clean_comment = comment.strip()
        if dec == "reject" and not clean_comment:
            return _render_quick_action_page(
                request,
                conn,
                user,
                ex_id,
                decision=dec,
                token=tok,
                err="请填写驳回理由",
                comment_val=comment,
                effective_from_val=effective_from,
                expires_at_val=expires_at,
                status_code=400,
            )
        try:
            res = ex_mod.review(
                conn,
                user,
                [ex_id],
                dec,
                clean_comment,
                effective_from=effective_from.strip(),
                expires_at=expires_at.strip(),
            )
        except ex_mod.ExemptionError as exc:
            return _render_quick_action_page(
                request,
                conn,
                user,
                ex_id,
                decision=dec,
                token=tok,
                err=str(exc),
                comment_val=comment,
                effective_from_val=effective_from,
                expires_at_val=expires_at,
                status_code=400,
            )
        word = "批准" if dec == "approve" else "驳回"
        if not res["changed"]:
            return _render_quick_action_page(
                request,
                conn,
                user,
                ex_id,
                decision=dec,
                token=tok,
                err=f"未{word}该申请：状态已变更或存在同类冲突申请",
                status_code=400,
            )
        _dispatch_report_exemption_notify(
            conn,
            "exemption_reviewed",
            res["changed"],
            actor_name=user.display_name or user.username,
            decision_label=f"已{word}",
            review_note=clean_comment,
        )
        msg = f"已{word}申请 #{ex_id}"
        if res["recomputed"]:
            msg += f"；已重算 {len(res['recomputed'])} 个快照"
        return _back(f"/admin/exemptions/{ex_id}", msg=msg)

    # ------------------------------------------------------------------ 日报导出（取代 Excel 日报）
    @app.get("/export/daily-report.xlsx")
    def export_daily_report(date: str | None = None, detail: int = 0, conn=Depends(get_conn), user=Depends(login_required)):
        date = pick_date(conn, date)
        st_scope = _store_scope(conn, user)
        if st_scope is not None:
            body = daily_mod.build_store_daily_report(
                conn,
                date,
                st_scope["codes"],
                st_scope["names"],
                include_detail=bool(detail),
                full_detail=True,
            )
        else:
            body = daily_mod.build_daily_report(conn, date, include_detail=bool(detail), full_detail=True)
        name = daily_mod.report_filename(date)
        return Response(body, media_type=XLSX_MIME, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @app.get("/reports/daily", response_class=HTMLResponse)
    def daily_page(request: Request, date: str | None = None, region: str = "", conn=Depends(get_conn), user=Depends(login_required)):
        ctx = common(conn, request, date, user)
        st_scope = _store_scope(conn, user)
        hist = [{"date": s["snapshot_date"], "ingested_at": s["ingested_at"], "name": daily_mod.report_filename(s["snapshot_date"])}
                for s in ctx["snaps"]]
        return _TPL.TemplateResponse(request, "daily.html", {
            **ctx, "region": region,
            "regions": st_scope["regions"] if st_scope is not None else regions(conn),
            "hist": hist, "engine": os.getenv("MHERO_REPORT_ENGINE", "excel")})

    # ------------------------------------------------------------------ 设置：剔除规则（管理员）
    @app.get("/settings/exclusion-rules", response_class=HTMLResponse)
    def exclusion_rules_page(request: Request, msg: str = "", err: str = "", pv_dataset: str = "", pv_column: str = "",
                             pv_match: str = "equals", pv_value: str = "", region: str = "", conn=Depends(get_conn), user=Depends(admin_view_required)):
        snap = latest_snapshot(conn)
        reg_stores = {n.casefold() for n in stores_of(conn, region)} if region else None
        rules = excl_mod.list_rules(conn)
        for r in rules:
            try:
                r["pv"] = excl_mod.preview(conn, r["dataset_key"], r["column_name"], r["match_type"], r["value"], snap)
            except excl_mod.RuleError:
                r["pv"] = {"matched": None}
            if reg_stores is not None and r["pv"].get("matched"):   # 区域筛选：只列该区域门店的命中情况
                r["pv"] = {**r["pv"], "stores": [x for x in r["pv"].get("stores", []) if (x["store"] or "").casefold() in reg_stores]}
        pv = None
        if pv_value:
            try:
                pv = excl_mod.preview(conn, pv_dataset, pv_column, pv_match, pv_value, snap)
            except excl_mod.RuleError as exc:
                err = str(exc)
        cols = {k: [(c, l) for c, l in BY_KEY[k].columns] for k in excl_mod.RULE_DATASETS}
        return page(request, "exclusion_rules.html", conn, user, rules=rules, region=region, regions=regions(conn), pv=pv, msg=msg, err=err, snap=snap,
                    rule_datasets={k: BY_KEY[k].title for k in excl_mod.RULE_DATASETS}, cols=cols, match_types=excl_mod.MATCH_TYPES,
                    pv_in=dict(dataset=pv_dataset, column=pv_column, match=pv_match, value=pv_value),
                    counts=excl_mod.excluded_counts(conn, snap) if snap else {})

    def _rules_changed(conn, user, what: str):
        done = excl_mod.recompute_all(conn)
        service.audit(conn, user.username, "exclusion.rule", what)
        return len(done)

    @app.post("/settings/exclusion-rules/add")
    def exclusion_rule_add(dataset: str = Form(""), column: str = Form(""), match: str = Form("equals"), value: str = Form(""),
                           note: str = Form(""), csrf: str = Form(""), conn=Depends(get_conn), user=Depends(admin_required)):
        check_csrf(user, csrf)
        try:
            rid = excl_mod.add_rule(conn, user.username, dataset, column, match, value, note)
        except excl_mod.RuleError as exc:
            return _back("/settings/exclusion-rules", err=str(exc))
        n = _rules_changed(conn, user, f"add #{rid} {dataset}.{column} {match} {value}")
        return _back("/settings/exclusion-rules", msg=f"已添加规则 #{rid}，重算了 {n} 个快照")

    @app.post("/settings/exclusion-rules/{rid}/toggle")
    def exclusion_rule_toggle(rid: int, csrf: str = Form(""), conn=Depends(get_conn), user=Depends(admin_required)):
        check_csrf(user, csrf)
        row = conn.execute("SELECT enabled FROM exclusion_rules WHERE id=?", (rid,)).fetchone()
        if not row:
            raise HTTPException(404)
        excl_mod.set_enabled(conn, rid, not row["enabled"])
        n = _rules_changed(conn, user, f"toggle #{rid} -> {int(not row['enabled'])}")
        return _back("/settings/exclusion-rules", msg=f"已{'停用' if row['enabled'] else '启用'}规则 #{rid}，重算了 {n} 个快照")

    @app.post("/settings/exclusion-rules/{rid}/delete")
    def exclusion_rule_delete(rid: int, csrf: str = Form(""), conn=Depends(get_conn), user=Depends(admin_required)):
        check_csrf(user, csrf)
        excl_mod.delete_rule(conn, rid)
        n = _rules_changed(conn, user, f"delete #{rid}")
        return _back("/settings/exclusion-rules", msg=f"已删除规则 #{rid}，重算了 {n} 个快照")

    # ------------------------------------------------------------------ 每个页面的「导出 Excel」（与页面同筛选、同脱敏、同权限）
    def xl_response(name: str, sheets) -> Response:
        return Response(multi_rows_to_xlsx(sheets), media_type=XLSX_MIME,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    @app.get("/export/home.xlsx")
    def export_home(date: str | None = None, region: str = "", sort: str = "", conn=Depends(get_conn), user=Depends(login_required)):
        """首页 / 总表页：全国 + 区域指标表（门店角色仅含绑定门店）。"""
        date = pick_date(conn, date)
        st_scope = _store_scope(conn, user)
        home = _store_home_table(conn, date, st_scope, sort) if st_scope is not None else home_table(load_sheet(conn, date, "summary", None)[0], sort, region)
        heads = ["名次", "门店" if st_scope is not None else "区域"]
        for c in home["cols"]:
            a, b = c["sub"].split("/")
            heads += [f"{c['title']}完成率", f"{c['title']}·{a}", f"{c['title']}·{b}", f"{c['title']}名次"]
        rows = []
        for r in home["rows"]:
            line = ["" if r["total"] else (r["pos"] if r["pos"] is not None else ""), r["label"]]
            for c in r["cells"]:
                line += [c["raw"] if c["raw"] is not None else "", c["hit"], c["den"], c["rank"] or ""]
            rows.append(line)
        return xl_response(f"区域各指标情况一览_{date}{'_' + region if region else ''}.xlsx", [("区域各指标", heads, rows)])

    @app.get("/export/quality.xlsx")
    def export_quality(date: str | None = None, conn=Depends(get_conn), user=Depends(login_required)):
        """首页「数据质量与透明度」两张表：被剔除的明细、已剔除 / 已修正。"""
        date = pick_date(conn, date)
        qd = quality_report(conn, date)
        a = [[v["title"], v["rows"], v["in_scope_rows"], v["excluded_rows"], "、".join(f"{t['store']}（{t['rows']}）" for t in v["excluded_stores"])]
             for k, v in qd.items() if isinstance(v, dict) and "excluded_rows" in v]
        b = []
        for key, v in qd["exemptions"].items():
            e = qd["exclusions"][key]
            b.append([v["title"], e["by_rule"], e.get("no_region_rows", 0), e["by_vin_rows"], e["by_vin"], v["rows"], v["vins"]])
        return xl_response(f"数据质量与透明度_{date}.xlsx", [
            ("被剔除的明细", ["数据集", "总行数", "计入", "剔除", "主要被剔除门店（行数）"], a),
            ("已剔除与已修正", ["指标", "剔除：规则命中", "剔除：DMS 无区域", "剔除：整车申请（行）", "剔除：整车申请（VIN）", "修正结果：多计入分子的行", "修正结果：VIN 数"], b)])

    @app.get("/export/tables-view/{slug}.xlsx")
    def export_table_view(slug: str, date: str | None = None, region: str = "", q: str = "", conn=Depends(get_conn), user=Depends(login_required)):
        """区域指标 / 直营店指标 / 常备件备库率页：按页面当前的区域、门店关键字筛选后导出。"""
        if slug not in TABLE_TITLES or slug == "summary":
            raise HTTPException(404)
        date = pick_date(conn, date)
        st_scope = _store_scope(conn, user)
        sheet = load_sheet(conn, date, CALC_SLUG.get(slug, slug), None)[0]
        if st_scope is not None:
            sheet = _filter_sheet_for_store(conn, date, sheet, st_scope)
        if slug == "spare-parts":
            m = sheet.matrix or {}
            rows = [r for r in m.get("rows", [])
                    if (not region or (r["region"] or "").casefold() == region.casefold())
                    and (not q or q.casefold() in (r["name"] or "").casefold() or q.casefold() in (r["code"] or "").casefold())]
            heads = ["门店", "编码", "区域", "备库率", "达标"] + [f"{c} {m['names'][i]}{'' if m['counted'][i] else '（不计入）'}" for i, c in enumerate(m["codes"])]
            body = [[r["name"], r["code"], r["region"], r["rate"], "" if r["rate"] is None else ("是" if r["rate"] >= m["threshold"] else "否"), *r["vals"]] for r in rows]
            sheets = [(TABLE_TITLES[slug][0], heads, body)]
        else:
            sheets = [(b["title"], b["headers"], [[c["v"] for c in row] for row in b["rows"]] + ([[c["v"] for c in b["total"]]] if b["total"] else []))
                      for b in render_blocks(sheet, "" if st_scope is not None else region, q, store_regions(conn))]
        return xl_response(f"{EXPORT_NAMES[CALC_SLUG.get(slug, slug)]}_{date}{'_' + region if region else ''}.xlsx", sheets)

    @app.get("/export/stores.xlsx")
    def export_stores(date: str | None = None, region: str = "", q: str = "", sort: str = "region", conn=Depends(get_conn), user=Depends(login_required)):
        """门店指标列表：与页面同样的筛选、排序、列。"""
        date = pick_date(conn, date)
        st_scope = _store_scope(conn, user)
        data = _store_view(conn, date)
        pool = [s for s in data["stores"] if _matches_store_scope(s, st_scope)] if st_scope is not None else data["stores"]
        rows = [_fmt_store(s) for s in pool
                if (not region or (s["region"] or "").casefold() == region.casefold())
                and (not q or q.casefold() in (s["name"] or "").casefold() or q.casefold() in (s["code"] or "").casefold())]
        if sort in si_mod.ORDER:
            rows.sort(key=lambda s: (s["ind"][sort]["rank"] is None, s["ind"][sort]["rank"] or 0, s["name"] or ""))
        elif sort == "spare":
            rows.sort(key=lambda s: (s["spare"]["rank"] is None, s["spare"]["rank"] or 0, s["name"] or ""))
        heads = ["#", "门店", "门店编码", "区域", "直营"]
        for k in si_mod.ORDER:
            t = ex_mod.INDICATORS[k].title
            heads += [f"{t}完成率", f"{t}·{si_mod.HEADS[k][1]}", f"{t}·{si_mod.HEADS[k][0]}", f"{t}全国名次"]
        heads += ["备库率", "备库率名次", "已修正（行）", "已剔除（行）", "待审批申请"]
        body = []
        for n, s in enumerate(rows, 1):
            line = [n, s["name"], s["code"], s["region"] or "", "是" if s["direct"] else "否"]
            for k in si_mod.ORDER:
                c = s["ind"][k]
                line += [c["rate"], c["num"], c["den"], c["rank"] or ""]
            fx = sum(s["ind"][k]["corrected"] for k in si_mod.ORDER)
            xx = sum(s["ind"][k]["ex_total"] for k in si_mod.ORDER)
            pend = sum(s["ind"][k].get("pending_fix", 0) for k in si_mod.ORDER) + (s.get("pending_exclude") or 0)
            line += [s["spare"]["rate"], s["spare"]["rank"] or "", fx, xx, pend]
            body.append(line)
        return xl_response(f"门店指标_{date}{'_' + region if region else ''}.xlsx", [("门店指标", heads, body)])

    @app.get("/export/stores/{code}.xlsx")
    def export_store_detail(code: str, request: Request, date: str | None = None, conn=Depends(get_conn), user=Depends(login_required)):
        host = entity_links_mod.host_header_from_request(request)
        if user.is_store and not user.can_read_store(code, conn=conn, host_header=host):
            raise HTTPException(403, "门店账号仅可查看已绑定门店的数据")
        date = pick_date(conn, date)
        st = next((s for s in _store_view(conn, date)["stores"] if (s["code"] or "").casefold() == code.casefold()), None)
        if not st:
            raise HTTPException(404, "没有这家门店")
        _fmt_store(st)
        ind = []
        for k in si_mod.ORDER:
            c = st["ind"][k]
            ind.append([ex_mod.INDICATORS[k].title, c["den"], c["num"], c["rate"], f"第 {c['rank']} / {c['rank_of']}" if c["rank"] else "",
                        c["corrected"], c["ex_total"], c["ex_rule"], c["ex_noregion"], c["ex_vin"], c["pending_fix"]])
        ind.append(["常备件备库率", "", "达标" if st["spare"]["ok"] else "未达标", st["spare"]["rate"], f"第 {st['spare']['rank']}" if st["spare"]["rank"] else "", "", "", "", "", "", ""])
        name_map = recip_mod.build_name_lookup(conn=conn)
        apps = []
        for r in ex_mod.list_exemptions(conn, store=st["name"], limit=1000):
            if r["status"] == "withdrawn":
                continue
            r = mask_exemption_row(r)
            req_disp = recip_mod.resolve_person_name(r["requested_by"], username=str(r["requested_by"] or ""), name_map=name_map, fallback="") or mask_phone(r["requested_by"])
            apps.append([r["id"], ex_mod.KIND_CN.get(r["kind"], r["kind"]), ex_mod.indicator_title(r["indicator"]),
                         r["vin"], r["reason"], mask_sensitive_text(req_disp), r["requested_at"],
                         ex_mod.STATUS_CN.get(r["status"], r["status"]), r["review_comment"] or ""])
        return xl_response(f"门店指标_{st['name']}_{date}.xlsx", [
            ("指标明细", ["指标", "分母", "分子", "完成率", "全国名次", "已修正", "已剔除", "剔除：规则", "剔除：无区域", "剔除：整车", "待审批申请"], ind),
            ("本店申请", ["编号", "类型", "指标", "VIN", "理由", "申请人", "时间", "状态", "审批意见"], apps)])

    def _req_rows(rows, full: bool = True, *, name_map: dict[str, str] | None = None):
        del full
        def _who(raw):
            if not raw:
                return ""
            if name_map:
                resolved = recip_mod.resolve_person_name(raw, username=str(raw), name_map=name_map, fallback="")
                if resolved:
                    return mask_sensitive_text(resolved)
            return mask_phone(raw)

        out = []
        for r in rows:
            rr = mask_exemption_row(r)
            out.append([
                rr["id"], ex_mod.KIND_CN.get(rr["kind"], rr["kind"]), rr["vin"], ex_mod.indicator_title(rr["indicator"]),
                rr["store_name"], rr["region"] or "", rr["reason"], rr["requested_at"], ex_mod.STATUS_CN.get(rr["status"], rr["status"]),
                rr["review_comment"] or "", _who(rr["reviewed_by"]), rr["reviewed_at"] or "", rr["effective_from"] or "", rr["expires_at"] or "",
            ])
        return out
    REQ_HEADS = ["编号", "类型", "VIN", "指标", "门店", "区域", "理由", "申请时间", "状态", "审批意见", "审批人", "审批时间", "生效日期", "到期日期"]

    @app.get("/export/exemptions/mine.xlsx")
    def export_exemptions_mine(status: str = "", indicator: str = "", kind: str = "", q: str = "", region: str = "", store: str = "",
                               date_from: str = "", date_to: str = "", conn=Depends(get_conn), user=Depends(exemption_mine_required)):
        rows = _list_mine_exemptions(conn, user, status=status, indicator=indicator, kind=kind, q=q,
                                     region=region, store=store, date_from=date_from, date_to=date_to, limit=100000)
        name_map = recip_mod.build_name_lookup(conn=conn)
        title = "本店申请" if user.is_store else "我的申请"
        return xl_response(f"{title}_{datetime.now():%Y-%m-%d}.xlsx", [(title, REQ_HEADS, _req_rows(rows, True, name_map=name_map))])

    @app.get("/export/exemptions/new.xlsx")
    def export_exemption_new(indicator: str = "first_service", date: str | None = None, q: str = "", store: str = "", region: str = "",
                             conn=Depends(get_conn), user=Depends(requester_required)):
        """申请修正结果页：当前指标可申请的车辆列表 + 我的申请明细。"""
        if indicator not in ex_mod.INDICATORS:
            raise HTTPException(404)
        date = pick_date(conn, date)
        scope = ex_mod.scope_for(conn, user)
        cands = ex_mod.candidates(conn, indicator, date, scope, q=q, store=store, limit=100000, region=region)
        ds_ = BY_KEY[ex_mod.INDICATORS[indicator].ds_key]
        cols = labels_for(ds_)
        full = {}
        rn = [c["row_no"] for c in cands]
        for i in range(0, len(rn), 500):
            part = rn[i:i + 500]
            for r in conn.execute(f"SELECT row_no,{','.join(c for c, _ in cols)} FROM {ds_.table} WHERE snapshot_date=? AND row_no IN ({','.join('?' * len(part))})", (date, *part)):
                full[r["row_no"]] = mask_row(ds_, dict(r), True)
        body = [[n, *[full.get(c["row_no"], {}).get(k) for k, _ in cols], (ex_mod.KIND_CN[c["req"]["kind"]] + ex_mod.STATUS_CN[c["req"]["status"]]) if c["req"] else ""]
                for n, c in enumerate(cands, 1)]
        mine = ex_mod.list_exemptions(conn, requester=user.username, indicator=indicator, region=region, kind="exempt", limit=100000)
        name_map = recip_mod.build_name_lookup(conn=conn)
        t = ex_mod.INDICATORS[indicator].title
        return xl_response(f"申请修正结果_{t}_{date}.xlsx", [
            ("可申请车辆", ["#", *[l for _, l in cols], "已有申请"], body),
            ("我的申请明细", REQ_HEADS, _req_rows(mine, True, name_map=name_map))])

    @app.get("/export/exclusions/new.xlsx")
    def export_exclusion_new(date: str | None = None, q: str = "", store: str = "", region: str = "", conn=Depends(get_conn), user=Depends(requester_required)):
        date = pick_date(conn, date)
        scope = ex_mod.scope_for(conn, user)
        cands = ex_mod.vehicle_candidates(conn, date, scope, q=q, store=store, region=region, limit=100000)
        body = [[n, c["vin"], c["store_code"] or "", c["store_name"] or "", c["region"] or "",
                 "、".join(c["inds"]), (ex_mod.KIND_CN[c["req"]["kind"]] + ex_mod.STATUS_CN[c["req"]["status"]]) if c["req"] else ""] for n, c in enumerate(cands, 1)]
        mine = ex_mod.list_exemptions(conn, requester=user.username, region=region, kind="exclude", limit=100000)
        name_map = recip_mod.build_name_lookup(conn=conn)
        return xl_response(f"申请剔除_{date}.xlsx", [
            ("可剔除车辆", ["#", "VIN", "门店编码", "门店名称", "归属区域", "涉及指标", "已有申请"], body),
            ("我的申请明细", REQ_HEADS, _req_rows(mine, True, name_map=name_map))])

    @app.get("/export/admin/exemptions/{ex_id}.xlsx")
    def export_admin_exemption_detail(ex_id: int, conn=Depends(get_conn), user=Depends(admin_view_required)):
        r = conn.execute("SELECT * FROM exemptions WHERE id=?", (ex_id,)).fetchone()
        if not r:
            raise HTTPException(404)
        name_map = recip_mod.build_name_lookup(conn=conn)
        def _actor_label(raw):
            if not raw:
                return ""
            return mask_sensitive_text(recip_mod.resolve_person_name(raw, username=str(raw), name_map=name_map, fallback="") or mask_phone(raw))
        return xl_response(f"申请{ex_id}.xlsx", [
            ("申请", REQ_HEADS, _req_rows([dict(r)], True, name_map=name_map)),
            ("审批记录", ["时间", "操作者", "动作", "状态变化", "意见"],
             [[h["at"], _actor_label(h["actor"]), h["action"], f"{h['from_status'] or ''} → {h['to_status'] or ''}", mask_sensitive_text(h["comment"] or "")] for h in ex_mod.history(conn, ex_id)])])

    @app.get("/export/admin/users.xlsx")
    def export_admin_users(user=Depends(login_required)):
        raise HTTPException(403, _LOCAL_USER_MGMT_RETIRED)

    @app.get("/export/admin/users/{uid}/stores.xlsx")
    def export_admin_user_stores(uid: int, user=Depends(login_required)):
        raise HTTPException(403, _LOCAL_USER_MGMT_RETIRED)

    @app.get("/export/admin/exclusion-rules.xlsx")
    def export_exclusion_rules(region: str = "", conn=Depends(get_conn), user=Depends(admin_view_required)):
        snap = latest_snapshot(conn)
        reg_stores = {n.casefold() for n in stores_of(conn, region)} if region else None
        body, stores_rows = [], []
        for r in excl_mod.list_rules(conn):
            try:
                pv = excl_mod.preview(conn, r["dataset_key"], r["column_name"], r["match_type"], r["value"], snap)
            except excl_mod.RuleError:
                pv = {"matched": None}
            sts = pv.get("stores", []) or []
            if reg_stores is not None:
                sts = [x for x in sts if (x["store"] or "").casefold() in reg_stores]
            body.append([r["id"], r["dataset_key"], r["column_name"], excl_mod.MATCH_TYPES.get(r["match_type"], r["match_type"]),
                         r["value"], pv.get("matched"), pv.get("effective"), "启用" if r["enabled"] else "停用", r.get("note") or ""])
            stores_rows += [[r["id"], x["store"], x.get("rows")] for x in sts]
        return xl_response(f"剔除规则_{datetime.now():%Y-%m-%d}.xlsx", [
            ("剔除规则", ["#", "数据集", "列", "匹配", "值", "命中行", "其中计入范围内（实际剔除）", "状态", "备注"], body),
            ("命中门店", ["规则#", "门店", "行数"], stores_rows)])

    @app.get("/export/daily-history.xlsx")
    def export_daily_history(conn=Depends(get_conn), user=Depends(login_required)):
        body = [[s["snapshot_date"], s["ingested_at"] or "", daily_mod.report_filename(s["snapshot_date"])] for s in snapshots(conn)]
        return xl_response(f"历史日报清单_{datetime.now():%Y-%m-%d}.xlsx", [("历史日报", ["快照日期", "入库时间", "文件名"], body)])

    @app.get("/export/admin/spare-settings.xlsx")
    def export_spare_settings(conn=Depends(get_conn), user=Depends(admin_view_required)):
        snap = latest_snapshot(conn)
        today = datetime.now().strftime("%Y-%m-%d")
        active = spare_mod.list_for_date(conn, today if not snap or today >= snap else snap)
        items = [[it["sort_order"], it["code"], it["name"], "是" if it["counted"] else "否", it["std_qty"], it["group_label"] or ""] for it in active["items"]]
        hist = [[f"v{h['id']}", h["effective_from"], f"{h['created_at']} · {h['created_by']}", h["source"], h["n_items"], h["n_counted"], h["note"] or ""] for h in spare_mod.history(conn)]
        return xl_response(f"备件名单设置_{today}.xlsx", [
            (f"当前名单v{active['id']}", ["#", "备件号", "备件名称", "计入分母", "标准量", "分组"], items),
            ("版本历史", ["版本", "生效日期", "创建", "来源", "备件数", "计入数", "备注"], hist)])

    # ------------------------------------------------------------------ 猛士周报
    def _weekly_tab(tab: str, default: str = "months") -> str:
        return tab if tab in {"months", "quarter"} else default

    def _weekly_ctx(request, conn, user, model, *, view, tab, demo=False, msg=""):
        # view 保留旧截图链接；tab 只控制完整周报的经营数据。
        if view == "year":
            view = "quarter"
        shot = view if view in {"months", "quarter", "indicators"} else ""
        tab = _weekly_tab(tab, default="quarter" if shot == "quarter" else "months")
        st_scope = _store_scope(conn, user)
        if st_scope is not None:
            model = _filter_weekly_for_store(model, st_scope)
        can_write = not demo and not user.preview_admin
        model["can_import"] = can_write and user.role == "admin"
        commentary_keys = list((model.get("commentary") or {}).keys())
        if can_write and user.role == "admin":
            editable_regions = commentary_keys
        elif can_write and user.role == "supervisor":
            editable_regions = [r for r in commentary_keys if user.can_write_region(r, conn=conn)]
        else:
            editable_regions = []
        model["editable_regions"] = editable_regions
        model["can_edit"] = bool(editable_regions)
        return common(conn, request, None, user, need_snapshot=False, model=model, shot=shot, tab=tab, demo=demo, msg=msg)

    def _weekly_updated(week, tab, msg):
        # 导入和原因提交都是周报的子路径，相对跳转保留网关前缀。
        query = urlencode({"week": week, "tab": tab, "msg": msg})
        return RedirectResponse(f"../weekly?{query}", status_code=303)

    @app.get("/reports/weekly", response_class=HTMLResponse)
    def weekly_page(request: Request, week: str = "", view: str = "", tab: str = "", msg: str = "",
                    conn=Depends(get_conn), user=Depends(login_required)):
        try:
            model = weekly_mod.build_weekly_page(conn, week or None)
        except weekly_mod.WeeklyImportError as exc:
            raise HTTPException(400, str(exc))
        ctx = _weekly_ctx(request, conn, user, model, msg=msg, view=view, tab=tab)
        return _TPL.TemplateResponse(request, "weekly.html", ctx)

    @app.get("/reports/weekly/demo", response_class=HTMLResponse)
    def weekly_demo(request: Request, view: str = "", tab: str = "", conn=Depends(get_conn), user=Depends(login_required)):
        ctx = _weekly_ctx(request, conn, user, weekly_mod.demo_board(), view=view, tab=tab, demo=True)
        return _TPL.TemplateResponse(request, "weekly.html", ctx)

    @app.get("/reports/weekly/import", response_class=HTMLResponse)
    def weekly_import_page(request: Request, week: str = "", tab: str = "", err: str = "",
                           conn=Depends(get_conn), user=Depends(admin_required)):
        return page(request, "weekly_import.html", conn, user, week=week, tab=_weekly_tab(tab), err=err)

    @app.post("/reports/weekly/import")
    def weekly_import_submit(request: Request, kind: str = Form(""), week: str = Form(""), period_start: str = Form(""),
                             period_end: str = Form(""), as_of: str = Form(""), exported_at: str = Form(""),
                             timezone: str = Form("+08:00"), stat_type: str = Form("收款"), report_type: str = Form("日报"),
                             year: str = Form(""), quarter: str = Form(""), span: str = Form(""),
                             allow_revision: str = Form(""), tab: str = Form(""),
                             csrf: str = Form(""), file: UploadFile = File(...), conn=Depends(get_conn),
                             user=Depends(admin_required)):
        check_csrf(user, csrf)
        tab = _weekly_tab(tab)
        blob = file.file.read()
        if len(blob) > 30 * 1024 * 1024:
            return page(request, "weekly_import.html", conn, user, week=week, tab=tab, err="文件超过 30MB")
        try:
            if kind == "operation":
                weekly_mod.import_operation(
                    conn, blob, week_start=week, period_start=period_start, period_end=period_end,
                    exported_at=exported_at, timezone=timezone or "+08:00", stat_type=stat_type or "收款",
                    report_type=report_type or "日报", filename=file.filename or "", actor=user.username,
                    allow_revision=allow_revision == "1", span=span, as_of=as_of or None,
                )
            else:
                raise weekly_mod.WeeklyImportError(
                    "服务考核指标不从 DMS 主表导入。收款工单数、总产值、车辆数请导入服务经营报表，服务考核指标由系统总表自动计算。"
                )
        except (weekly_mod.WeeklyImportError, weekly_mod.SnapshotConflict, WeeklyParseError) as exc:
            return page(request, "weekly_import.html", conn, user, week=week, tab=tab, err=str(exc))
        _dispatch_report_published_notify(conn, week or period_end or period_start, report_kind="周报")
        return _weekly_updated(week, tab, "已写入周快照")

    @app.post("/reports/weekly/commentary")
    def weekly_commentary(week: str = Form(""), region: str = Form(""), body: str = Form(""), csrf: str = Form(""),
                          tab: str = Form(""), conn=Depends(get_conn), user=Depends(login_required)):
        check_csrf(user, csrf)
        if user.role not in {"admin", "supervisor"} or getattr(user, "preview_admin", ""):
            raise HTTPException(403, "只有督导或管理员可以填写原因")
        if user.is_supervisor and not user.can_write_region(region, conn=conn):
            raise HTTPException(403, "仅允许填写本所辖区域的周报原因")
        try:
            weekly_mod.save_commentary(conn, week, region, body, user.username)
        except weekly_mod.WeeklyImportError as exc:
            raise HTTPException(400, str(exc))
        return _weekly_updated(week, _weekly_tab(tab), "已保存原因")

    @app.get("/reports/weekly/imports/{import_id}/source.xlsx")
    def weekly_source(import_id: int, conn=Depends(get_conn), user=Depends(admin_required)):
        row = conn.execute("SELECT payload, source_filename FROM weekly_imports WHERE id=?", (import_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "没有这份周报原件")
        name = row["source_filename"] or f"weekly-{import_id}.xlsx"
        return Response(row["payload"], media_type=XLSX_MIME,
                        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    # ------------------------------------------------------------------ HeroClaw 通知管理（区域报表）
    _report_rules_path = (
        (Path(path).resolve().parent / "heroclaw_report_rules.json")
        if path
        else (Path(__file__).resolve().parent.parent / ".runtime" / "heroclaw_report_rules.json")
    )
    try:
        from mhero_auth.heroclaw import (
            HeroClawClient as _HCClient,
            NotifyConfigStore as _HCNotifyStore,
            build_card_action_blocks as _hc_build_card_action_blocks,
            dispatch_rule_to_recipients as _hc_dispatch_rule,
            is_heroclaw_enabled as _hc_is_enabled,
            resolve_action_link as _hc_resolve_action_link,
        )
        from mhero_auth.notify_ui import (
            build_config_payload as _hc_build_cfg,
            handle_delete_rule as _hc_del_rule,
            handle_save_rule as _hc_save_rule,
            handle_test_rule as _hc_test_rule,
            handle_toggle_rule as _hc_toggle_rule,
            render_notify_management_panel as _hc_render_panel,
            resolve_heroclaw_console_url as _hc_resolve_url,
        )

        _report_notify_store = _HCNotifyStore("report", _report_rules_path)
    except ImportError:  # pragma: no cover
        _HCClient = None
        _hc_build_card_action_blocks = None
        _report_notify_store = None
        _hc_resolve_action_link = None

    class _CardButtonsClient:
        """为 dispatch_rule_to_recipients 透传结构化 buttons 与多按钮卡片动作区。"""

        def __init__(self, inner, buttons: list[dict[str, str]]):
            self._inner = inner
            self._buttons = list(buttons or [])

        @property
        def enabled(self) -> bool:
            return bool(self._inner.enabled)

        def send(self, **kwargs):
            if self._buttons:
                kwargs["buttons"] = list(self._buttons)
                card = kwargs.get("card")
                if isinstance(card, dict) and _hc_build_card_action_blocks is not None:
                    elems = [
                        el
                        for el in (card.get("elements") or [])
                        if not (isinstance(el, dict) and el.get("tag") == "action")
                    ]
                    blocks = _hc_build_card_action_blocks(self._buttons, max_per_row=3)
                    if elems and isinstance(elems[-1], dict) and str(elems[-1].get("tag") or "").lower() == "note":
                        idx = len(elems) - 1
                        for blk in blocks:
                            elems.insert(idx, blk)
                            idx += 1
                    else:
                        elems.extend(blocks)
                    kwargs["card"] = {**card, "elements": elems}
            return self._inner.send(**kwargs)

    def _report_action_link(event_type: str = "") -> tuple[str, str]:
        base = _public_base_url()
        if event_type == "exemption_reviewed":
            default_url, default_label = f"{base}/report/exemptions/mine", "查看审批结果"
        elif event_type.startswith("exemption_"):
            default_url, default_label = f"{base}/report/admin/exemptions", "处理豁免申请"
        else:
            default_url, default_label = f"{base}/report/", "查看区域报表"
        if _hc_resolve_action_link is not None:
            try:
                return _hc_resolve_action_link(
                    "report",
                    event_type,
                    action_url=default_url,
                    action_label=default_label,
                    base_url=base,
                )
            except Exception:  # noqa: BLE001
                pass
        return default_url, default_label

    def _build_exemption_card_buttons(conn, trigger_type: str, ex_d: dict[str, Any]) -> list[dict[str, str]]:
        base = _public_base_url()
        eid = ex_d.get("id")
        if trigger_type == "exemption_submitted":
            btns: list[dict[str, str]] = []
            secret = _action_token_secret(conn)
            if eid is not None and secret and _sign_action_token is not None:
                kind_val = str(ex_d.get("kind") or "exempt")
                route_seg = "exclusions" if kind_val == "exclude" else "exemptions"
                tok_approve = _sign_action_token(secret, "exemption_approve", str(eid), extra={"kind": kind_val})
                tok_reject = _sign_action_token(secret, "exemption_reject", str(eid), extra={"kind": kind_val})
                btns.append({
                    "label": "同意",
                    "url": f"{base}/report/admin/{route_seg}/{eid}/quick-action?decision=approve&token={quote(tok_approve, safe='')}",
                    "type": "primary",
                })
                btns.append({
                    "label": "驳回",
                    "url": f"{base}/report/admin/{route_seg}/{eid}/quick-action?decision=reject&token={quote(tok_reject, safe='')}",
                    "type": "danger",
                })
            btns.append({
                "label": "查看详情",
                "url": f"{base}/report/admin/exemptions",
                "type": "default",
            })
            return btns
        if trigger_type == "exemption_reviewed":
            return [
                {"label": "查看审批结果", "url": f"{base}/report/exemptions/mine", "type": "primary"},
                {"label": "查看区域报表", "url": f"{base}/report/", "type": "default"},
            ]
        return [{"label": "查看区域报表", "url": f"{base}/report/", "type": "primary"}]

    def _can_edit_report_notify(user) -> bool:
        return bool(user and user.role == "admin" and not getattr(user, "preview_admin", ""))

    def _norm_mobile(raw: Any) -> str:
        digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
        if digits.startswith("86") and len(digits) == 13:
            digits = digits[2:]
        return digits if (len(digits) == 11 and digits.startswith("1")) else ""

    def _load_report_national_recipients(conn=None) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        for item in recip_mod.load_active_national_recipients(conn=conn):
            oid = str(item.get("open_id") or "").strip()
            ph = _norm_mobile(item.get("phone") or "")
            if not oid and not ph:
                continue
            out.append({
                "name": str(item.get("name") or "").strip() or "全国收件人",
                "phone": ph,
                "open_id": oid,
                "role": "national",
            })
        return out

    def _actor_display(user, conn=None) -> str:
        if not user:
            return "管理员"
        raw = getattr(user, "display_name", "") or getattr(user, "username", "")
        uname = getattr(user, "username", "") or ""
        if conn is None:
            c = connect(path)
            try:
                return recip_mod.resolve_person_name(raw, username=uname, conn=c, fallback="管理员")
            finally:
                c.close()
        return recip_mod.resolve_person_name(raw, username=uname, conn=conn, fallback="管理员")

    def _resolve_report_recipients(conn, trigger_type: str, ex_d: dict[str, Any] | None = None) -> list[dict[str, str]]:
        recips: list[dict[str, str]] = []
        seen_role_key: set[tuple[str, str]] = set()
        name_map = recip_mod.build_name_lookup(conn=conn)

        def _add(role: str, name: str, phone: str = "", open_id: str = "") -> None:
            ph = _norm_mobile(phone)
            oid = str(open_id or "").strip()
            key = oid or ph
            if not key or (role, key) in seen_role_key:
                return
            seen_role_key.add((role, key))
            real_name = recip_mod.resolve_person_name(
                name,
                open_id=oid,
                phone=ph,
                fallback=role,
                name_map=name_map,
            )
            recips.append({"name": real_name, "phone": ph, "open_id": oid, "role": role})

        # 1) 管理员接收人（来自活跃管理员手机号账号 + 可选环境变量 REPORTDB_ADMIN_NOTIFY_PHONES）
        for u_row in conn.execute("SELECT username, display_name FROM users WHERE role='admin' AND disabled=0").fetchall():
            ph = _norm_mobile(u_row["username"])
            if ph:
                _add("admin", u_row["display_name"] or "", phone=ph)
        for token in re.split(r"[,，;；\n]+", os.getenv("REPORTDB_ADMIN_NOTIFY_PHONES", "")):
            tok = token.strip()
            if not tok:
                continue
            if ":" in tok or "：" in tok:
                n_part, p_part = re.split(r"[:：]", tok, maxsplit=1)
                _add("admin", n_part.strip() or "管理员", phone=p_part.strip())
            else:
                _add("admin", "管理员", phone=tok)

        # 2) 全国收件人（共享「全国收件人」配置，仅启用项）
        for nat in _load_report_national_recipients(conn=conn):
            _add("national", nat["name"], phone=nat["phone"], open_id=nat["open_id"])

        # 3) 门店督导与申请提交人
        if ex_d:
            resolver = stores_mod.build_store_resolver(conn)
            st_canon = resolver(ex_d.get("store_code"), ex_d.get("store_name"), allow_name_fallback=True)
            lookup_code = st_canon["code"] if st_canon is not None else (ex_d.get("store_code") or "")
            lookup_name = st_canon["name"] if st_canon is not None else (ex_d.get("store_name") or "")
            st_row = conn.execute(
                "SELECT supervisor, supervisor_phone FROM stores WHERE code=? OR name=? LIMIT 1",
                (lookup_code, lookup_name),
            ).fetchone()
            sup_name = (st_row["supervisor"] if st_row else "") or ""
            sup_phone = _norm_mobile(st_row["supervisor_phone"] if st_row else "")

            req_user = str(ex_d.get("requested_by") or "").strip()
            app_phone = _norm_mobile(req_user)
            app_name = req_user or sup_name or "申请人"
            if req_user:
                u_app = conn.execute(
                    "SELECT username, display_name, supervisor_name FROM users WHERE username=? OR display_name=? LIMIT 1",
                    (req_user, req_user),
                ).fetchone()
                if u_app:
                    app_name = u_app["display_name"] or u_app["supervisor_name"] or app_name
                    if not app_phone:
                        app_phone = _norm_mobile(u_app["username"])
                    if not app_phone and u_app["supervisor_name"]:
                        s_app = conn.execute(
                            "SELECT supervisor_phone FROM stores WHERE supervisor=? AND supervisor_phone<>'' LIMIT 1",
                            (u_app["supervisor_name"],),
                        ).fetchone()
                        if s_app:
                            app_phone = _norm_mobile(s_app["supervisor_phone"])
            if not app_phone and sup_phone:
                app_phone = sup_phone

            if app_phone:
                _add("applicant", app_name, phone=app_phone)
            if sup_phone:
                _add("supervisor", sup_name or app_name or "督导", phone=sup_phone)
        return recips

    def _rule_matches_review_result(rule: dict[str, Any], decision_label: str) -> bool:
        rf = str((rule.get("trigger_params") or {}).get("result_filter") or "").strip()
        if not rf or ("通过" in rf and "驳回" in rf) or "全部" in rf:
            return True
        if "驳回" in rf and "通过" not in rf:
            return "驳回" in decision_label
        if "通过" in rf or "批准" in rf:
            return ("批准" in decision_label) or ("通过" in decision_label)
        if "撤销" in rf:
            return "撤销" in decision_label
        return True

    def _dispatch_report_exemption_notify(
        conn,
        trigger_type: str,
        ex_ids: list,
        *,
        actor_name: str = "",
        decision_label: str = "",
        review_note: str = "",
    ) -> None:
        if _report_notify_store is None or not ex_ids or not _hc_is_enabled():
            return
        try:
            active_rules = _report_notify_store.active_rules_for_trigger(trigger_type)
            if not active_rules:
                return
            for raw_id in ex_ids:
                eid = raw_id if isinstance(raw_id, int) else getattr(raw_id, "id", raw_id)
                ex_row = conn.execute("SELECT * FROM exemptions WHERE id=?", (eid,)).fetchone()
                if not ex_row:
                    continue
                ex_d = dict(ex_row)
                recips = _resolve_report_recipients(conn, trigger_type, ex_d)
                name_map = recip_mod.build_name_lookup(conn=conn)
                eff_decision = decision_label or ex_mod.STATUS_CN.get(ex_d.get("status") or "", "")
                applicant_disp = recip_mod.resolve_person_name(
                    ex_d.get("requested_by") or actor_name,
                    fallback=actor_name or "督导",
                    name_map=name_map,
                )
                ctx = {
                    "申请类型": ex_mod.KIND_CN.get(ex_d.get("kind") or "", "指标申请"),
                    "申请人": applicant_disp,
                    "区域": ex_d.get("region") or "",
                    "门店名称": ex_d.get("store_name") or "",
                    "指标名称": ex_mod.indicator_title(ex_d.get("indicator") or ""),
                    "业务单号": ex_d.get("vin") or str(eid),
                    "申请原因": ex_d.get("reason") or "",
                    "审批结果": eff_decision,
                    "审批意见": review_note or ex_d.get("review_comment") or "无附加说明",
                    "报表周期": ex_d.get("request_snapshot") or "",
                }
                action_url, action_label = _report_action_link(trigger_type)
                card_buttons = _build_exemption_card_buttons(conn, trigger_type, ex_d)
                hc_client = _CardButtonsClient(_HCClient("report"), card_buttons) if (_HCClient is not None and card_buttons) else None
                for rule in active_rules:
                    if trigger_type == "exemption_reviewed" and not _rule_matches_review_result(rule, eff_decision):
                        continue
                    _hc_dispatch_rule(
                        _report_notify_store,
                        rule,
                        context=ctx,
                        recipients=recips,
                        client=hc_client,
                        origin_url=action_url,
                        action_url=action_url,
                        action_label=action_label,
                        event_type=trigger_type,
                        biz_key=f"ex-{eid}",
                    )
        except Exception:  # noqa: BLE001
            pass

    def _dispatch_report_published_notify(conn, period_label: str, *, report_kind: str = "周报") -> None:
        if _report_notify_store is None or not _hc_is_enabled():
            return
        try:
            active_rules = _report_notify_store.active_rules_for_trigger("report_published")
            if not active_rules:
                return
            recips = _resolve_report_recipients(conn, "report_published", None)
            ctx = {
                "报表周期": str(period_label or ""),
                "指标名称": report_kind,
            }
            action_url, action_label = _report_action_link("report_published")
            card_buttons = [{"label": "查看区域报表", "url": action_url, "type": "primary"}]
            hc_client = _CardButtonsClient(_HCClient("report"), card_buttons) if _HCClient is not None else None
            for rule in active_rules:
                rk = str((rule.get("trigger_params") or {}).get("report_kind") or "").strip()
                if rk and "日报" in rk and "周报" not in rk and report_kind == "周报":
                    continue
                if rk and "周报" in rk and "日报" not in rk and report_kind == "日报":
                    continue
                _hc_dispatch_rule(
                    _report_notify_store,
                    rule,
                    context=ctx,
                    recipients=recips,
                    client=hc_client,
                    origin_url=action_url,
                    action_url=action_url,
                    action_label=action_label,
                    event_type="report_published",
                    biz_key=f"rpt-{report_kind}-{period_label}",
                )
        except Exception:  # noqa: BLE001
            pass

    @app.get("/notifications", response_class=HTMLResponse)
    def report_notifications_page(request: Request, conn=Depends(get_conn), user=Depends(config_view_required)):
        if _report_notify_store is None:
            raise HTTPException(503, "通知管理组件未加载")
        can_edit = _can_edit_report_notify(user)
        nat_widget = recip_mod.render_national_recipients_widget(
            can_edit=can_edit,
            items=recip_mod.national_recipients_for_ui(conn=conn),
            staff_options=recip_mod.staff_options_for_ui(conn=conn),
        )
        panel_html = _hc_render_panel(
            _report_notify_store,
            can_edit=can_edit,
            default_test_phone=_norm_mobile(user.username),
            extra_top_html=nat_widget,
        )
        return page(request, "notifications.html", conn, user, panel_html=panel_html)

    @app.get("/api/national-recipients")
    def report_national_recipients_list(conn=Depends(get_conn), user=Depends(config_view_required)):
        return JSONResponse(
            {
                "ok": True,
                "can_edit": _can_edit_report_notify(user),
                "items": recip_mod.national_recipients_for_ui(conn=conn),
                "staff_options": recip_mod.staff_options_for_ui(conn=conn),
            }
        )

    @app.post("/api/national-recipients")
    async def report_national_recipients_save(request: Request, user=Depends(config_view_required)):
        if not _can_edit_report_notify(user):
            return JSONResponse({"ok": False, "error": "当前账号无权修改全国收件人"}, status_code=403)
        payload = await request.json()
        conn = connect(path)
        try:
            actor = _actor_display(user, conn=conn)
            st, body = recip_mod.upsert_national_recipient(payload, actor=actor, conn=conn)
            if st == 200 and body.get("ok"):
                it = body.get("item") or {}
                service.audit(conn, actor, "national.save", f"{it.get('name', '')}".strip(), client_ip(request))
            return JSONResponse(body, status_code=st)
        finally:
            conn.close()

    @app.post("/api/national-recipients/{rid}/toggle")
    async def report_national_recipients_toggle(rid: str, request: Request, user=Depends(config_view_required)):
        if not _can_edit_report_notify(user):
            return JSONResponse({"ok": False, "error": "当前账号无权修改全国收件人"}, status_code=403)
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = None
        enabled = bool(payload["enabled"]) if isinstance(payload, dict) and "enabled" in payload else None
        conn = connect(path)
        try:
            actor = _actor_display(user, conn=conn)
            st, body = recip_mod.toggle_national_recipient(rid, enabled=enabled, actor=actor, conn=conn)
            if st == 200 and body.get("ok"):
                it = body.get("item") or {}
                state_lbl = "启用" if it.get("enabled") else "停用"
                service.audit(conn, actor, "national.toggle", f"{it.get('name', rid)} -> {state_lbl}", client_ip(request))
            return JSONResponse(body, status_code=st)
        finally:
            conn.close()

    @app.post("/api/national-recipients/{rid}/delete")
    @app.delete("/api/national-recipients/{rid}")
    def report_national_recipients_delete(rid: str, request: Request, user=Depends(config_view_required)):
        if not _can_edit_report_notify(user):
            return JSONResponse({"ok": False, "error": "当前账号无权修改全国收件人"}, status_code=403)
        conn = connect(path)
        try:
            actor = _actor_display(user, conn=conn)
            before = next((x for x in recip_mod.load_national_recipients_all(conn=conn) if x["id"] == rid), None)
            st, body = recip_mod.delete_national_recipient(rid, conn=conn)
            if st == 200 and body.get("ok"):
                service.audit(conn, actor, "national.delete", f"{(before or {}).get('name') or rid}", client_ip(request))
            return JSONResponse(body, status_code=st)
        finally:
            conn.close()

    @app.get("/notifications/heroclaw")
    def report_notifications_jump(request: Request, user=Depends(config_view_required)):
        host = request.headers.get("x-forwarded-host") or request.headers.get("host") or ""
        return RedirectResponse(_hc_resolve_url(host, "report"), status_code=302)

    @app.get("/api/notifications/config")
    def report_notifications_cfg(user=Depends(config_view_required)):
        if _report_notify_store is None:
            raise HTTPException(503, "通知管理组件未加载")
        return JSONResponse(
            _hc_build_cfg(
                _report_notify_store,
                can_edit=_can_edit_report_notify(user),
                default_test_phone=_norm_mobile(user.username),
            )
        )

    def _audit_report_notify(actor: str, action: str, detail: str, ip: str) -> None:
        conn = connect(path)
        try:
            service.audit(conn, actor, action, detail, ip)
        finally:
            conn.close()

    @app.post("/api/notifications/rules")
    async def report_notifications_save(request: Request, user=Depends(config_view_required)):
        if _report_notify_store is None:
            raise HTTPException(503, "通知管理组件未加载")
        payload = await request.json()
        actor = _actor_display(user)
        st, body = _hc_save_rule(
            _report_notify_store,
            payload,
            can_edit=_can_edit_report_notify(user),
            actor=actor,
        )
        if st == 200 and body.get("ok"):
            r = body.get("rule") or {}
            _audit_report_notify(actor, "notify.save", f"{r.get('id', '')} {r.get('name', '')} ({r.get('delivery_mode', '')})".strip(), client_ip(request))
        return JSONResponse(body, status_code=st)

    @app.post("/api/notifications/rules/{rule_id}/toggle")
    async def report_notifications_toggle(rule_id: str, request: Request, user=Depends(config_view_required)):
        if _report_notify_store is None:
            raise HTTPException(503, "通知管理组件未加载")
        try:
            payload = await request.json()
        except Exception:  # noqa: BLE001
            payload = None
        actor = _actor_display(user)
        st, body = _hc_toggle_rule(
            _report_notify_store,
            rule_id,
            payload,
            can_edit=_can_edit_report_notify(user),
            actor=actor,
        )
        if st == 200 and body.get("ok"):
            r = body.get("rule") or {}
            state_lbl = "启用" if r.get("enabled") else "停用"
            _audit_report_notify(actor, "notify.toggle", f"{rule_id} -> {state_lbl}", client_ip(request))
        return JSONResponse(body, status_code=st)

    @app.post("/api/notifications/rules/{rule_id}/delete")
    def report_notifications_delete(rule_id: str, request: Request, user=Depends(config_view_required)):
        if _report_notify_store is None:
            raise HTTPException(503, "通知管理组件未加载")
        actor = _actor_display(user)
        st, body = _hc_del_rule(
            _report_notify_store,
            rule_id,
            can_edit=_can_edit_report_notify(user),
            actor=actor,
        )
        if st == 200 and body.get("ok"):
            _audit_report_notify(actor, "notify.delete", f"{rule_id} ({body.get('action', '')})", client_ip(request))
        return JSONResponse(body, status_code=st)

    @app.post("/api/notifications/test")
    async def report_notifications_test(request: Request, user=Depends(config_view_required)):
        if _report_notify_store is None:
            raise HTTPException(503, "通知管理组件未加载")
        payload = await request.json()
        actor = _actor_display(user)
        st, body = _hc_test_rule(
            _report_notify_store,
            payload,
            can_edit=_can_edit_report_notify(user),
            actor=actor,
        )
        if st == 200 and body.get("ok"):
            rid = str((payload or {}).get("rule_id") or "")
            mode_lbl = "演练" if body.get("dry_run") else "测试发送"
            _audit_report_notify(actor, "notify.test", f"{rid} ({mode_lbl})", client_ip(request))
        return JSONResponse(body, status_code=st)

    return app


def main() -> int:
    import argparse

    import uvicorn

    ap = argparse.ArgumentParser(description="reportdb 只读 Web（FastAPI）")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=9013)
    ap.add_argument("--db", default="")
    args = ap.parse_args()
    uvicorn.run(create_app(args.db or None), host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
