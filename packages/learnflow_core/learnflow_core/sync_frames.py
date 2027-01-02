"""Bounded, ordered sync messages. State lives only for the current WebSocket."""
import base64
import hashlib
import json
import time

PART = 384 * 1024
LIMIT = 64 * 1024 * 1024
DEFAULT_ASSEMBLY_TIMEOUT = 60.0


def frames(message):
    raw = json.dumps(message, ensure_ascii=False).encode()
    if len(raw) > LIMIT:
        raise ValueError("同步数据超过 64 MiB")
    if len(raw) <= PART:
        yield raw.decode()
        return
    digest = hashlib.sha256(raw).hexdigest()
    for offset in range(0, len(raw), PART):
        yield json.dumps({
            "type": "sync_part", "offset": offset, "size": len(raw), "digest": digest,
            "data": base64.b64encode(raw[offset:offset + PART]).decode("ascii"),
        })


def _is_strict_int(value):
    return isinstance(value, int) and not isinstance(value, bool)


class Assembly:
    def __init__(self, expected, *, timeout=DEFAULT_ASSEMBLY_TIMEOUT):
        self.expected = expected
        self.timeout = float(timeout)
        self.buffer = bytearray()
        self.header = None
        self.started_at = None

    def reset(self):
        self.buffer.clear()
        self.header = None
        self.started_at = None

    def accept(self, part):
        if not isinstance(part, dict):
            self.reset()
            raise ValueError("同步分片格式无效")
        now = time.monotonic()
        if self.started_at is not None and (now - self.started_at) > self.timeout:
            self.reset()
            raise ValueError("同步分片接收超时")
        for key in ("offset", "size", "digest", "data"):
            if key not in part:
                self.reset()
                raise ValueError(f"同步分片缺少字段：{key}")
        offset, size, digest, raw_data = part["offset"], part["size"], part["digest"], part["data"]
        if not _is_strict_int(offset) or not _is_strict_int(size) or not isinstance(digest, str) or not isinstance(raw_data, str):
            self.reset()
            raise ValueError("同步分片字段类型无效")
        if offset < 0 or not (0 < size <= LIMIT) or len(digest) != 64:
            self.reset()
            raise ValueError("同步长度或摘要无效")
        if offset == 0:
            self.reset()
            self.header = (size, digest)
            self.started_at = now
        elif self.started_at is None:
            self.reset()
            raise ValueError("同步分片缺少首片")
        try:
            data = base64.b64decode(raw_data, validate=True)
        except Exception as exc:
            self.reset()
            raise ValueError("同步分片 base64 解码失败") from exc
        if (offset != len(self.buffer) or self.header != (size, digest)
                or len(data) != min(PART, size - offset)):
            self.reset()
            raise ValueError("同步分片顺序或长度有误")
        self.buffer.extend(data)
        if len(self.buffer) < size:
            return None
        if hashlib.sha256(self.buffer).hexdigest() != digest:
            self.reset()
            raise ValueError("同步摘要不一致")
        try:
            message = json.loads(self.buffer)
        except Exception as exc:
            self.reset()
            raise ValueError("同步数据 JSON 解析失败") from exc
        self.reset()
        if not isinstance(message, dict) or message.get("type") != self.expected:
            raise ValueError("同步方向错误")
        return message
