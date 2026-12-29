"""管理后台 API（/api/admin/*）。

独立管理员会话 + 强制 TOTP 二次验证；用户/Key 手动创建、随机生成默认 key、
禁用/轮换即时断开 Worker；站点备案配置；最后使用时间查看。
管理员接口不读取、不展示任何用户的私有 LLM 配置或 AI 用量。
"""
from __future__ import annotations

import hmac
import re
import urllib.parse
from typing import Any, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from server.admin_auth import (
    ADMIN_COOKIE_NAME,
    ADMIN_SESSION_HOURS,
    MAX_PENDING_ATTEMPTS,
    PENDING_TTL_SECONDS,
    admin_login_guard,
    build_otpauth_uri,
    clear_setup_token_cache,
    client_ip_of,
    ensure_setup_token,
    format_wait_zh,
    generate_recovery_codes,
    generate_totp_secret,
    get_optional_admin_session,
    hash_password,
    hash_pending_token,
    is_https_request,
    make_qr_data_uri,
    new_pending_token,
    new_session_tokens,
    require_admin,
    session_expiry_iso,
    verify_password,
    verify_password_constant_time,
    verify_recovery_code,
    verify_totp,
)
from server.admin_db import (
    admin_db,
    generate_api_key,
    hash_api_key,
    make_key_prefix,
)
from server.api_system import get_version_info, perform_system_update
from server.config import settings
from server.tenancy import delete_tenant_storage, get_tenant_storage_bytes
from server.tunnel import tunnel_manager

router = APIRouter(prefix="/api/admin", tags=["admin"])

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,64}$")
_KEY_RE = re.compile(r"^[A-Za-z0-9._~-]{16,128}$")


def _client_ip(request: Request) -> str:
    return client_ip_of(request)


def _verify_setup_token(provided: str) -> bool:
    expected = ensure_setup_token()
    return bool(provided) and hmac.compare_digest(provided.strip(), expected)


def _session_response(payload: dict[str, Any], admin_id: int, username: str, request: Request) -> JSONResponse:
    raw, session_hash, csrf = new_session_tokens()
    expires = session_expiry_iso()
    admin_db.create_session(
        session_hash,
        admin_id,
        csrf,
        expires,
        ip=_client_ip(request),
        user_agent=request.headers.get("user-agent", ""),
    )
    body = {
        **payload,
        "authenticated": True,
        "admin": {"username": username},
        "csrf_token": csrf,
        "expires_at": expires,
    }
    resp = JSONResponse(body)
    resp.set_cookie(
        ADMIN_COOKIE_NAME,
        raw,
        max_age=ADMIN_SESSION_HOURS * 3600,
        path="/",
        samesite="lax",
        httponly=True,
        secure=is_https_request(request),
    )
    return resp


def _audit(request: Request, action: str, target: str = "", detail: str = "", admin_username: str = "") -> None:
    admin_db.add_audit(
        admin_username=admin_username or "",
        action=action,
        target=target,
        ip=_client_ip(request),
        detail=detail,
    )


def _raise_rate_limited(retry_after: int, scene: str = "登录") -> None:
    wait_s = max(1, int(retry_after))
    raise HTTPException(
        status_code=429,
        detail=f"{scene}失败次数过多，已临时锁定，请 {format_wait_zh(wait_s)} 后再试",
        headers={"Retry-After": str(wait_s)},
    )


def _mask_recovery_count(stored_json: str) -> int:
    import json

    try:
        data = json.loads(stored_json or "[]")
        return len(data) if isinstance(data, list) else 0
    except Exception:  # noqa: BLE001
        return 0


# ---------------- 公共：会话状态 / 首次初始化 / 登录 ----------------
@router.get("/session")
async def get_session(request: Request):
    sess = get_optional_admin_session(request)
    needs_setup = not admin_db.has_admin()
    if sess:
        admin = admin_db.get_admin_by_id(sess["admin_id"])
        return {
            "needs_setup": False,
            "authenticated": True,
            "admin": {"username": sess["admin_username"]},
            "csrf_token": sess["csrf_token"],
            "expires_at": sess["expires_at"],
            "recovery_codes_remaining": _mask_recovery_count(admin["recovery_codes"]) if admin else 0,
        }
    return {"needs_setup": needs_setup, "authenticated": False}


