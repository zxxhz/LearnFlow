"""管理端命令行工具。

用法（在容器内或仓库根目录）：
  python -m server.admin_cli create-admin --username admin
  python -m server.admin_cli reset-password --username admin
  python -m server.admin_cli reset-2fa --username admin
  python -m server.admin_cli list-users
  python -m server.admin_cli create-user --name "小明"
  python -m server.admin_cli import-legacy --user-id <用户ID>
  python -m server.admin_cli setup-token
"""
from __future__ import annotations

import argparse
import getpass
import os
import shutil
import sys
from pathlib import Path

from server.admin_auth import (
    ensure_setup_token,
    hash_password,
)
from server.admin_db import (
    admin_db,
    generate_api_key,
    hash_api_key,
    make_key_prefix,
)
from server.config import settings
from server.tenancy import (
    get_tenant_db_path,
    get_tenants_root,
    reset_tenant_cache,
)


def _read_password(prompt: str = "新密码: ", confirm: bool = True) -> str:
    env_pw = (os.getenv("ADMIN_PASSWORD") or "").strip()
    if env_pw:
        if len(env_pw) < 8:
            raise SystemExit("ADMIN_PASSWORD 至少 8 位")
        return env_pw
    while True:
        p1 = getpass.getpass(prompt)
        if len(p1) < 8:
            print("密码至少 8 位，请重新输入")
            continue
        if confirm:
            p2 = getpass.getpass("确认密码: ")
            if p1 != p2:
                print("两次输入的密码不一致，请重新输入")
                continue
        return p1


def cmd_create_admin(args: argparse.Namespace) -> int:
    admin_db.init_db_sync()
    username = (args.username or "").strip()
    if not username:
        username = input("管理员用户名: ").strip()
    if not username:
        raise SystemExit("用户名不能为空")
    if admin_db.get_admin_by_username(username):
        raise SystemExit(f"管理员 {username} 已存在")
    password = _read_password()
    admin_db.create_admin(username, hash_password(password))
    print(f"管理员 {username} 已创建（未绑定 2FA）。请访问 /admin 登录并按引导绑定 2FA。")
    return 0


def cmd_reset_password(args: argparse.Namespace) -> int:
    admin_db.init_db_sync()
    admin = admin_db.get_admin_by_username(args.username.strip())
    if not admin:
        raise SystemExit("管理员不存在")
    password = _read_password()
    admin_db.update_admin_password(admin["id"], hash_password(password))
    admin_db.delete_admin_sessions(admin["id"])
    print(f"管理员 {args.username} 的密码已重置，所有登录会话已失效。")
    return 0


def cmd_reset_2fa(args: argparse.Namespace) -> int:
    admin_db.init_db_sync()
    admin = admin_db.get_admin_by_username(args.username.strip())
    if not admin:
        raise SystemExit("管理员不存在")
    admin_db.reset_admin_2fa(admin["id"])
    admin_db.delete_admin_sessions(admin["id"])
    print(f"管理员 {args.username} 的 2FA 已重置；下次登录会要求重新绑定验证器。")
    return 0


def cmd_list_users(args: argparse.Namespace) -> int:
    admin_db.init_db_sync()
    users = admin_db.list_api_users()
    if not users:
        print("暂无 API 用户")
        return 0
    for u in users:
        status = "启用" if u["enabled"] else "禁用"
        print(
            f"{u['id']}  {u['name']}  key={u['key_prefix']}  状态={status}  "
            f"最后使用={u['last_used_at'] or '从未使用'}"
        )
    return 0


def cmd_create_user(args: argparse.Namespace) -> int:
    admin_db.init_db_sync()
    name = (args.name or "").strip()
    if not name:
        raise SystemExit("用户名称不能为空")
    full_key = generate_api_key()
    user = admin_db.create_api_user(
        name=name,
        note=(args.note or "").strip(),
        key_hash=hash_api_key(full_key),
        key_prefix=make_key_prefix(full_key),
    )
    print(f"用户已创建: id={user['id']} name={user['name']}")
    print(f"访问密钥（仅显示一次，请立即保存）: {full_key}")
    return 0


def cmd_import_legacy(args: argparse.Namespace) -> int:
    admin_db.init_db_sync()
    if not admin_db.get_api_user_by_id(args.user_id):
        raise SystemExit("用户不存在，请先创建用户")
    legacy = (settings.data_dir / "relay.db").resolve()
    if not legacy.exists():
        raise SystemExit(f"未找到旧版数据库: {legacy}")
    target = get_tenant_db_path(args.user_id)
    if target.exists() and not args.force:
        raise SystemExit(f"目标租户库已存在: {target}（如需覆盖请加 --force）")
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(legacy, target)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(legacy) + suffix)
        if sidecar.exists():
            shutil.copy2(sidecar, Path(str(target) + suffix))
    reset_tenant_cache()
    print(f"已将旧版数据库复制到用户 {args.user_id} 的租户目录: {target}")
    print("使用该用户的新访问 key 即可读到旧数据；原 data/relay.db 保持不动。")
    return 0


def cmd_setup_token(args: argparse.Namespace) -> int:
    """打印一次性初始化码（内存生成或读取 ADMIN_SETUP_TOKEN，不写入磁盘）。"""
    token = ensure_setup_token()
    print(f"一次性初始化码: {token}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m server.admin_cli")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("create-admin", help="创建管理员账号（首次登录需绑定 2FA）")
    p.add_argument("--username", default="")
    p.set_defaults(func=cmd_create_admin)

    p = sub.add_parser("reset-password", help="重置管理员密码并下线所有会话")
    p.add_argument("--username", required=True)
    p.set_defaults(func=cmd_reset_password)

    p = sub.add_parser("reset-2fa", help="重置管理员 2FA 绑定并下线所有会话")
    p.add_argument("--username", required=True)
    p.set_defaults(func=cmd_reset_2fa)

    p = sub.add_parser("list-users", help="列出 API 用户")
    p.set_defaults(func=cmd_list_users)

    p = sub.add_parser("create-user", help="创建 API 用户并输出随机密钥")
    p.add_argument("--name", required=True)
    p.add_argument("--note", default="")
    p.set_defaults(func=cmd_create_user)

    p = sub.add_parser("import-legacy", help="手动把旧版 relay.db 复制给指定用户")
    p.add_argument("--user-id", required=True)
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_import_legacy)

    p = sub.add_parser("setup-token", help="打印首次初始化码（内存生成或读取 ADMIN_SETUP_TOKEN，不落盘）")
    p.set_defaults(func=cmd_setup_token)

    return parser


def main(argv: list[str] | None = None) -> int:
    admin_db.init_db_sync()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
