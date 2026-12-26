"""本地 AI / 沙箱执行代理调度器。

监听云端反向隧道转发过来的请求，在本地以异步形式请求本地 127.0.0.1:8420，
天然复用所有既有 API 路由、数据库事务、权限与流式 SSE 输出，
并将生成的流式响应（逐 chunk）封装为 WebSocket 消息推回云端。
"""
from __future__ import annotations

import asyncio
import base64
import codecs
import json
import logging
import posixpath
from collections.abc import Callable, Coroutine
from typing import Any
from urllib.parse import unquote

import httpx

from app.core.config import settings

logger = logging.getLogger(__name__)

# 不向本地 127.0.0.1 转发的请求头（避免触发 Host/CSRF 门禁误拒或底层传输冲突）。
# forwarded 头族必须剥离：云端前置层注入的 X-Forwarded-For 一旦透传，
# 本地 uvicorn（proxy_headers 默认放行回环来源）会采信它把请求来源改写为外部 IP，
# 导致 _AccessGuard 将回环 worker 误判为"局域网设备"而 403。
_HOP_BY_HOP_OR_SENSITIVE_HEADERS = {
    "host",
    "origin",
    "referer",
    "sec-fetch-site",
    "sec-fetch-mode",
    "sec-fetch-dest",
    "content-length",
    "x-forwarded-for",
    "x-real-ip",
    "x-forwarded-proto",
    "x-forwarded-host",
    "x-forwarded-port",
    "forwarded",
    "connection",
    "keep-alive",
    "transfer-encoding",
    "upgrade",
}

# 云端隧道回源黑名单（v0.5.2 体检 P1 建立，v0.5.8 体检 P0/P1 收口）：worker 回源
# 127.0.0.1 天然绕过 _AccessGuard（回环免令牌 + Origin/Host 被剥离），恶意/被接管
# 的中转服务器不得借隧道触达沙箱执行、应用内更新、系统备份、LLM 配置改写与
# 中转配置本身。v0.5.8：GET 的「只读豁免」废除——机密性同样要守（access-info
# 明文令牌 / relay config 明文 server_token / 设置页都属被禁面），读数据类 GET
# （courses/documents/banks/mindmaps/study/dashboard）不受影响，纯 Web 模式照常。
_RELAY_BLOCKED_PREFIXES = (
    "/api/executions",
    "/api/runtime",
    "/api/update",
    "/api/system",
    "/api/settings",
    "/api/relay",
    "/api/import",
)


def _relay_path_allowed(method: str, path: str) -> bool:
    """黑名单判定。v0.5.8 体检 P0：先按本地服务器同口径做百分号解码与点段归一化，
    再做前缀匹配——原实现用原始字符串 startswith，/api%2Fexecutions、/api/%65xecutions、
    /api//executions、/api/../api/executions 均可绕过（被接管的云端可借此触达全部被禁接口）。
    """
    del method  # GET 与写路径共用同一黑名单（机密性收口）
    decoded = unquote(path or "/")
    normalized = posixpath.normpath(decoded)
    return not normalized.lower().startswith(_RELAY_BLOCKED_PREFIXES)


_TEXT_CONTENT_TYPES = (
    "text/",
    "application/json",
    "application/javascript",
    "application/xml",
    "application/x-ndjson",
)
_BINARY_CONTENT_PREFIXES = (
    "image/",
    "audio/",
    "video/",
    "font/",
    "application/octet-stream",
    "application/pdf",
    "application/zip",
    "application/vnd.",
    "application/x-zip",
    "application/gzip",
)


def _is_binary_content_type(content_type: str) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if not ct:
        return False
    if ct.startswith(_BINARY_CONTENT_PREFIXES):
        return True
    if ct.startswith(_TEXT_CONTENT_TYPES) or ct.endswith(("+json", "+xml")):
        return False
    return False