class SetupRequest(BaseModel):
    setup_token: str = Field(min_length=1)
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=128)


@router.post("/setup")
async def admin_setup(req: SetupRequest, request: Request):
    """首次初始化管理员：校验一次性初始化码，创建账号并返回 TOTP 绑定信息。"""
    if admin_db.has_admin():
        raise HTTPException(status_code=409, detail="管理员已初始化，请直接登录")
    ip = _client_ip(request)
    setup_keys = [(f"setup:{ip}", "setup_ip")]
    retry = admin_login_guard.check_keys(setup_keys)
    if retry > 0:
        _raise_rate_limited(retry, "初始化")
    if not _verify_setup_token(req.setup_token):
        res = admin_login_guard.record_failure(setup_keys)
        if res["locked"]:
            _audit(request, "admin.login.locked", target="setup", detail=f"setup_token retry_after={res['retry_after']}s")
            _raise_rate_limited(res["retry_after"], "初始化")
        raise HTTPException(status_code=400, detail="初始化码错误")
    username = req.username.strip()
    if not USERNAME_RE.match(username):
        raise HTTPException(status_code=400, detail="用户名需为 3-64 位字母/数字/下划线/点/短横线")
    password = req.password
    if len(password) < 8:
        raise HTTPException(status_code=400, detail="密码至少 8 位")

    admin_id = admin_db.create_admin(username, hash_password(password))
    secret = generate_totp_secret()
    pending = new_pending_token()
    admin_db.create_pending(
        hash_pending_token(pending),
        kind="setup",
        admin_id=admin_id,
        secret=secret,
        ttl_seconds=PENDING_TTL_SECONDS,
    )
    clear_setup_token_cache()
    admin_login_guard.reset_keys([f"setup:{ip}"])
    _audit(request, "admin.setup.created", target=username, admin_username=username)
    uri = build_otpauth_uri(secret, username)
    return {
        "ok": True,
        "step": "enroll",
        "pending_token": pending,
        "username": username,
        "secret": secret,
        "otpauth_uri": uri,
        "qr_data_uri": make_qr_data_uri(uri),
        "message": "请用验证器 App 扫描二维码或手动录入密钥，然后输入 6 位验证码完成绑定",
    }


class PendingVerifyRequest(BaseModel):
    pending_token: str = Field(min_length=1)
    code: str = Field(min_length=1, max_length=64)


@router.post("/setup/verify")
async def admin_setup_verify(req: PendingVerifyRequest, request: Request):
    ip = _client_ip(request)
    verify_keys = [(f"setup_verify:{ip}", "setup_ip")]
    retry = admin_login_guard.check_keys(verify_keys)
    if retry > 0:
        _raise_rate_limited(retry, "绑定验证")
    pending_hash = hash_pending_token(req.pending_token)
    pending = admin_db.get_pending(pending_hash)
    if not pending or pending["kind"] != "setup" or not pending.get("admin_id"):
        raise HTTPException(status_code=400, detail="绑定会话已失效，请重新初始化")
    if pending["attempts"] >= MAX_PENDING_ATTEMPTS:
        admin_db.delete_pending(pending_hash)
        raise HTTPException(status_code=429, detail="验证尝试次数过多，请重新初始化")
    if not verify_totp(pending["secret"], req.code):
        attempts = admin_db.bump_pending_attempt(pending_hash)
        if attempts >= MAX_PENDING_ATTEMPTS:
            admin_db.delete_pending(pending_hash)
        res = admin_login_guard.record_failure(verify_keys)
        if res["locked"]:
            _audit(request, "admin.login.locked", target="setup_verify", detail=f"totp retry_after={res['retry_after']}s")
            _raise_rate_limited(res["retry_after"], "绑定验证")
        raise HTTPException(status_code=400, detail="验证码错误，请检查验证器时间后重试")

    admin = admin_db.get_admin_by_id(int(pending["admin_id"]))
    if not admin:
        raise HTTPException(status_code=400, detail="管理员账号不存在")
    codes, codes_hash = generate_recovery_codes()
    admin_db.update_admin_totp(admin["id"], pending["secret"], True, codes_hash)
    admin_db.delete_pending(pending_hash)
    admin_db.mark_admin_login(admin["id"])
    admin_login_guard.reset_keys([f"setup_verify:{ip}"])
    _audit(request, "admin.setup.completed", target=admin["username"], admin_username=admin["username"])
    return _session_response(
        {"ok": True, "recovery_codes": codes, "message": "2FA 绑定成功，请妥善保存恢复码"},
        admin["id"],
        admin["username"],
        request,
    )


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


