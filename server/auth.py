"""用户 API key 鉴权中间件与依赖项。

鉴权逻辑：
1. 公开路径（空白首页 `/`、`/health`、`/admin` 管理后台壳与 `/api/admin/*`、
   `/app` 前端静态资源等）直接放行；管理后台自行校验管理员会话 + 2FA。
2. 其余 HTTP 请求按优先级从 Header (`x-server-token`/`x-access-token`)、
   Query (`?token=...`)、Cookie (`lf_server_token`/`lf_token`) 提取访问 key。
3. 通过 admin_db 按 key 哈希查用户；禁用/不存在/已轮换的 key 一律 401。
4. 鉴权通过后把用户写入请求级 ContextVar，数据库代理、隧道、LLM 调度据此
   隔离到该用户的独立租户库/Worker/私有配置。
5. `/app` HTML 未通过鉴权时返回友好密钥录入页；API 返回 401 JSON。
6. 通过 Query 携带合法 key 访问 HTML 页面时自动植入 Cookie。
"""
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

# 免除 API key 鉴权的公开路径前缀（首页空白页、管理后台壳/接口自行鉴权、SPA 静态资源）
PUBLIC_EXACT = {
    "/",
    "/health",
    "/favicon.ico",
    "/robots.txt",
    "/auth/verify",
    "/api/relay/health",
    "/api/relay/system/version",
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


def render_token_entry_html(title: str = "访问鉴权 · LearnFlow 云端中转", error_msg: Optional[str] = None) -> str:
    """渲染美观自适应暗色/亮色的 Token 录入表单页面。"""
    error_html = (
        f'<div class="error-banner">⚠️ {error_msg}</div>'
        if error_msg
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0">
    <title>{title}</title>
    <style>
        :root {{
            color-scheme: light dark;
            --bg-color: #f8fafc;
            --card-bg: #ffffff;
            --text-main: #0f172a;
            --text-sub: #64748b;
            --border-color: #e2e8f0;
            --primary: #3b82f6;
            --primary-hover: #2563eb;
            --input-bg: #ffffff;
            --error-bg: #fef2f2;
            --error-border: #fecaca;
            --error-text: #dc2626;
            --shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.05), 0 8px 10px -6px rgba(0, 0, 0, 0.01);
        }}
        @media (prefers-color-scheme: dark) {{
            :root {{
                --bg-color: #0b1120;
                --card-bg: #1e293b;
                --text-main: #f8fafc;
                --text-sub: #94a3b8;
                --border-color: #334155;
                --primary: #3b82f6;
                --primary-hover: #60a5fa;
                --input-bg: #0f172a;
                --error-bg: #450a0a;
                --error-border: #7f1d1d;
                --error-text: #f87171;
                --shadow: 0 10px 25px -5px rgba(0, 0, 0, 0.4), 0 8px 10px -6px rgba(0, 0, 0, 0.2);
            }}
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            background: var(--bg-color);
            color: var(--text-main);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
            min-height: 100vh;
            display: flex;
            align-items: center;
            justify-content: center;
            padding: 20px;
        }}
        .card {{
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 16px;
            box-shadow: var(--shadow);
            width: 100%;
            max-width: 440px;
            padding: 36px 30px;
            text-align: center;
        }}
        .icon-circle {{
            width: 56px;
            height: 56px;
            border-radius: 16px;
            background: linear-gradient(135deg, #3b82f6, #6366f1);
            color: #ffffff;
            display: inline-flex;
            align-items: center;
            justify-content: center;
            font-size: 26px;
            margin-bottom: 20px;
            box-shadow: 0 4px 12px rgba(59, 130, 246, 0.3);
        }}
        h1 {{
            font-size: 20px;
            font-weight: 700;
            margin-bottom: 8px;
            letter-spacing: -0.02em;
        }}
        p.subtitle {{
            font-size: 13.5px;
            color: var(--text-sub);
            line-height: 1.5;
            margin-bottom: 24px;
        }}
        .error-banner {{
            background: var(--error-bg);
            border: 1px solid var(--error-border);
            color: var(--error-text);
            padding: 10px 14px;
            border-radius: 10px;
            font-size: 13px;
            margin-bottom: 18px;
            text-align: left;
        }}
        .form-group {{
            margin-bottom: 20px;
            text-align: left;
        }}
        label {{
            display: block;
            font-size: 13px;
            font-weight: 600;
            color: var(--text-main);
            margin-bottom: 6px;
        }}
        input[type="password"], input[type="text"] {{
            width: 100%;
            padding: 12px 14px;
            border: 1px solid var(--border-color);
            background: var(--input-bg);
            color: var(--text-main);
            border-radius: 10px;
            font-size: 14px;
            outline: none;
            transition: border-color 0.15s, box-shadow 0.15s;
        }}
        input:focus {{
            border-color: var(--primary);
            box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.15);
        }}
        button.btn-submit {{
            width: 100%;
            padding: 12px;
            background: var(--primary);
            color: #ffffff;
            border: none;
            border-radius: 10px;
            font-size: 14.5px;
            font-weight: 600;
            cursor: pointer;
            transition: background 0.15s;
        }}
        button.btn-submit:hover {{
            background: var(--primary-hover);
        }}
        .footer-tips {{
            margin-top: 22px;
            font-size: 12px;
            color: var(--text-sub);
            line-height: 1.6;
        }}
    </style>
</head>
<body>
    <div class="card">
        <div class="icon-circle">🔐</div>
        <h1>中转服务访问验证</h1>
        <p class="subtitle">该 LearnFlow 云端中转服务端已启用安全令牌验证，请输入访问 Token 授权此设备。</p>
        {error_html}
        <div id="client-error" class="error-banner" style="display:none;"></div>
        <form id="token-form" onsubmit="handleTokenSubmit(event)">
            <div class="form-group">
                <label for="token-input">访问令牌 (Server Token)</label>
                <input id="token-input" type="password" placeholder="粘贴管理员分配的访问 Key..." autofocus autocomplete="off" />
            </div>
            <button type="submit" class="btn-submit">立即验证并进入</button>
        </form>
        <p class="footer-tips">
            提示：访问密钥由管理员在后台创建并分配。<br/>验证通过后将在此浏览器保持免密会话。
        </p>
    </div>
    <script>
        function handleTokenSubmit(e) {{
            e.preventDefault();
            var token = document.getElementById('token-input').value.trim();
            if (!token) return;
            var errBox = document.getElementById('client-error');
            errBox.style.display = 'none';
            var btn = e.target.querySelector('button');
            if (btn) {{ btn.disabled = true; btn.textContent = '正在验证...'; }}
            // P1-2：不再把 Token 放进 URL query；经 /auth/verify 携 header 校验，
            // 成功后由服务端下发 HttpOnly Cookie，不再把长期密钥写入 localStorage
            fetch('/auth/verify', {{ method: 'POST', headers: {{ 'x-server-token': token }} }})
                .then(function (resp) {{
                    if (resp.status === 429) {{
                        throw new Error('尝试次数过多，请稍后再试');
                    }}
                    if (!resp.ok) {{
                        throw new Error(resp.status === 401 ? '访问令牌错误或已失效' : '服务端返回 HTTP ' + resp.status);
                    }}
                    try {{ localStorage.removeItem("lf_access_token"); }} catch (err) {{}}
                    window.location.reload();
                }})
                .catch(function (err) {{
                    if (btn) {{ btn.disabled = false; btn.textContent = '立即验证并进入'; }}
                    errBox.textContent = '⚠ ' + err.message;
                    errBox.style.display = 'block';
                }});
        }}
    </script>
</body>
</html>"""


def extract_token_from_scope(scope: dict) -> tuple[str, str]:
    """从 ASGI scope 提取 token。
    返回 (token, source)，source 为 'header', 'query', 'cookie' 或 ''。
    """
    headers = {k.lower(): v for k, v in scope.get("headers", [])}

    # a. Header: x-server-token 或 x-access-token
    for h_name in (b"x-server-token", b"x-access-token"):
        if h_name in headers:
            try:
                t = headers[h_name].decode("latin-1").strip()
                if t:
                    return t, "header"
            except Exception:
                pass

    # b. Query 参数: ?token=...
    query_string = scope.get("query_string", b"").decode("latin-1")
    if query_string:
        for chunk in query_string.split("&"):
            if chunk.startswith("token="):
                try:
                    val = urllib.parse.unquote(chunk[6:]).strip()
                    if val:
                        return val, "query"
                except Exception:
                    pass

    # c. Cookie: lf_server_token=... 或 lf_token=...
    cookie_header = headers.get(b"cookie", b"").decode("latin-1")
    if cookie_header:
        for item in cookie_header.split(";"):
            item = item.strip()
            for prefix in ("lf_server_token=", "lf_token="):
                if item.startswith(prefix):
                    try:
                        val = urllib.parse.unquote(item[len(prefix):]).strip()
                        if val:
                            return val, "cookie"
                    except Exception:
                        pass

    return "", ""


class AuthFailureRateLimiter:
    """按客户端 IP 限制鉴权失败次数，防止公网口令暴力枚举。"""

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


auth_rate_limiter = AuthFailureRateLimiter()


def extract_client_ip(scope: Scope) -> str:
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        return str(client[0] or "unknown")
    return "unknown"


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

        token, source = extract_token_from_scope(scope)
        user = admin_db.get_api_user_by_key(token) if token else None
        client_ip = extract_client_ip(scope)

        is_html_req = not path.startswith("/api/") and any(
            k.lower() == b"accept" and b"text/html" in v.lower()
            for k, v in scope.get("headers", [])
        )

        if not user or not user.get("enabled"):
            error_reason = "访问密钥错误或已失效" if token else "请提供访问密钥"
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

        user_id = str(user["id"])
        admin_db.touch_api_user_last_used(user_id, ip=client_ip)
        ctx_token = set_current_auth(
            {"user_id": user_id, "user_name": user.get("name", ""), "ip": client_ip}
        )
        try:
            # 若通过 Query 携带有效 key 访问页面，自动植入 Cookie 便于后续资源/API 通行
            if source == "query" and is_html_req:
                async def send_with_cookie(message):
                    if message["type"] == "http.response.start":
                        headers = list(message.get("headers", []))
                        cookie_val = (
                            f"lf_server_token={urllib.parse.quote(token)}; Path=/; "
                            "SameSite=Lax; Max-Age=2592000; HttpOnly"
                        )
                        headers.append((b"set-cookie", cookie_val.encode("latin-1")))
                        message["headers"] = headers
                    await send(message)

                await self.app(scope, receive, send_with_cookie)
            else:
                await self.app(scope, receive, send)
        finally:
            reset_current_auth(ctx_token)


def require_token(request: Request) -> bool:
    """FastAPI 依赖项：要求当前请求已通过 API key 鉴权并绑定租户用户。"""
    if not get_current_user_id():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="无效的访问密钥 (Invalid Relay Key)",
        )
    return True
