"""管理端命令行工具。

用法（在容器内或仓库根目录）：
  python -m server.admin_cli create-admin --username admin
  python -m server.admin_cli reset-password --username admin
  python -m server.admin_cli reset-2fa --username admin
  python -m server.admin_cli unlock-login [--username admin]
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
from typing import Optional

from server.admin_auth import (
    admin_login_guard,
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
from server.tenancy import get_tenants_root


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
    admin_login_guard.clear_for_admin(username=admin["username"], admin_id=admin["id"])
    print(f"管理员 {args.username} 的密码已重置，所有登录会话已失效，登录锁定已解除。")
    return 0


def cmd_reset_2fa(args: argparse.Namespace) -> int:
    admin_db.init_db_sync()
    admin = admin_db.get_admin_by_username(args.username.strip())
    if not admin:
        raise SystemExit("管理员不存在")
    admin_db.reset_admin_2fa(admin["id"])
    admin_db.delete_admin_sessions(admin["id"])
    admin_login_guard.clear_for_admin(username=admin["username"], admin_id=admin["id"])
    print(f"管理员 {args.username} 的 2FA 已重置，登录锁定已解除；下次登录会要求重新绑定验证器。")
    return 0


def cmd_unlock_login(args: argparse.Namespace) -> int:
    admin_db.init_db_sync()
    username = (args.username or "").strip()
    if username:
        admin = admin_db.get_admin_by_username(username)
        cleared = admin_login_guard.clear_for_admin(
            username=username,
            admin_id=admin["id"] if admin else None,
        )
        print(f"已解除管理员 {username} 的登录/2FA 锁定（清理 {cleared} 条记录）。")
    else:
        cleared = admin_login_guard.clear()
        print(f"已解除全部管理员登录/2FA 锁定（清理 {cleared} 条记录）。")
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


def _sqlite_snapshot_verified(src_path: Path, dst_tmp: Path) -> None:
    """issue 24：用 SQLite 在线备份 API 生成一致快照，并校验完整性后才切换。

    - 源库可能处于 WAL 模式且正被写入：sqlite3 backup API 在单个读事务快照内
      拷贝页（不会像逐文件复制那样主库/WAL/SHM 来自不同时刻）；
    - 目标先写临时文件，PRAGMA integrity_check 通过后再替换正式文件；
    - 替换前后统一清理目标残留的 -wal/-shm（旧目标配套文件不能与新主库混用）。
    """
    import sqlite3

    src_conn = None
    dst_conn = None
    try:
        # 只读方式打开源库（避免迁移时意外改源库/触发源库 checkpoint 副作用）
        src_uri = src_path.resolve().as_uri() + "?mode=ro"
        try:
            src_conn = sqlite3.connect(src_uri, uri=True)
        except sqlite3.Error:
            src_conn = sqlite3.connect(str(src_path))
        dst_conn = sqlite3.connect(str(dst_tmp))
        src_conn.backup(dst_conn)
        dst_conn.commit()
        row = dst_conn.execute("PRAGMA integrity_check").fetchone()
        check = str(row[0]).lower() if row else ""
        if check != "ok":
            raise SystemExit(f"旧版数据库快照完整性校验失败: {check or 'unknown'}")
    finally:
        if dst_conn is not None:
            try:
                dst_conn.close()
            except Exception:
                pass
        if src_conn is not None:
            try:
                src_conn.close()
            except Exception:
                pass


def _sidecars(path: Path) -> tuple[Path, Path]:
    return Path(str(path) + "-wal"), Path(str(path) + "-shm")


def _unlink_quiet(paths) -> None:
    for p in paths:
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def _move_with_sidecars(src: Path, dst: Path) -> list[tuple[Path, Path]]:
    """把 src（及其可能存在的 -wal/-shm）整体移到 dst，返回已移动的 (旧路径, 新路径) 供回滚。"""
    moved: list[tuple[Path, Path]] = []
    src_side = _sidecars(src)
    dst_side = _sidecars(dst)
    if not src.exists():
        return moved
    src.replace(dst)
    moved.append((src, dst))
    try:
        for s, d in zip(src_side, dst_side):
            if s.exists():
                s.replace(d)
                moved.append((s, d))
    except OSError:
        # 配套文件移动失败：撤销已移动部分并抛出，由调用方统一还原
        _restore_moved(moved)
        raise
    return moved


def _restore_moved(moved: list[tuple[Path, Path]]) -> None:
    """按逆序把已移动文件还原回原路径（替换失败时恢复原目标）。"""
    for old_path, new_path in reversed(moved):
        try:
            if new_path.exists():
                new_path.replace(old_path)
        except OSError:
            pass


def cmd_import_legacy(args: argparse.Namespace) -> int:
    raise SystemExit(
        "旧版 relay.db 已废弃，现役服务端使用每账号独立 learnflow.db，"
        "不再支持 import-legacy 迁移。"
    )


def cmd_setup_token(args: argparse.Namespace) -> int:
    """打印一次性初始化码（内存生成或读取 ADMIN_SETUP_TOKEN，不写入磁盘）。"""
    token = ensure_setup_token()
    print(f"一次性初始化码: {token}")
    return 0


def _configure_data_dir(raw: Optional[str]) -> Optional[Path]:
    if not raw:
        return None
    path = Path(raw).resolve()
    settings.data_dir = path
    admin_db.db_path = path / "admin.db"
    admin_db.reload_cache()
    return path


def cmd_backup(args: argparse.Namespace) -> int:
    """备份管理库、各租户 learnflow.db 一致快照与受管文件。"""
    from server.backup import BackupError, create_backup

    data_dir = _configure_data_dir(getattr(args, "data_dir", None)) or settings.data_dir
    try:
        manifest = create_backup(args.out, data_dir=data_dir)
    except BackupError as exc:
        raise SystemExit(f"备份失败：{exc}") from exc
    print(f"备份已生成: {Path(args.out).resolve()}")
    print(
        f"管理库用户 {len(manifest.get('users') or [])} 个，"
        f"租户库 {len(manifest.get('tenants') or {})} 个"
    )
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    """离线恢复到全新隔离目录并验证；重放删除清单，保留禁用状态。"""
    from server.backup import BackupError, restore_backup

    live_dir = _configure_data_dir(getattr(args, "data_dir", None)) or settings.data_dir
    try:
        report = restore_backup(
            args.backup,
            args.target,
            live_data_dir=live_dir,
            extra_deletion_manifest_files=list(args.deletion_manifest or []),
        )
    except BackupError as exc:
        raise SystemExit(f"恢复失败：{exc}") from exc
    print(f"恢复完成并校验通过: {report['restored_to']}")
    print(
        f"恢复用户 {len(report['users'])} 个，租户库 {len(report['tenants'])} 个，"
        f"重放删除清单 {report['deletion_manifest_entries']} 条，"
        f"移除已注销用户 {len(report['deleted_users_removed'])} 个"
    )
    for uid, stats in report["tenants"].items():
        print(
            f"  - {uid}: 正文版本 {stats['body_versions_checked']}，"
            f"受管文件 {stats['managed_files']}，设置 {stats['settings_count']}，"
            f"用量尝试 {stats['usage_attempts']}"
        )
    return 0


def cmd_list_upgrade_failures(args: argparse.Namespace) -> int:
    _configure_data_dir(getattr(args, "data_dir", None))
    admin_db.init_db_sync()
    failures = admin_db.list_tenant_upgrade_failures()
    if not failures:
        print("没有租户升级失败记录")
        return 0
    for item in failures:
        print(
            f"{item['user_id']} failed_at={item['failed_at']} "
            f"{item['from_version']}->{item['target_version']} backup={item['backup_path']}"
        )
        print(f"  {item['error']}")
    return 0


def cmd_clear_upgrade_failure(args: argparse.Namespace) -> int:
    _configure_data_dir(getattr(args, "data_dir", None))
    admin_db.init_db_sync()
    admin_db.clear_tenant_upgrade_failure(args.user_id)
    print(f"已清除租户升级失败隔离标记: {args.user_id}")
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

    p = sub.add_parser("unlock-login", help="紧急解除管理员登录/2FA 防爆破锁定")
    p.add_argument("--username", default="", help="指定用户名；留空则清除全部锁定记录")
    p.set_defaults(func=cmd_unlock_login)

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

    p = sub.add_parser("backup", help="备份管理库、各租户 learnflow.db 一致快照与受管文件")
    p.add_argument("--out", required=True, help="新的备份目录（必须不存在，不会覆盖已有备份）")
    p.add_argument("--data-dir", default="", help="源数据目录（默认 DATA_DIR/settings.data_dir）")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("restore", help="离线恢复到全新隔离目录并校验（不覆盖线上数据）")
    p.add_argument("--backup", required=True, help="备份目录")
    p.add_argument("--target", required=True, help="全新的隔离目标目录（不得位于当前数据目录内）")
    p.add_argument("--data-dir", default="", help="当前数据目录，用于重放备份之后的删除清单")
    p.add_argument(
        "--deletion-manifest",
        action="append",
        default=[],
        help="额外删除清单文件或包含 deletion_manifest.json 的目录（可重复）",
    )
    p.set_defaults(func=cmd_restore)

    p = sub.add_parser("list-upgrade-failures", help="列出被升级失败隔离的租户")
    p.add_argument("--data-dir", default="")
    p.set_defaults(func=cmd_list_upgrade_failures)

    p = sub.add_parser("clear-upgrade-failure", help="清除指定租户的升级失败隔离标记")
    p.add_argument("--user-id", required=True)
    p.add_argument("--data-dir", default="")
    p.set_defaults(func=cmd_clear_upgrade_failure)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd not in ("backup", "restore"):
        _configure_data_dir(getattr(args, "data_dir", None))
        admin_db.init_db_sync()
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