@router.post("/login")
async def admin_login(req: LoginRequest, request: Request):
    ip = _client_ip(request)
    username = req.username.strip()
    uname_lc = username.lower()
    login_keys = [
        (f"login:ip_user:{ip}:{uname_lc}", "login_ip_user"),
        (f"login:acct:{uname_lc}", "login_account"),
        (f"login:ip:{ip}", "login_ip"),
    ]
    retry = admin_login_guard.check_keys(login_keys)
    if retry > 0:
        _raise_rate_limited(retry, "登录")
    admin = admin_db.get_admin_by_username(username)
    if not verify_password_constant_time(req.password, admin["password_hash"] if admin else None):
        res = admin_login_guard.record_failure(login_keys)
        _audit(request, "admin.login.failed", target=username, detail="password", admin_username=username)
        if res["locked"]:
            _audit(
                request,
                "admin.login.locked",
                target=username,
                detail=f"password retry_after={res['retry_after']}s",
                admin_username=username,
            )
            _raise_rate_limited(res["retry_after"], "登录")
        raise HTTPException(status_code=401, detail="用户名或密码错误")
    admin_login_guard.reset_keys(
        [f"login:ip_user:{ip}:{uname_lc}", f"login:acct:{uname_lc}", f"login:ip:{ip}"]
    )

    # 关键防绕过：2FA 已处于锁定时，即便密码正确也不签发新的 pending_token
    totp_keys = [
        (f"totp:ip_admin:{ip}:{admin['id']}", "totp_ip_admin"),
        (f"totp:acct:{admin['id']}", "totp_account"),
    ]
    totp_retry = admin_login_guard.check_keys(totp_keys)
    if totp_retry > 0:
        _raise_rate_limited(totp_retry, "两步验证")

    pending = new_pending_token()
    if admin["totp_enabled"] and admin["totp_secret"]:
        admin_db.create_pending(
            hash_pending_token(pending),
            kind="login",
            admin_id=admin["id"],
            ttl_seconds=PENDING_TTL_SECONDS,
        )
        return {"ok": True, "step": "totp", "pending_token": pending}

    # 未绑定 2FA（例如 CLI 重置后），密码通过后强制先绑定 TOTP
    secret = generate_totp_secret()
    admin_db.create_pending(
        hash_pending_token(pending),
        kind="enroll",
        admin_id=admin["id"],
        secret=secret,
        ttl_seconds=PENDING_TTL_SECONDS,
    )
    uri = build_otpauth_uri(secret, admin["username"])
    return {
        "ok": True,
        "step": "enroll",
        "pending_token": pending,
        "secret": secret,
        "otpauth_uri": uri,
        "qr_data_uri": make_qr_data_uri(uri),
        "message": "当前管理员尚未绑定 2FA，请先绑定验证器",
    }


