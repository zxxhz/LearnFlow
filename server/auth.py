"""用户 API key 鉴权中间件与依赖项。

鉴权逻辑：
1. 公开路径（公开首页 `/`、`/health`、`/admin` 管理后台壳与 `/api/admin/*`、
   `/app` 前端静态资源等）直接放行；管理后台自行校验管理员会话 + 2FA。
2. 其余 HTTP 请求按优先级从 Header (`x-server-token`/`x-access-token`)、
   Query (`?token=...`)、Cookie (`lf_server_token`/`lf_token`) 提取访问 key。
3. 通过 admin_db 按 key 哈希查用户；禁用/不存在/已轮换的 key 一律 401。
4. 鉴权通过后把用户写入请求级 ContextVar，数据库代理、隧道、LLM 调度据此
   隔离到该用户的独立租户库/Worker/私有配置。
5. `/app` HTML 未通过鉴权时返回友好密钥录入页；API 返回 401 JSON。
6. 通过 Query 携带合法 key 访问 HTML 页面时自动植入 Cookie。
"""
import html
import secrets
import threading
import time
import urllib.parse
from collections import deque
from typing import Optional

from fastapi import HTTPException, Request, status
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp, Receive, Scope, Send

from server.admin_db import admin_db
from server.config import settings
from server.tenancy import get_current_user_id, reset_current_auth, set_current_auth
from server.tenant_activity import tenant_activity

# 免除 API key 鉴权的公开路径前缀（公开首页、管理后台壳/接口自行鉴权、SPA 静态资源）
PUBLIC_EXACT = {
    "/",
    "/health",
    "/favicon.ico",
    "/favicon.svg",
    "/robots.txt",
    "/auth/verify",
    "/auth/logout",
    "/app",
    "/api/relay/health",
    "/api/relay/system/version",
    "/api/relay/device/me",
    "/api/relay/device/chat/completions",
    "/admin",
    "/admin/",
}

PUBLIC_PREFIXES = (
    "/admin/assets/",
    "/app/assets/",
    "/app/icons/",
    "/assets/",
    "/icons/",
    "/static/",
)

# 仍免鉴权的静态白名单文件（含 SPA 子路径下常见文件）
STATIC_EXEMPT_FILES = {
    "/favicon.ico",
    "/favicon.svg",
    "/apple-touch-icon.png",
    "/manifest.webmanifest",
    "/manifest.json",
    "/sw.js",
    "/robots.txt",
    "/app/favicon.ico",
    "/app/favicon.svg",
    "/app/apple-touch-icon.png",
    "/app/manifest.webmanifest",
    "/app/manifest.json",
    "/app/sw.js",
}


