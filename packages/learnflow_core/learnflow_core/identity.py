"""Caller-facing identity/trust helpers shared by capability and workspace adapters.

Never trusts frontend-declared roles or runtime hints. Only values derived from the
request source, credential verification result, and (in batch 0.3) a locally issued
desktop-shell authorization can produce an access scope.
"""
from __future__ import annotations

from enum import Enum


class CredentialState(str, Enum):
    NONE = "none"
    VALID = "valid"
    INVALID = "invalid"


def auth_status_from_credential(credential_state: CredentialState) -> str:
    """Map credential verification outcome to capabilities.auth_status.

    No credential => anonymous; submitted but invalid/expired/revoked => expired.
    """
    if credential_state == CredentialState.VALID:
        return "authenticated"
    if credential_state == CredentialState.INVALID:
        return "expired"
    return "anonymous"


def is_loopback_client(host: str | None) -> bool:
    h = str(host or "")
    if h.startswith("::ffff:"):
        h = h[7:]
    return h in ("127.0.0.1", "::1")


def trusted_desktop_management() -> bool:
    """Whether the caller has a verified desktop-shell management grant.

    Batch 0.2 has no such grant mechanism yet; never infer it from loopback IP.
    Real verification lands in batch 0.3.
    """
    return False