@router.post("/login/verify")
async def admin_login_verify(req: PendingVerifyRequest, request: Request):
    ip = _client_ip(request)
    pending_hash = hash_pending_token(req.pending_token)
    pending = admin_db.get_pending(pending_hash)
    if not pending or pending["kind"] not in ("login", "enroll") or not pending.get("admin_id"):
        raise HTTPException(status_code=400, detail="登录验证已过期，请重新输入账号密码")
    admin = admin_db.get_admin_by_id(int(pending["admin_id"]))
    if not admin:
        raise HTTPException(status_code=400, detail="管理员账号不存在")
    totp_keys = [
        (f"totp:ip_admin:{ip}:{admin['id']}", "totp_ip_admin"),
        (f"totp:acct:{admin['id']}", "totp_account"),
    ]
    retry = admin_login_guard.check_keys(totp_keys)
    if retry > 0:
        _raise_rate_limited(retry, "两步验证")
    if pending["attempts"] >= MAX_PENDING_ATTEMPTS:
        admin_db.delete_pending(pending_hash)
        raise HTTPException(status_code=429, detail="本次验证失败次数过多，请重新登录")

    code = req.code.strip()
    ok = False
    new_codes_plain: Optional[list[str]] = None
    if pending["kind"] == "enroll":
        if verify_totp(pending["secret"], code):
            codes, codes_hash = generate_recovery_codes()
            new_codes_plain = codes
            admin_db.update_admin_totp(admin["id"], pending["secret"], True, codes_hash)
            ok = True
    else:
        if verify_totp(admin["totp_secret"], code):
            ok = True
        else:
            matched, remaining_json = verify_recovery_code(code, admin["recovery_codes"])
            if matched:
                admin_db.update_admin_recovery_codes(admin["id"], remaining_json)
                admin["recovery_codes"] = remaining_json
                ok = True

    if not ok:
        attempts = admin_db.bump_pending_attempt(pending_hash)
        if attempts >= MAX_PENDING_ATTEMPTS:
            admin_db.delete_pending(pending_hash)
        res = admin_login_guard.record_failure(totp_keys)
        _audit(request, "admin.login.failed", target=admin["username"], detail="totp", admin_username=admin["username"])
        if res["locked"]:
            _audit(
                request,
                "admin.login.locked",
                target=admin["username"],
                detail=f"totp retry_after={res['retry_after']}s",
                admin_username=admin["username"],
            )
            _raise_rate_limited(res["retry_after"], "两步验证")
        if attempts >= MAX_PENDING_ATTEMPTS:
            raise HTTPException(status_code=429, detail="本次验证失败次数过多，请重新输入账号密码登录")
        rem = min(MAX_PENDING_ATTEMPTS - attempts, res["remaining_until_lock"] or MAX_PENDING_ATTEMPTS)
        raise HTTPException(status_code=401, detail=f"验证码或恢复码错误（还可尝试 {rem} 次）")

    admin_db.delete_pending(pending_hash)
    admin_db.mark_admin_login(admin["id"])
    admin_login_guard.reset_keys([f"totp:ip_admin:{ip}:{admin['id']}", f"totp:acct:{admin['id']}"])
    _audit(request, "admin.login.success", target=admin["username"], admin_username=admin["username"])
    payload: dict[str, Any] = {"ok": True}
    if new_codes_plain is not None:
        payload["recovery_codes"] = new_codes_plain
        payload["message"] = "2FA 绑定成功，请妥善保存恢复码"
    else:
        payload["recovery_codes_remaining"] = _mask_recovery_count(admin["recovery_codes"])
    return _session_response(payload, admin["id"], admin["username"], request)


@router.post("/logout")
async def admin_logout(request: Request, sess: dict = Depends(require_admin)):
    admin_db.delete_session(sess["session_hash"])
    _audit(request, "admin.logout", target=sess["admin_username"], admin_username=sess["admin_username"])
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(ADMIN_COOKIE_NAME, path="/")
    return resp


# ---------------- 概览 ----------------
@router.get("/overview")
async def admin_overview(sess: dict = Depends(require_admin)):
    counts = admin_db.count_api_users()
    tunnel = tunnel_manager.get_aggregate_status()
    return {
        "ok": True,
        "server_version": settings.server_version,
        "user_count": counts["total"],
        "enabled_user_count": counts["enabled"],
        "workers_online": tunnel_manager.count_active_workers(),
        "admin_username": sess["admin_username"],
    }


# ---------------- 用户与 Key ----------------
def _user_with_runtime(user: dict[str, Any]) -> dict[str, Any]:
    uid = str(user["id"])
    out = dict(user)
    worker_info = tunnel_manager.get_user_worker_info(uid)
    out["worker_online"] = worker_info is not None
    out["worker_info"] = worker_info
    out["storage_bytes"] = get_tenant_storage_bytes(uid)
    return out


