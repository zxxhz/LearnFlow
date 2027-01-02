"""共享密钥封装盒（EnvSecretBox）：AES-GCM 密文 + 主密钥轮换。

共享包不将 ``cryptography`` 列为硬依赖：仅在加解密方法内按需导入。
密钥由环境变量中逗号分隔的原始串派生（第一把为当前主密钥，其余用于解密旧密文）。
"""
from __future__ import annotations

import base64
import hashlib
import os
from typing import Protocol, Sequence, runtime_checkable


class SecretBoxError(RuntimeError):
    """密钥封装盒错误基类。"""


class SecretBoxUnavailableError(SecretBoxError):
    """没有可用主密钥（如未配置环境变量）或加密依赖不可用。"""


class SecretBoxDecryptError(SecretBoxError):
    """所有已配置密钥均无法解密密文。"""


@runtime_checkable
class SecretBox(Protocol):
    is_configured: bool
    primary_key_id: str | None

    def encrypt(self, plaintext: str) -> tuple[str, str]:
        ...

    def decrypt(self, ciphertext: str) -> str:
        ...

    def needs_reencrypt(self, ciphertext: str) -> bool:
        ...


_VERSION_PREFIX = "v1:"
_KEY_DOMAIN = b"learnflow-secretbox-v1:"
_NONCE_BYTES = 12


def _split_keys(raw_or_keys: str | Sequence[str] | None) -> list[str]:
    if raw_or_keys is None:
        return []
    if isinstance(raw_or_keys, str):
        parts: list[str] = raw_or_keys.split(",")
    else:
        parts = []
        for item in raw_or_keys:
            parts.extend(str(item).split(","))
    return [part.strip() for part in parts if part.strip()]


def _derive_key(raw: str) -> tuple[str, bytes]:
    derived = hashlib.sha256(_KEY_DOMAIN + raw.encode("utf-8")).digest()
    key_id = hashlib.sha256(derived).hexdigest()[:12]
    return key_id, derived


class EnvSecretBox:
    """基于环境变量多密钥（"new,old"）的 AES-256-GCM 封装盒。"""

    def __init__(self, raw_keys: str | Sequence[str] | None = None) -> None:
        keys: list[tuple[str, bytes]] = []
        seen: set[str] = set()
        for raw in _split_keys(raw_keys):
            key_id, derived = _derive_key(raw)
            if key_id in seen:
                continue
            seen.add(key_id)
            keys.append((key_id, derived))
        self._keys: list[tuple[str, bytes]] = keys

    @classmethod
    def from_env(cls, env_var: str = "SERVER_SECRET_KEYS") -> "EnvSecretBox":
        return cls(os.environ.get(env_var, ""))

    @property
    def is_configured(self) -> bool:
        return bool(self._keys)

    @property
    def primary_key_id(self) -> str | None:
        return self._keys[0][0] if self._keys else None

    @property
    def key_ids(self) -> list[str]:
        return [key_id for key_id, _ in self._keys]

    @staticmethod
    def _aesgcm(key: bytes):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception as exc:  # noqa: BLE001
            raise SecretBoxUnavailableError("无法加载 cryptography AESGCM 实现") from exc
        return AESGCM(key)

    def encrypt(self, plaintext: str) -> tuple[str, str]:
        if not self._keys:
            raise SecretBoxUnavailableError("未配置 SERVER_SECRET_KEYS，无法加密")
        key_id, key = self._keys[0]
        aesgcm = self._aesgcm(key)
        nonce = os.urandom(_NONCE_BYTES)
        sealed = aesgcm.encrypt(nonce, str(plaintext).encode("utf-8"), None)
        token = base64.urlsafe_b64encode(nonce + sealed).decode("ascii")
        return f"{_VERSION_PREFIX}{key_id}:{token}", key_id

    @staticmethod
    def _extract_key_id(ciphertext: str) -> str | None:
        if not isinstance(ciphertext, str) or not ciphertext.startswith(_VERSION_PREFIX):
            return None
        rest = ciphertext[len(_VERSION_PREFIX):]
        key_id, sep, token = rest.partition(":")
        if not sep or not key_id or not token:
            return None
        return key_id

    @staticmethod
    def _open(key: bytes, ciphertext: str) -> str:
        rest = ciphertext[len(_VERSION_PREFIX):]
        _key_id, sep, token = rest.partition(":")
        if not sep or not token:
            raise ValueError("malformed ciphertext")
        raw = base64.urlsafe_b64decode(token.encode("ascii"))
        if len(raw) <= _NONCE_BYTES:
            raise ValueError("ciphertext too short")
        nonce, sealed = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        aesgcm = EnvSecretBox._aesgcm(key)
        plaintext = aesgcm.decrypt(nonce, sealed, None)
        return plaintext.decode("utf-8")

    def decrypt(self, ciphertext: str) -> str:
        if not isinstance(ciphertext, str) or not ciphertext.startswith(_VERSION_PREFIX):
            raise SecretBoxDecryptError("密文格式无效")
        key_id = self._extract_key_id(ciphertext)
        if key_id:
            for candidate_id, candidate_key in self._keys:
                if candidate_id != key_id:
                    continue
                try:
                    return self._open(candidate_key, ciphertext)
                except Exception:  # noqa: BLE001
                    break
        for _candidate_id, candidate_key in self._keys:
            try:
                return self._open(candidate_key, ciphertext)
            except Exception:  # noqa: BLE001
                continue
        raise SecretBoxDecryptError("所有已配置密钥均无法解密密文")

    def needs_reencrypt(self, ciphertext: str) -> bool:
        if not self.is_configured:
            return False
        if not isinstance(ciphertext, str) or not ciphertext.startswith(_VERSION_PREFIX):
            return True
        key_id = self._extract_key_id(ciphertext)
        return key_id != self.primary_key_id


__all__ = [
    "SecretBox",
    "SecretBoxError",
    "SecretBoxUnavailableError",
    "SecretBoxDecryptError",
    "EnvSecretBox",
]
