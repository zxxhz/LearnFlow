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

    # 目标库写入前先释放租户库缓存与句柄（issue 24：Windows 下旧句柄会阻止替换/删除）
    reset_tenant_cache()
    tmp_target = target.with_name(target.name + ".import_tmp")
    backup = target.with_name(target.name + ".import_bak")
    tmp_all = [tmp_target, *_sidecars(tmp_target)]
    bak_all = [backup, *_sidecars(backup)]
    target_all = [target, *_sidecars(target)]

    # 上一次异常中断遗留：若备份在而正式目标缺失，先恢复备份再继续
    if backup.exists() and not target.exists():
        try:
            _move_with_sidecars(backup, target)
        except OSError:
            pass
    # 清理过期临时文件（不动 recovery 后仍存在的备份）
    _unlink_quiet(tmp_all)
    if backup.exists() and target.exists():
        _unlink_quiet(bak_all)

    # 1. 生成一致快照到临时文件并校验完整性（源库不受影响）
    try:
        _sqlite_snapshot_verified(legacy, tmp_target)
    except SystemExit:
        _unlink_quiet(tmp_all)
        raise
    except Exception as exc:
        _unlink_quiet(tmp_all)
        raise SystemExit(f"旧版数据库迁移失败（原目标未改动）: {exc}") from exc

    # 2. 覆盖已有目标：先把原目标（含其 -wal/-shm 残留，即使主库缺失）整体移开，
    #    成功替换后才删除旧份；任一步失败则还原原目标，避免「覆盖前先删旧 WAL/SHM」造成半更新。
    moved_old: list[tuple[Path, Path]] = []
    moved_new: list[tuple[Path, Path]] = []
    try:
        if target.exists():
            moved_old = _move_with_sidecars(target, backup)
        else:
            # 仅有旧配套文件（主库缺失）：也移开，防止污染新库
            for s, d in zip(_sidecars(target), _sidecars(backup)):
                if s.exists():
                    s.replace(d)
                    moved_old.append((s, d))
        moved_new = _move_with_sidecars(tmp_target, target)
    except Exception as exc:
        # 回滚：先撤回新文件（如已部分移入），再把旧目标/旧 WAL/SHM 还原
        if moved_new:
            _restore_moved(moved_new)
        if moved_old:
            _restore_moved(moved_old)
        _unlink_quiet(tmp_all)
        raise SystemExit(f"旧版数据库迁移失败（原目标已恢复）: {exc}") from exc

    # 3. 成功切换后删除移开的旧目标与其配套文件、清理临时残留
    _unlink_quiet(bak_all)
    _unlink_quiet(tmp_all)
    reset_tenant_cache()
    print(f"已将旧版数据库快照迁移到用户 {args.user_id} 的租户目录: {target}")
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

    return parser


def main(argv: list[str] | None = None) -> int:
    admin_db.init_db_sync()
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    sys.exit(main())