@router.get("/users")
async def admin_list_users(sess: dict = Depends(require_admin)):
    return {"ok": True, "users": [_user_with_runtime(u) for u in admin_db.list_api_users()]}


class CreateUserRequest(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    note: str = Field(default="", max_length=200)
    key: Optional[str] = None


def _validate_custom_key(raw: str) -> str:
    key = raw.strip()
    if not _KEY_RE.match(key):
        raise HTTPException(
            status_code=400,
            detail="自定义密钥需为 16-128 位字母/数字/下划线/点/波浪线/短横线",
        )
    return key


@router.post("/users")
async def admin_create_user(req: CreateUserRequest, request: Request, sess: dict = Depends(require_admin)):
    name = req.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail="用户名称不能为空")
    note = (req.note or "").strip()
    custom = (req.key or "").strip()
    if custom:
        full_key = _validate_custom_key(custom)
        if admin_db.key_hash_exists(hash_api_key(full_key)):
            raise HTTPException(status_code=409, detail="该密钥已被其他用户使用")
    else:
        full_key = generate_api_key()
        while admin_db.key_hash_exists(hash_api_key(full_key)):
            full_key = generate_api_key()
    user = admin_db.create_api_user(
        name=name,
        note=note,
        key_hash=hash_api_key(full_key),
        key_prefix=make_key_prefix(full_key),
    )
    _audit(request, "user.create", target=user["id"], detail=name, admin_username=sess["admin_username"])
    return {
        "ok": True,
        "user": _user_with_runtime(user),
        "key": full_key,
        "message": "用户已创建；完整密钥仅本次显示，请立即复制保存",
    }


class UpdateUserRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=64)
    note: Optional[str] = Field(default=None, max_length=200)
    enabled: Optional[bool] = None


@router.patch("/users/{user_id}")
async def admin_update_user(
    user_id: str,
    req: UpdateUserRequest,
    request: Request,
    sess: dict = Depends(require_admin),
):
    existing = admin_db.get_api_user_by_id(user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="用户不存在")
    name = req.name.strip() if req.name is not None else None
    if name is not None and not name:
        raise HTTPException(status_code=400, detail="用户名称不能为空")
    note = req.note.strip() if req.note is not None else None
    user = admin_db.update_api_user(user_id, name=name, note=note, enabled=req.enabled)
    if req.enabled is False:
        await tunnel_manager.disconnect_user(user_id, reason="account disabled")
    _audit(
        request,
        "user.update",
        target=user_id,
        detail=f"enabled={req.enabled}" if req.enabled is not None else "profile",
        admin_username=sess["admin_username"],
    )
    return {"ok": True, "user": _user_with_runtime(user or existing)}


class RotateKeyRequest(BaseModel):
    key: Optional[str] = None


@router.post("/users/{user_id}/rotate")
async def admin_rotate_user_key(
    user_id: str,
    req: RotateKeyRequest,
    request: Request,
    sess: dict = Depends(require_admin),
):
    existing = admin_db.get_api_user_by_id(user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="用户不存在")
    custom = (req.key or "").strip()
    if custom:
        full_key = _validate_custom_key(custom)
    else:
        full_key = generate_api_key()
    key_hash = hash_api_key(full_key)
    if admin_db.key_hash_exists(key_hash):
        raise HTTPException(status_code=409, detail="该密钥已被使用")
    user = admin_db.rotate_api_key(user_id, key_hash, make_key_prefix(full_key))
    await tunnel_manager.disconnect_user(user_id, reason="key rotated")
    _audit(request, "user.rotate_key", target=user_id, detail=existing["name"], admin_username=sess["admin_username"])
    return {
        "ok": True,
        "user": _user_with_runtime(user or existing),
        "key": full_key,
        "message": "密钥已重新生成；旧密钥立即失效，完整新密钥仅本次显示",
    }


