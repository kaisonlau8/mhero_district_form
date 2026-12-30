"""友好的 403 页面（账号没有开通本系统）：BoardUI 浅色，自包含，手机友好。

render_no_access(name, system_label, hub_url, logout_url, ds_dir=None) -> str
本文件是 m-hero-auth/mhero_auth/forbidden.py 的拷贝（reportdb 读取自己的 assets/ds）；改动请两处同步。
logo / favicon 从 ds/brand/ 读取并内联为 data URI。
"""
from __future__ import annotations

import base64
import re
from functools import lru_cache
from html import escape
from pathlib import Path

DEFAULT_HUB_URL = "https://sso-after-sales.m-hero.com/"
_DS_DIR = Path(__file__).resolve().parent / "assets" / "ds"
_ICONS = ("i-lock", "i-home", "i-logout", "i-user")
_SYMBOL_RE = re.compile(r"<symbol\b[^>]*id=\"([^\"]+)\"[^>]*>.*?</symbol>", re.S)


@lru_cache(maxsize=4)
def _sprite(ds_dir: str) -> str:
    try:
        txt = (Path(ds_dir) / "sprite.svg").read_text(encoding="utf-8")
    except OSError:
        return ""
    parts = [m.group(0) for m in _SYMBOL_RE.finditer(txt) if m.group(1) in _ICONS]
    return ('<svg xmlns="http://www.w3.org/2000/svg" width="0" height="0" style="position:absolute" aria-hidden="true">'
            + "".join(parts) + "</svg>")


@lru_cache(maxsize=8)
def _brand_datauri(ds_dir: str, name: str) -> str:
    """ds/brand/<name> 内联为 data URI（文件缺失返回 ''，页面退化为纯文字）。"""
    mime = "image/png" if name.endswith(".png") else "image/x-icon"
    try:
        raw = (Path(ds_dir) / "brand" / name).read_bytes()
    except OSError:
        return ""
    return f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")


@lru_cache(maxsize=1)
def _shared_css() -> str:
    return (_DS_DIR / "antd-lite.css").read_text(encoding="utf-8")


_CSS = """
body{min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px 16px}
.card{width:100%;max-width:520px;padding:32px;text-align:center}
.logo{height:28px;width:auto;display:block;margin:0 auto 20px}
.ico{width:64px;height:64px;border-radius:var(--radius-2xl);background:var(--ant-warning-bg);color:var(--ant-warning-text);display:inline-flex;align-items:center;justify-content:center;font-size:32px}
h1{font:var(--type-title-1);margin:16px 0 8px}
.sub{color:var(--color-text-secondary);margin:0 0 4px;word-break:break-word}
.hint{color:var(--color-text-secondary);font:var(--type-body-2);margin:0 0 24px}
.who{display:inline-flex;align-items:center;gap:8px;background:var(--color-background-secondary-default);border-radius:var(--radius-full);padding:4px 12px;margin:12px 0 16px;max-width:100%}
.who span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.act{display:flex;gap:12px;justify-content:center;flex-wrap:wrap}
.act .btn{min-width:132px}
.btn.is-loading{opacity:.65;pointer-events:none;cursor:default}
.btn.is-loading::before{content:"";width:14px;height:14px;border:2px solid currentColor;border-right-color:transparent;border-radius:50%;animation:fbspin 1s linear infinite;flex:none}
@keyframes fbspin{to{transform:rotate(360deg)}}
@media (prefers-reduced-motion:reduce){.btn.is-loading::before{animation:none;border-right-color:currentColor}}
@media (max-width:480px){.card{padding:24px 16px}h1{font:var(--type-title-2)}.act{flex-direction:column}.act .btn{width:100%;min-height:44px}}
"""


def render_no_access(name: str, system_label: str, hub_url: str, logout_url: str, ds_dir: str | Path | None = None) -> str:
    ds_dir = str(ds_dir or _DS_DIR)
    n = escape(name or "", quote=True)
    who = (f'<div class="who"><svg class="ai" aria-hidden="true"><use href="#i-user"/></svg><span>当前账号：{n}</span></div>' if n else "")
    logo = _brand_datauri(ds_dir, "logo-blue.png")
    logo_html = f'<img class="logo" src="{logo}" alt="猛士" height="28">' if logo else ""
    fav = _brand_datauri(ds_dir, "icon-32.png")
    fav_html = f'<link rel="icon" type="image/png" sizes="32x32" href="{fav}">' if fav else ""
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">'
        '<title>没有访问权限</title><meta name="robots" content="noindex">'
        f'{fav_html}<meta name="theme-color" content="#ffffff">'
        f'<style>{_shared_css()}{_CSS}</style></head><body>{_sprite(ds_dir)}'
        '<main class="card" role="main" data-mhero-403="1">'
        f'{logo_html}'
        '<div class="ico"><svg class="ai" aria-hidden="true"><use href="#i-lock"/></svg></div>'
        '<h1>你的账号没有开通本系统的访问权限</h1>'
        f'{who}'
        f'<p class="sub">你还没有被授权使用「{escape(system_label)}」。</p>'
        '<p class="hint">如需使用，请联系管理员开通；也可以先回到黄页，使用你已开通的系统。</p>'
        '<div class="act">'
        f'<a class="btn p btn-primary" id="back-hub" href="{escape(hub_url, quote=True)}"><svg class="ai" aria-hidden="true"><use href="#i-home"/></svg>返回黄页</a>'
        f'<a class="btn" id="logout-link" href="{escape(logout_url, quote=True)}"><svg class="ai" aria-hidden="true"><use href="#i-logout"/></svg>退出登录</a>'
        '</div></main>'
        '<script>document.addEventListener("click",function(e){var a=e.target.closest&&e.target.closest("a.btn");'
        'if(!a||e.button||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;'
        'a.classList.add("is-loading");a.setAttribute("aria-busy","true");});</script>'
        '</body></html>')
