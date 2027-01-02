"""节点专用协议与同步协议的独立协商定义（批次 5 首轮）。

节点连接只提供经显式授权的模型推理；数据同步协议单独协商，二者互不替代。
推理帧只携带生成请求，禁止 HTTP 方法/路径/请求头或桌面系统/代码执行参数。
"""
from __future__ import annotations

from typing import Any, Iterable, Optional

NODE_PROTOCOL_INFER_V1 = "lf-node-infer/1"
SYNC_PROTOCOL_V1 = "lf-sync/1"

NODE_PROTOCOLS: tuple[str, ...] = (NODE_PROTOCOL_INFER_V1,)
SYNC_PROTOCOLS: tuple[str, ...] = (SYNC_PROTOCOL_V1,)

HEARTBEAT_ONLY_MODE = "heartbeat_only"
PAIRED_MODE = "paired"

# 允许云端通过专用推理协议发给桌面的生成参数（白名单）。
INFERENCE_PAYLOAD_KEYS = frozenset(
    {
        "messages",
        "temperature",
        "max_tokens",
        "json_mode",
        "tools",
        "tool_choice",
        "stream",
        "scene",
    }
)

# 明确禁止出现在推理帧中的旧 HTTP 隧道/桌面能力字段。
FORBIDDEN_INFERENCE_KEYS = frozenset(
    {
        "method",
        "path",
        "url",
        "headers",
        "query_params",
        "query",
        "body",
        "request",
        "http",
        "endpoint",
        "command",
        "exec",
        "execute",
        "shell",
        "system",
        "file",
        "files",
        "tool_execute",
    }
)


def _as_protocol_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    out: list[str] = []
    for item in value:
        if isinstance(item, str):
            token = item.strip()
            if token and token not in out:
                out.append(token)
    return out


def negotiate_one(client_protocols: Any, server_protocols: Iterable[str]) -> Optional[str]:
    """返回双方第一个共同协议；不修改双方列表，也不回退到旧 HTTP 协议。"""
    offered = _as_protocol_list(client_protocols)
    for candidate in server_protocols:
        if candidate in offered:
            return candidate
    return None


def negotiate_protocols(
    node_protocols: Any,
    sync_protocols: Any,
    *,
    allowed_node: Iterable[str] = NODE_PROTOCOLS,
    allowed_sync: Iterable[str] = SYNC_PROTOCOLS,
) -> dict[str, Optional[str]]:
    """节点协议与同步协议分别协商，互不降级、互不替代。"""
    return {
        "node_protocol": negotiate_one(node_protocols, allowed_node),
        "sync_protocol": negotiate_one(sync_protocols, allowed_sync),
    }


def validate_inference_payload(payload: Any) -> tuple[bool, str]:
    """校验推理 payload 只含白名单生成字段且不含 HTTP/系统执行字段。"""
    if not isinstance(payload, dict):
        return False, "推理请求体必须是对象"
    lowered = {str(key).lower() for key in payload.keys()}
    forbidden = sorted(lowered & FORBIDDEN_INFERENCE_KEYS)
    if forbidden:
        return False, f"推理协议禁止字段：{', '.join(forbidden)}"
    unknown = sorted(lowered - INFERENCE_PAYLOAD_KEYS)
    if unknown:
        return False, f"推理协议不支持字段：{', '.join(unknown)}"
    messages = payload.get("messages")
    if not isinstance(messages, list) or not messages:
        return False, "推理请求缺少 messages"
    for message in messages:
        if not isinstance(message, dict):
            return False, "messages 项必须是对象"
        if not isinstance(message.get("role"), str) or not message["role"].strip():
            return False, "messages 项缺少 role"
        if "content" not in message:
            return False, "messages 项缺少 content"
    if "stream" in payload and not isinstance(payload.get("stream"), bool):
        return False, "stream 必须是布尔值"
    if "json_mode" in payload and not isinstance(payload.get("json_mode"), bool):
        return False, "json_mode 必须是布尔值"
    if "tools" in payload and payload.get("tools") is not None and not isinstance(payload.get("tools"), list):
        return False, "tools 必须是数组"
    return True, ""


def sanitize_inference_payload(payload: Any) -> dict[str, Any]:
    """只保留白名单字段（用于云端构造下发帧前的纵深防御）。"""
    if not isinstance(payload, dict):
        raise ValueError("推理请求体必须是对象")
    ok, detail = validate_inference_payload(payload)
    if not ok:
        raise ValueError(detail)
    return {key: value for key, value in payload.items() if key in INFERENCE_PAYLOAD_KEYS}


__all__ = [
    "FORBIDDEN_INFERENCE_KEYS",
    "HEARTBEAT_ONLY_MODE",
    "INFERENCE_PAYLOAD_KEYS",
    "NODE_PROTOCOLS",
    "NODE_PROTOCOL_INFER_V1",
    "PAIRED_MODE",
    "SYNC_PROTOCOLS",
    "SYNC_PROTOCOL_V1",
    "negotiate_one",
    "negotiate_protocols",
    "sanitize_inference_payload",
    "validate_inference_payload",
]