@router.delete("/users/{user_id}")
async def admin_delete_user(
    user_id: str,
    request: Request,
    sess: dict = Depends(require_admin),
):
    existing = admin_db.get_api_user_by_id(user_id)
    if not existing:
        raise HTTPException(status_code=404, detail="用户不存在")
    if existing.get("enabled"):
        raise HTTPException(status_code=400, detail="请先禁用该用户后再永久删除")
    await tunnel_manager.disconnect_user(user_id, reason="account deleted")
    delete_tenant_storage(user_id)
    admin_db.delete_api_user(user_id)
    _audit(request, "user.delete", target=user_id, detail=existing["name"], admin_username=sess["admin_username"])
    return {"ok": True, "message": "用户及其云端数据已永久删除"}


# ---------------- 站点备案配置 ----------------
class SiteSettingsRequest(BaseModel):
    icp_number: Optional[str] = Field(default=None, max_length=120)
    icp_url: Optional[str] = Field(default=None, max_length=500)
    police_number: Optional[str] = Field(default=None, max_length=120)
    police_url: Optional[str] = Field(default=None, max_length=500)
    show_app_entry: Optional[bool] = None


def _validate_optional_url(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    if any(ord(ch) < 32 for ch in cleaned):
        raise HTTPException(status_code=400, detail=f"{field_name} 含非法字符")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail=f"{field_name} 必须为合法的 http/https 链接")
    if parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail=f"{field_name} 不允许包含认证信息")
    return cleaned


@router.get("/site-settings")
async def admin_get_site_settings(sess: dict = Depends(require_admin)):
    return {"ok": True, "settings": admin_db.get_site_settings()}


@router.put("/site-settings")
async def admin_update_site_settings(
    req: SiteSettingsRequest,
    request: Request,
    sess: dict = Depends(require_admin),
):
    updates: dict[str, str] = {}
    if req.icp_number is not None:
        updates["icp_number"] = req.icp_number.strip()
    if req.icp_url is not None:
        updates["icp_url"] = _validate_optional_url(req.icp_url, "ICP 备案链接")
    if req.police_number is not None:
        updates["police_number"] = req.police_number.strip()
    if req.police_url is not None:
        updates["police_url"] = _validate_optional_url(req.police_url, "公安备案链接")
    if req.show_app_entry is not None:
        updates["show_app_entry"] = "1" if req.show_app_entry else "0"
    settings_out = admin_db.set_site_settings(updates)
    _audit(
        request,
        "site.settings.update",
        target="site_settings",
        detail=",".join(sorted(updates.keys())),
        admin_username=sess["admin_username"],
    )
    return {"ok": True, "settings": settings_out, "message": "设置已保存并立即生效"}


# ---------------- 管理员安全 ----------------
class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=128)
    new_password: str = Field(min_length=8, max_length=128)


@router.post("/password")
async def admin_change_password(
    req: ChangePasswordRequest, request: Request, sess: dict = Depends(require_admin)
):
    sens_keys = [(f"sensitive:{sess['admin_id']}", "sensitive_admin")]
    retry = admin_login_guard.check_keys(sens_keys)
    if retry > 0:
        _raise_rate_limited(retry, "密码校验")
    admin = admin_db.get_admin_by_id(sess["admin_id"])
    if not admin or not verify_password(req.current_password, admin["password_hash"]):
        res = admin_login_guard.record_failure(sens_keys)
        if res["locked"]:
            _audit(
                request,
                "admin.login.locked",
                target=sess["admin_username"],
                detail=f"change_password retry_after={res['retry_after']}s",
                admin_username=sess["admin_username"],
            )
            _raise_rate_limited(res["retry_after"], "密码校验")
        raise HTTPException(status_code=400, detail="当前密码错误")
    if len(req.new_password) < 8:
        raise HTTPException(status_code=400, detail="新密码至少 8 位")
    admin_login_guard.reset_keys([f"sensitive:{sess['admin_id']}"])
    admin_db.update_admin_password(admin["id"], hash_password(req.new_password))
    admin_db.delete_admin_sessions(admin["id"])
    _audit(request, "admin.password.changed", target=admin["username"], admin_username=admin["username"])
    return _session_response(
        {"ok": True, "message": "密码已修改，其他会话已全部退出"},
        admin["id"],
        admin["username"],
        request,
    )


