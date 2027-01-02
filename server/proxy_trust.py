"""可信代理链解析：统一来源 IP 与 HTTPS 判断。

默认不信任任何转发头（即使对端是回环/私网地址），避免伪造 X-Forwarded-* 绕过限流
或让 Cookie 误带 Secure。仅当直接对端命中显式配置的 TRUSTED_PROXIES（逗号分隔的
IP 或 CIDR）时才解析转发链；宿主反代存在时把完整代理链地址都写入该变量。

注意：uvicorn 默认开启 ProxyHeadersMiddleware 且信任 127.0.0.1/::1，会先于应用改写
scope 中的 client/scheme。server.main.run() 已显式 proxy_headers=False，由本模块统一处理。
"""
from __future__ import annotations

import ipaddress
import os
from functools import lru_cache
from typing import Any, Optional

_TRUSTED_ENV = "TRUSTED_PROXIES"
_IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
_IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


@lru_cache(maxsize=16)
def _parse_trusted(raw: str) -> tuple[frozenset[_IPAddress], tuple[_IPNetwork, ...]]:
    literals: set[_IPAddress] = set()
    networks: list[_IPNetwork] = []
    for item in raw.split(","):
        token = item.strip()
        if not token:
            continue
        # 仅接受明确 IP/CIDR，不接受 "*"、私网通配或主机名。
        if token.startswith("[") and token.endswith("]"):
            token = token[1:-1]
        try:
            if "/" in token:
                networks.append(ipaddress.ip_network(token, strict=False))
            else:
                literals.add(ipaddress.ip_address(token))
        except ValueError:
            continue
    return frozenset(literals), tuple(networks)


def _trusted() -> tuple[frozenset[_IPAddress], tuple[_IPNetwork, ...]]:
    raw = (os.getenv(_TRUSTED_ENV) or "").strip()
    if not raw:
        return frozenset(), ()
    return _parse_trusted(raw)


def _is_trusted(host: str) -> bool:
    literals, networks = _trusted()
    if not literals and not networks:
        return False
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr in literals or any(addr in net for net in networks)


def _scope_of(request_or_scope: Any) -> dict:
    if isinstance(request_or_scope, dict):
        return request_or_scope
    scope = getattr(request_or_scope, "scope", None)
    return scope if isinstance(scope, dict) else {}


def _peer_host(scope: dict) -> str:
    client = scope.get("client")
    if isinstance(client, (tuple, list)) and client:
        raw = str(client[0] or "").strip()
        if raw.startswith("[") and raw.endswith("]"):
            raw = raw[1:-1]
        try:
            return str(ipaddress.ip_address(raw))
        except ValueError:
            return raw
    return ""


def _header_value(scope: dict, name: bytes) -> str:
    values = [
        value.decode("latin-1")
        for key, value in scope.get("headers", [])
        if key.lower() == name
    ]
    return ", ".join(values)


def _normalize_forwarded_ip(raw: str) -> Optional[str]:
    token = (raw or "").strip().strip('"')
    if not token:
        return None
    if token.startswith("["):
        end = token.find("]")
        if end == -1:
            return None
        host = token[1:end]
    elif token.count(":") == 1:
        host, port = token.rsplit(":", 1)
        if port.isdigit():
            token = host
        host = token
    else:
        host = token
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        return None


def client_ip_from_scope(scope: dict) -> str:
    """返回真实客户端 IP；未配置或对端不在可信代理中时忽略所有转发头。"""
    peer = _peer_host(scope)
    if not peer or not _is_trusted(peer):
        return peer or "unknown"

    forwarded_for = _header_value(scope, b"x-forwarded-for")
    if forwarded_for.strip():
        entries = [part.strip() for part in forwarded_for.split(",") if part.strip()]
        for raw in reversed(entries):
            host = _normalize_forwarded_ip(raw)
            if not host:
                continue
            if not _is_trusted(host):
                return host
        # 全部命中可信代理链时退回最左侧条目，否则退回直接对端。
        for raw in entries:
            host = _normalize_forwarded_ip(raw)
            if host:
                return host
        return peer

    real_ip = _normalize_forwarded_ip(_header_value(scope, b"x-real-ip"))
    return real_ip or peer


def client_ip_from_request(request: Any) -> str:
    return client_ip_from_scope(_scope_of(request))


def is_https_from_scope(scope: dict) -> bool:
    """仅当直接对端是可信代理时采信 X-Forwarded-Proto。"""
    scheme = str(scope.get("scheme") or "").lower()
    if scheme in ("https", "wss"):
        return True
    peer = _peer_host(scope)
    if not peer or not _is_trusted(peer):
        return False
    forwarded_proto = _header_value(scope, b"x-forwarded-proto").strip()
    if not forwarded_proto:
        return False
    first = forwarded_proto.split(",")[0].strip().lower()
    return first in ("https", "wss")


def is_https_request(request: Any) -> bool:
    return is_https_from_scope(_scope_of(request))