def render_token_entry_html(title: str = "访问验证 · LearnFlow", error_msg: Optional[str] = None) -> str:
    """渲染浅色访问密钥录入页面（系统暗色模式下也保持浅色）。"""
    safe_title = html.escape(title)
    alert_icon = (
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="9"/>'
        '<line x1="12" y1="8" x2="12" y2="12.5"/>'
        '<line x1="12" y1="16" x2="12.01" y2="16"/>'
        '</svg>'
    )
    error_html = (
        f'<div class="error-banner" role="alert">{alert_icon}<span>{html.escape(error_msg)}</span></div>'
        if error_msg
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="robots" content="noindex,nofollow">
    <link rel="icon" type="image/svg+xml" href="/favicon.svg">
    <title>{safe_title}</title>
    <style>
        :root {{
            color-scheme: light;
            --bg: #f8fafc;
            --card: #ffffff;
            --text: #0f172a;
            --text-2: #334155;
            --muted: #64748b;
            --border: #e2e8f0;
            --border-strong: #cbd5e1;
            --accent: #4f46e5;
            --accent-hover: #4338ca;
            --accent-soft: #eef2ff;
            --accent-border: #e0e7ff;
            --error-bg: #fef2f2;
            --error-border: #fecaca;
            --error-text: #b91c1c;
            --mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        ::selection {{ background: rgba(79, 70, 229, 0.14); color: #1e1b4b; }}
        html, body {{ min-height: 100%; }}
        body {{
            background: radial-gradient(ellipse 72% 60% at 50% 0%, #f1f5ff 0%, var(--bg) 56%);
            color: var(--text);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, "PingFang SC", "Microsoft YaHei", sans-serif;
            -webkit-font-smoothing: antialiased;
            min-height: 100vh;
            min-height: 100dvh;
            display: grid;
            place-items: center;
            padding: 24px 16px;
        }}
        .shell {{
            width: 100%;
            max-width: 420px;
        }}
        .brand-row {{
            display: flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
            margin-bottom: 20px;
            color: var(--text);
            font-size: 16px;
            font-weight: 700;
            letter-spacing: -0.02em;
        }}
        .brand-mark {{
            width: 28px;
            height: 28px;
            border-radius: 8px;
            background: var(--accent);
            color: #ffffff;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            box-shadow: 0 2px 6px rgba(79, 70, 229, 0.28);
        }}
        .brand-mark svg {{ width: 16px; height: 16px; }}
        .card {{
            background: var(--card);
            border: 1px solid var(--border);
            border-radius: 16px;
            box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04), 0 12px 32px rgba(15, 23, 42, 0.06);
            padding: 32px 28px 28px;
        }}
        .card-head {{
            text-align: center;
            margin-bottom: 24px;
        }}
        .icon-badge {{
            width: 48px;
            height: 48px;
            border-radius: 14px;
            background: var(--accent-soft);
            border: 1px solid var(--accent-border);
            color: var(--accent);
            display: inline-flex;
            align-items: center;
            justify-content: center;
            margin-bottom: 16px;
        }}
        .icon-badge svg {{ width: 22px; height: 22px; }}
        h1 {{
            font-size: 20px;
            font-weight: 700;
            color: var(--text);
            letter-spacing: -0.02em;
            line-height: 1.3;
            margin-bottom: 6px;
        }}
        p.subtitle {{
            font-size: 13.5px;
            color: var(--muted);
            line-height: 1.55;
        }}
        .error-banner {{
            display: flex;
            align-items: flex-start;
            gap: 8px;
            background: var(--error-bg);
            border: 1px solid var(--error-border);
            color: var(--error-text);
            padding: 10px 12px;
            border-radius: 10px;
            font-size: 13px;
            line-height: 1.45;
            margin-bottom: 16px;
            word-break: break-word;
        }}
        .error-banner svg {{
            width: 16px;
            height: 16px;
            flex-shrink: 0;
            margin-top: 2px;
        }}
        .error-banner[hidden] {{ display: none; }}
        .form-group {{
            margin-bottom: 18px;
        }}
        label {{
            display: block;
            font-size: 13px;
            font-weight: 600;
            color: var(--text-2);
            margin-bottom: 7px;
        }}
        .input-wrap {{
            position: relative;
            display: flex;
            align-items: center;
        }}
        .input-wrap input {{
            width: 100%;
            padding: 11px 92px 11px 13px;
            border: 1px solid var(--border-strong);
            background: var(--card);
            color: var(--text);
            border-radius: 10px;
            font-family: var(--mono);
            font-size: 14px;
            line-height: 1.4;
            outline: none;
            transition: border-color 0.15s ease, box-shadow 0.15s ease;
        }}
        .input-wrap input::placeholder {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", sans-serif;
            color: #94a3b8;
        }}
        .input-wrap input:focus {{
            border-color: var(--accent);
            box-shadow: 0 0 0 3px rgba(79, 70, 229, 0.15);
        }}
        .input-wrap input:focus-visible {{ outline: none; }}
        .input-actions {{
            position: absolute;
            right: 6px;
            display: inline-flex;
            align-items: center;
            gap: 2px;
        }}
        .paste-btn {{
            height: 28px;
            padding: 0 8px;
            border: 1px solid var(--border);
            border-radius: 6px;
            background: #f8fafc;
            color: var(--text-2);
            font: inherit;
            font-size: 12px;
            font-weight: 500;
            cursor: pointer;
            transition: color 0.15s ease, background-color 0.15s ease, border-color 0.15s ease;
        }}
        .paste-btn:hover {{ color: var(--accent); border-color: var(--accent-border); background: var(--accent-soft); }}
        .paste-btn:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 1px; }}
        .toggle-vis {{
            width: 30px;
            height: 30px;
            border: none;
            border-radius: 7px;
            background: transparent;
            color: var(--muted);
            display: inline-flex;
            align-items: center;
            justify-content: center;
            cursor: pointer;
            transition: color 0.15s ease, background-color 0.15s ease;
        }}
        .toggle-vis:hover {{ color: var(--text); background: #f1f5f9; }}
        .toggle-vis:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 1px; }}
        .toggle-vis svg {{ width: 17px; height: 17px; }}
        button.btn-submit {{
            width: 100%;
            padding: 11px 16px;
            background: var(--accent);
            color: #ffffff;
            border: none;
            border-radius: 10px;
            font: inherit;
            font-size: 14px;
            font-weight: 600;
            cursor: pointer;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            gap: 8px;
            box-shadow: 0 1px 2px rgba(79, 70, 229, 0.25);
            transition: background-color 0.15s ease, box-shadow 0.15s ease;
        }}
        button.btn-submit:hover {{ background: var(--accent-hover); }}
        button.btn-submit:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
        button.btn-submit:disabled {{ opacity: 0.6; cursor: not-allowed; }}
        .footer-tips {{
            margin-top: 18px;
            text-align: center;
            font-size: 12px;
            color: var(--muted);
            line-height: 1.55;
        }}
        @media (forced-colors: active) {{
            .card {{ border-color: CanvasText; }}
            .icon-badge, .brand-mark {{ border: 1px solid CanvasText; }}
            .input-wrap input:focus-visible {{ outline: 2px solid Highlight; outline-offset: 2px; }}
        }}
        @media (max-width: 420px) {{
            .card {{ padding: 26px 20px 22px; }}
        }}
    </style>
</head>
<body>
    <main class="shell">
        <div class="brand-row">
            <span class="brand-mark" aria-hidden="true">
                <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
                    <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20"/>
                    <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z"/>
                </svg>
            </span>
            <span>LearnFlow</span>
        </div>
        <section class="card">
            <div class="card-head">
                <div class="icon-badge" aria-hidden="true">
                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">
                        <circle cx="8" cy="15" r="4"/>
                        <path d="M10.85 12.15 19 4"/>
                        <path d="M18 5l2 2"/>
                        <path d="M15 8l2 2"/>
                    </svg>
                </div>
                <h1>中转服务访问验证</h1>
                <p class="subtitle">验证通过后，将在当前浏览器保持登录状态。</p>
            </div>
            {error_html}
            <div id="client-error" class="error-banner" role="alert" hidden>
                {alert_icon}
                <span id="client-error-text"></span>
            </div>
            <form id="token-form">
                <div class="form-group">
                    <label for="token-input">访问密钥</label>
                    <div class="input-wrap">
                        <input id="token-input" type="password" placeholder="粘贴 lfk_ 开头的访问密钥" autofocus autocomplete="off" spellcheck="false" />
                        <div class="input-actions">
                            <button type="button" id="paste-btn" class="paste-btn" aria-label="从剪贴板粘贴密钥">粘贴</button>
                            <button type="button" id="toggle-vis" class="toggle-vis" aria-label="显示密钥" aria-pressed="false">
                                <svg id="eye-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                                    <path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/>
                                    <circle cx="12" cy="12" r="3"/>
                                </svg>
                            </button>
                        </div>
                    </div>
                </div>
                <button type="submit" id="submit-btn" class="btn-submit">验证并进入应用</button>
            </form>
        </section>
        <p class="footer-tips">访问密钥由管理员在管理后台创建并分配。</p>
    </main>
    <script>
        (function () {{
            var form = document.getElementById('token-form');
            var input = document.getElementById('token-input');
            var btn = document.getElementById('submit-btn');
            var errBox = document.getElementById('client-error');
            var errText = document.getElementById('client-error-text');
            var toggle = document.getElementById('toggle-vis');
            var pasteBtn = document.getElementById('paste-btn');
            var eyeIcon = document.getElementById('eye-icon');
            var eyeOpen = '<path d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/>';
            var eyeOff = '<path d="M10.6 10.6a2 2 0 1 0 2.8 2.8"/><path d="M9.9 4.2A10.6 10.6 0 0 1 12 4c6.5 0 10 8 10 8a17.6 17.6 0 0 1-2.8 4"/><path d="M6.6 6.6C3.9 8.5 2 12 2 12s3.5 8 10 8a9.8 9.8 0 0 0 5.4-1.6"/><line x1="2" y1="2" x2="22" y2="22"/>';

            if (pasteBtn && input) {{
                pasteBtn.addEventListener('click', function () {{
                    if (!navigator.clipboard || !navigator.clipboard.readText) {{
                        showErr('当前浏览器不支持快捷粘贴，请手动长按或按 Ctrl+V 粘贴');
                        input.focus();
                        return;
                    }}
                    navigator.clipboard.readText()
                        .then(function (txt) {{
                            var v = (txt || '').trim();
                            if (!v) {{
                                showErr('剪贴板为空');
                                return;
                            }}
                            errBox.hidden = true;
                            input.value = v;
                            input.focus();
                        }})
                        .catch(function () {{
                            showErr('未能读取剪贴板权限，请直接粘贴到输入框');
                            input.focus();
                        }});
                }});
            }}

            if (toggle && input && eyeIcon) {{
                toggle.addEventListener('click', function () {{
                    var show = input.type === 'password';
                    input.type = show ? 'text' : 'password';
                    toggle.setAttribute('aria-pressed', show ? 'true' : 'false');
                    toggle.setAttribute('aria-label', show ? '隐藏密钥' : '显示密钥');
                    eyeIcon.innerHTML = show ? eyeOff : eyeOpen;
                    input.focus();
                }});
            }}

            function showErr(msg) {{
                errText.textContent = msg;
                errBox.hidden = false;
            }}

            form.addEventListener('submit', function (e) {{
                e.preventDefault();
                var token = input.value.trim();
                if (!token) {{
                    showErr('请输入访问密钥');
                    input.focus();
                    return;
                }}
                errBox.hidden = true;
                btn.disabled = true;
                btn.textContent = '验证中…';
                // P1-2：不再把 Token 放进 URL query；经 /auth/verify 携 header 校验，
                // 成功后由服务端下发 HttpOnly Cookie，不再把长期密钥写入 localStorage
                fetch('/auth/verify', {{ method: 'POST', headers: {{ 'x-server-token': token }} }})
                    .then(function (resp) {{
                        if (resp.status === 429) {{
                            throw new Error('尝试次数过多，请稍后再试');
                        }}
                        if (!resp.ok) {{
                            throw new Error(resp.status === 401 ? '访问密钥错误或已失效' : '服务端返回 HTTP ' + resp.status);
                        }}
                        try {{ localStorage.removeItem('lf_access_token'); }} catch (err) {{}}
                        window.location.reload();
                    }})
                    .catch(function (err) {{
                        btn.disabled = false;
                        btn.textContent = '验证并进入应用';
                        showErr(err && err.message ? err.message : '验证失败，请稍后重试');
                    }});
            }});
        }})();
    </script>
</body>
</html>"""


USER_SESSION_COOKIE = "lf_user_session"
LEGACY_USER_COOKIES = ("lf_server_token", "lf_token")
USER_SESSION_TTL_SECONDS = 2592000
CSRF_REJECTED_BODY = {"code": "CSRF_REJECTED", "detail": "跨站请求已被拒绝"}


def extract_header_api_key(scope: dict) -> str:
    """仅从 Header（x-server-token / x-access-token）提取原始 API key。"""
    headers = {k.lower(): v for k, v in scope.get("headers", [])}
    for h_name in (b"x-server-token", b"x-access-token"):
        if h_name in headers:
            try:
                t = headers[h_name].decode("latin-1").strip()
                if t:
                    return t
            except Exception:
                pass
    return ""


def extract_token_from_scope(scope: dict) -> tuple[str, str]:
    """兼容旧调用：凭据通道分离后仅接受 Header API key，返回 (token, 'header'|'')。"""
    token = extract_header_api_key(scope)
    if token:
        return token, "header"
    return "", ""


def _scope_cookie_map(scope: dict) -> dict[str, str]:
    headers = {k.lower(): v for k, v in scope.get("headers", [])}
    raw = headers.get(b"cookie", b"").decode("latin-1")
    out: dict[str, str] = {}
    if not raw:
        return out
    for item in raw.split(";"):
        if "=" not in item:
            continue
        name, val = item.split("=", 1)
        key = name.strip()
        if key and key not in out:
            out[key] = urllib.parse.unquote(val.strip())
    return out


def _has_legacy_query_token(scope: dict) -> bool:
    query_string = scope.get("query_string", b"").decode("latin-1")
    if not query_string:
        return False
    for chunk in query_string.split("&"):
        if chunk.startswith("token="):
            return True
    return False


def resolve_request_auth(scope: dict, client_ip: str) -> tuple[Optional[dict], bool]:
    """按通道分离规则解析请求凭据。

    返回 (auth_context, submitted_invalid_credential)。
    1. Header API key -> auth_via='api_key'
    2. Cookie lf_user_session -> auth_via='session_cookie'
    旧版 Cookie（lf_server_token/lf_token）与 ?token= 不再作为有效凭据，
    仅用于判定「已提交失效凭据」。
    """
    header_key = extract_header_api_key(scope)
    if header_key:
        user = admin_db.get_api_user_by_key(header_key)
        if user and user.get("enabled") and not user.get("deleting", False):
            try:
                session_gen = int(user.get("session_gen", 1))
            except (TypeError, ValueError):
                session_gen = 1
            return {
                "user_id": str(user["id"]),
                "user_name": str(user.get("name", "")),
                "session_gen": session_gen,
                "auth_via": "api_key",
                "ip": client_ip,
            }, False
        return None, True

    cookies = _scope_cookie_map(scope)
    if USER_SESSION_COOKIE in cookies:
        sess = admin_db.get_active_user_session(cookies.get(USER_SESSION_COOKIE, ""))
        if sess:
            return {
                "user_id": str(sess["user_id"]),
                "user_name": str(sess.get("user_name") or ""),
                "session_gen": int(sess.get("session_gen") or 0),
                "auth_via": "session_cookie",
                "ip": client_ip,
            }, False
        return None, True

    if any(name in cookies for name in LEGACY_USER_COOKIES):
        return None, True
    if _has_legacy_query_token(scope):
        return None, True
    return None, False


def _effective_request_origin(scope: dict) -> Optional[tuple[str, str, int]]:
    """请求有效 (scheme, host, port)：scheme 复用统一可信代理 HTTPS 判断。"""
    try:
        from server.proxy_trust import is_https_from_scope

        https = is_https_from_scope(scope)
        scheme = "https" if https else (str(scope.get("scheme") or "http").lower())
    except Exception:
        scheme = "https" if str(scope.get("scheme") or "").lower() == "https" else "http"
    if scheme not in ("http", "https"):
        scheme = "http"
    headers = {k.lower(): v for k, v in scope.get("headers", [])}
    host_header = headers.get(b"host", b"").decode("latin-1").strip()
    if not host_header:
        server = scope.get("server")
        if isinstance(server, (list, tuple)) and len(server) >= 2:
            host_header = f"{server[0]}:{server[1]}"
    if not host_header:
        return None
    try:
        parsed = urllib.parse.urlsplit(f"//{host_header}")
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return scheme, host, int(port)


def _parse_origin_tuple(value: str) -> Optional[tuple[str, str, int]]:
    raw = (value or "").strip()
    if not raw or raw.lower() == "null":
        return None
    try:
        parsed = urllib.parse.urlsplit(raw)
    except Exception:
        return None
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").lower()
    if not host:
        return None
    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    return scheme, host, int(port)


def csrf_same_origin_ok(scope: dict) -> bool:
    """session_cookie 非安全方法 / 登出的同源 CSRF 校验。"""
    headers = {k.lower(): v for k, v in scope.get("headers", [])}
    if b"sec-fetch-site" in headers:
        try:
            site = headers[b"sec-fetch-site"].decode("latin-1").strip().lower()
        except Exception:
            site = ""
        if site not in ("same-origin", "none"):
            return False
    origin = headers.get(b"origin", b"").decode("latin-1").strip()
    referer = headers.get(b"referer", b"").decode("latin-1").strip()
    source = origin or referer
    if not source:
        return False
    req_origin = _effective_request_origin(scope)
    src_origin = _parse_origin_tuple(source)
    if not req_origin or not src_origin:
        return False
    return req_origin == src_origin


def csrf_rejected_response() -> JSONResponse:
    return JSONResponse(status_code=403, content=dict(CSRF_REJECTED_BODY))


class FailureRateLimiter:
    """按给定键限制失败次数，防止暴力枚举。"""

    def __init__(self, max_failures: int = 10, window_seconds: float = 60.0):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, q: deque[float], now: float) -> None:
        cutoff = now - self.window_seconds
        while q and q[0] < cutoff:
            q.popleft()

    def is_blocked(self, client_ip: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._failures.get(client_ip)
            if not q:
                return False
            self._prune(q, now)
            if not q:
                self._failures.pop(client_ip, None)
                return False
            return len(q) >= self.max_failures

    def record_failure(self, client_ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            if len(self._failures) >= 4096 and client_ip not in self._failures:
                oldest_ip = next(iter(self._failures))
                self._failures.pop(oldest_ip, None)
            q = self._failures.setdefault(client_ip, deque())
            self._prune(q, now)
            q.append(now)

    def reset(self, client_ip: str) -> None:
        with self._lock:
            self._failures.pop(client_ip, None)

    def clear(self) -> None:
        with self._lock:
            self._failures.clear()


AuthFailureRateLimiter = FailureRateLimiter
auth_rate_limiter = FailureRateLimiter()


def extract_client_ip(scope: Scope) -> str:
    from server.proxy_trust import client_ip_from_scope

    return client_ip_from_scope(scope)


def _is_public_path(path: str) -> bool:
    if path in PUBLIC_EXACT or path in STATIC_EXEMPT_FILES:
        return True
    if path == "/api/admin" or path.startswith("/api/admin/"):
        return True
    if path == "/admin" or path.startswith("/admin/"):
        return True
    if any(path.startswith(prefix) for prefix in PUBLIC_PREFIXES):
        return True
    return False


class RelayAuthMiddleware:
    """纯 ASGI 用户 API key 鉴权中间件（按 key 解析出租户用户）。

    不采用 BaseHTTPMiddleware，保障流式响应（SSE、WebSocket）无缓冲损耗。
    管理后台接口由独立的管理员会话依赖鉴权，不在此处校验。
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        # WebSocket 由 /ws/relay 端点自行鉴权并绑定用户
        if scope["type"] == "websocket":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        method = scope.get("method", "GET").upper()
        if method == "OPTIONS" or _is_public_path(path):
            await self.app(scope, receive, send)
            return

        client_ip = extract_client_ip(scope)
        auth_ctx, submitted_invalid = resolve_request_auth(scope, client_ip)

        is_html_req = not path.startswith("/api/") and any(
            k.lower() == b"accept" and b"text/html" in v.lower()
            for k, v in scope.get("headers", [])
        )

        # 能力查询复用普通凭据解析，只有此 GET 允许未认证访问。
        if method == "GET" and path == "/api/capabilities":
            state = scope.setdefault("state", {})
            state["lf_capabilities_auth"] = (
                "authenticated"
                if auth_ctx
                else ("expired" if submitted_invalid else "anonymous")
            )
            if not auth_ctx:
                await self.app(scope, receive, send)
                return

        if not auth_ctx:
            error_reason = "访问密钥错误或已失效" if submitted_invalid else "请提供访问密钥"
            if is_html_req:
                resp = HTMLResponse(
                    status_code=401,
                    content=render_token_entry_html(error_msg=error_reason),
                    headers={
                        # P3-2：鉴权页含内联 JS，CSP 需放开 unsafe-inline 并自带
                        # 头部（外层 SecurityHeadersMiddleware 对已有 CSP 不覆盖）
                        "Content-Security-Policy": (
                            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                            "style-src 'self' 'unsafe-inline'; img-src 'self' data:"
                        ),
                        "X-Content-Type-Options": "nosniff",
                        "Referrer-Policy": "no-referrer",
                        "X-Frame-Options": "DENY",
                    },
                )
            else:
                resp = JSONResponse(
                    status_code=401,
                    content={"detail": f"{error_reason}，未通过中转鉴权", "authenticated": False},
                )
            await resp(scope, receive, send)
            return

        if auth_ctx.get("auth_via") == "session_cookie" and method not in ("GET", "HEAD", "OPTIONS"):
            if not csrf_same_origin_ok(scope):
                resp = csrf_rejected_response()
                await resp(scope, receive, send)
                return

        user_id = str(auth_ctx["user_id"])
        admin_db.touch_api_user_last_used(user_id, ip=client_ip)
        ctx_token = set_current_auth(auth_ctx)
        tenant_activity.enter(user_id)
        try:
            await self.app(scope, receive, send)
        finally:
            tenant_activity.leave(user_id)
            reset_current_auth(ctx_token)


def require_token(request: Request) -> bool:
    """FastAPI 依赖项：要求当前请求已通过 API key 鉴权并绑定租户用户。"""
    if not get_current_user_id():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效的访问密钥 (Invalid Relay Key)",
        )
    return True