class RegenerateRecoveryRequest(BaseModel):
    code: str = Field(min_length=6, max_length=64)


@router.post("/recovery-codes")
async def admin_regenerate_recovery_codes(
    req: RegenerateRecoveryRequest, request: Request, sess: dict = Depends(require_admin)
):
    sens_keys = [(f"sensitive:{sess['admin_id']}", "sensitive_admin")]
    retry = admin_login_guard.check_keys(sens_keys)
    if retry > 0:
        _raise_rate_limited(retry, "验证码校验")
    admin = admin_db.get_admin_by_id(sess["admin_id"])
    if not admin or not verify_totp(admin["totp_secret"], req.code):
        res = admin_login_guard.record_failure(sens_keys)
        if res["locked"]:
            _audit(
                request,
                "admin.login.locked",
                target=sess["admin_username"],
                detail=f"recovery_codes retry_after={res['retry_after']}s",
                admin_username=sess["admin_username"],
            )
            _raise_rate_limited(res["retry_after"], "验证码校验")
        raise HTTPException(status_code=400, detail="当前 TOTP 验证码错误")
    admin_login_guard.reset_keys([f"sensitive:{sess['admin_id']}"])
    codes, codes_hash = generate_recovery_codes()
    admin_db.update_admin_recovery_codes(admin["id"], codes_hash)
    _audit(request, "admin.recovery_codes.regenerated", target=admin["username"], admin_username=admin["username"])
    return {
        "ok": True,
        "recovery_codes": codes,
        "recovery_codes_remaining": len(codes),
        "message": "新的恢复码已生成，旧恢复码全部失效",
    }


@router.get("/sessions")
async def admin_list_sessions(sess: dict = Depends(require_admin)):
    rows = admin_db.list_admin_sessions(sess["admin_id"])
    current_hash = sess["session_hash"]
    items = [
        {
            "id": r["id"],
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "last_seen_at": r["last_seen_at"],
            "ip": r["ip"],
            "user_agent": r["user_agent"],
            "is_current": r["session_hash"] == current_hash,
        }
        for r in rows
    ]
    return {"ok": True, "sessions": items}


@router.post("/sessions/revoke-others")
async def admin_revoke_other_sessions(request: Request, sess: dict = Depends(require_admin)):
    admin_db.delete_admin_sessions(sess["admin_id"], keep_session_hash=sess["session_hash"])
    _audit(request, "admin.session.revoke_others", target=sess["admin_username"], admin_username=sess["admin_username"])
    return {"ok": True, "message": "其他会话已全部下线"}


@router.delete("/sessions/{session_id}")
async def admin_revoke_session(session_id: int, request: Request, sess: dict = Depends(require_admin)):
    rows = admin_db.list_admin_sessions(sess["admin_id"])
    target = next((r for r in rows if int(r["id"]) == session_id), None)
    if not target:
        raise HTTPException(status_code=404, detail="会话不存在或已过期")
    if target["session_hash"] == sess["session_hash"]:
        raise HTTPException(status_code=400, detail="不能在此注销当前设备会话，请点击右上角退出")
    admin_db.delete_admin_session_by_id(sess["admin_id"], session_id)
    _audit(request, "admin.session.revoke", target=str(session_id), detail=target.get("ip", ""), admin_username=sess["admin_username"])
    return {"ok": True, "message": "该设备会话已下线"}


@router.get("/audit-logs")
async def admin_list_audit_logs(
    limit: int = 50,
    action: str = "",
    sess: dict = Depends(require_admin),
):
    return {"ok": True, "logs": admin_db.list_audit_logs(limit=limit, action_prefix=action)}


# ---------------- 系统版本 / 更新（管理后台） ----------------
@router.get("/system/version")
async def admin_system_version(sess: dict = Depends(require_admin)):
    return await get_version_info()


@router.post("/system/update")
async def admin_trigger_update(request: Request, sess: dict = Depends(require_admin)):
    _audit(request, "system.update.triggered", target="server", admin_username=sess["admin_username"])
    return await perform_system_update()