async def handle_relay_request(
    send_fn: Callable[[dict[str, Any]], Coroutine[Any, Any, None]],
    message: dict[str, Any],
) -> None:
    """处理单条由云端转发而来的请求消息并流式回传结果。

    消息结构：
    {
        "type": "request",
        "request_id": "...",
        "method": "POST" | "GET" | ...,
        "path": "/api/...",
        "headers": {...},
        "query_params": {...},
        "body": ...
    }
    """
    request_id = message.get("request_id")
    if not request_id:
        logger.warning("收到缺少 request_id 的请求消息: %s", message)
        return

    method = (message.get("method") or "GET").upper()
    path = message.get("path") or "/"
    if not path.startswith("/"):
        path = "/" + path

    if not _relay_path_allowed(method, path):
        logger.warning("拒绝隧道回源黑名单请求: id=%s %s %s", request_id, method, path)
        await send_fn({
            "type": "chunk",
            "request_id": request_id,
            "data": '{"detail":"该接口不允许经云端隧道调用"}',
        })
        await send_fn({"type": "end", "request_id": request_id, "status_code": 403, "headers": {"content-type": "application/json"}})
        return

    raw_headers = message.get("headers") or {}
    query_params = message.get("query_params") or None
    raw_body = message.get("body")

    # 规范化并清洗转发请求头
    clean_headers: dict[str, str] = {}
    for k, v in raw_headers.items():
        if k.lower() not in _HOP_BY_HOP_OR_SENSITIVE_HEADERS:
            clean_headers[k] = str(v)
    clean_headers["x-learnflow-relayed"] = "true"

    # 处理请求体（支持云端 tunnel 的 is_body_b64 二进制透传）
    content: bytes | None = None
    json_data: Any = None
    is_body_b64 = bool(message.get("is_body_b64"))
    if raw_body is not None:
        if is_body_b64 and isinstance(raw_body, str):
            content = base64.b64decode(raw_body)
        elif isinstance(raw_body, (dict, list)):
            json_data = raw_body
        elif isinstance(raw_body, str):
            content = raw_body.encode("utf-8")
        elif isinstance(raw_body, bytes):
            content = raw_body

    local_base_url = f"http://127.0.0.1:{settings.port}"
    logger.info(
        "Relay worker 开始执行云端请求: id=%s %s %s",
        request_id,
        method,
        path,
    )

    # 针对 AI 长文本生成设置足够长的超时时间（300秒），连接阶段 10 秒
    timeout = httpx.Timeout(timeout=300.0, connect=10.0)

    try:
        # trust_env=False：绝不读取代理环境变量，防止本地系统代理（Clash 等）劫持
        # worker 对 127.0.0.1:8420 的内部回源请求（与 v0.4.71 websockets proxy=None 同理）
        async with httpx.AsyncClient(base_url=local_base_url, timeout=timeout, trust_env=False) as client:
            req = client.build_request(
                method=method,
                url=path,
                headers=clean_headers,
                params=query_params,
                content=content,
                json=json_data,
            )
            resp = await client.send(req, stream=True)

            logger.info(
                "Relay worker 收到本地响应状态: id=%s status=%s",
                request_id,
                resp.status_code,
            )

            # 逐 chunk 流式读取并实时推送回云端（文本走增量 UTF-8，二进制走 base64 + is_base64=True）
            try:
                binary_mode = _is_binary_content_type(resp.headers.get("content-type", ""))
                decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
                async for chunk in resp.aiter_bytes():
                    if not chunk:
                        continue
                    if binary_mode:
                        await send_fn({
                            "type": "chunk",
                            "request_id": request_id,
                            "data": base64.b64encode(chunk).decode("ascii"),
                            "is_base64": True,
                        })
                        continue
                    try:
                        chunk_str = decoder.decode(chunk)
                    except UnicodeDecodeError:
                        buffered, _ = decoder.getstate()
                        binary_mode = True
                        raw_bytes = (buffered or b"") + chunk
                        await send_fn({
                            "type": "chunk",
                            "request_id": request_id,
                            "data": base64.b64encode(raw_bytes).decode("ascii"),
                            "is_base64": True,
                        })
                        continue
                    if chunk_str:
                        await send_fn({
                            "type": "chunk",
                            "request_id": request_id,
                            "data": chunk_str,
                        })
                if not binary_mode:
                    try:
                        tail_str = decoder.decode(b"", final=True)
                    except UnicodeDecodeError:
                        buffered, _ = decoder.getstate()
                        if buffered:
                            await send_fn({
                                "type": "chunk",
                                "request_id": request_id,
                                "data": base64.b64encode(buffered).decode("ascii"),
                                "is_base64": True,
                            })
                    else:
                        if tail_str:
                            await send_fn({
                                "type": "chunk",
                                "request_id": request_id,
                                "data": tail_str,
                            })
            finally:
                await resp.aclose()

            # 发送流结束标记
            resp_headers = {
                k: v
                for k, v in resp.headers.items()
                if k.lower() not in {"transfer-encoding", "content-length", "connection"}
            }
            await send_fn({
                "type": "end",
                "request_id": request_id,
                "status_code": resp.status_code,
                "headers": resp_headers,
            })
            logger.info("Relay worker 执行完成: id=%s", request_id)

    except asyncio.CancelledError:
        logger.info("Relay worker 任务被取消: id=%s", request_id)
        await send_fn({
            "type": "error",
            "request_id": request_id,
            "detail": "本地任务已被取消",
            "status_code": 499,
        })
        raise
    except Exception as exc:
        logger.exception("Relay worker 执行本地调用异常: id=%s, err=%s", request_id, exc)
        await send_fn({
            "type": "error",
            "request_id": request_id,
            "detail": f"本地执行异常: {exc}",
            "status_code": 500,
        })
