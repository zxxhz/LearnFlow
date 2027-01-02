"""批次 5 定向验收：备份/隔离目录恢复/校验与 schema_version 升级隔离。

仅使用临时目录，不访问真实数据或密钥。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from learnflow_core.workspace import WorkspaceError

from server import tenant_db
from server._test_support import IsolatedEnv
from server.admin_db import admin_db
from server.backup import BackupError, create_backup, restore_backup
from server.tenant_activity import tenant_activity
from server.tenant_db import (
    CURRENT_SCHEMA_VERSION,
    TenantSchemaUpgradeError,
    TenantSchemaVersionError,
    tenant_engine_pool,
)
from sqlalchemy import text


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BackupRestoreUpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.env = IsolatedEnv().start()
        await tenant_engine_pool.close_all()

    async def asyncTearDown(self) -> None:
        await tenant_engine_pool.close_all()
        self.env.stop()

    async def _seed_tenant(self, uid: str, content: str = "# 正文\n\n批次 5 备份验证内容。\n") -> dict:
        ts = "2027-01-01T00:00:00+00:00"
        tenant_dir = tenant_engine_pool.tenant_dir(uid)
        rel = "courses/c1/d1/v1.md"
        target = tenant_dir / "files" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        original = tenant_dir / "files" / "courses" / "c1" / "originals" / "00_notes.txt"
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_text("原件内容", encoding="utf-8")
        digest = _sha256(content.encode("utf-8"))
        async with tenant_engine_pool.session(uid) as db:
            await db.execute(
                text(
                    "INSERT INTO courses (id, title, topic, level, outline, status, "
                    "course_settings, scope, chapter_count, created_at, updated_at) "
                    "VALUES ('c1', '备份课程', '', NULL, '[]', 'ready', '{}', '', 1, :ts, :ts)"
                ),
                {"ts": ts},
            )
            await db.execute(
                text(
                    "INSERT INTO documents (id, course_id, chapter_index, title, version, "
                    "file_path, summary, status, source, updated_at, error) "
                    "VALUES ('d1', 'c1', 1, '第一章', 1, :rel, NULL, 'done', 'manual', :ts, NULL)"
                ),
                {"rel": rel, "ts": ts},
            )
            await db.execute(
                text(
                    "INSERT INTO document_versions (document_id, version, file_path, "
                    "content_hash, created_at) VALUES ('d1', 1, :rel, :h, :ts)"
                ),
                {"rel": rel, "h": digest, "ts": ts},
            )
            await db.execute(
                text(
                    "INSERT INTO tenant_settings (key, value, updated_at) "
                    "VALUES ('preferences', :v, :ts)"
                ),
                {"v": json.dumps({"theme": "light", "lang": "zh"}), "ts": ts},
            )
            await db.execute(
                text(
                    "INSERT INTO tenant_secrets (key, ciphertext, key_version, updated_at) "
                    "VALUES ('server_llm_api_key', 'v1:test-only-ciphertext', 'test-key', :ts)"
                ),
                {"ts": ts},
            )
            await db.execute(
                text(
                    "INSERT INTO model_attempts (id, task_id, step_id, chapter_index, operation, "
                    "round, scene, model, status, prompt_tokens, completion_tokens, total_tokens, "
                    "usage_estimated, error, started_at, finished_at, duration_ms) "
                    "VALUES ('a1', 't1', 's1', 0, 'test', 1, 'test', 'test-model', 'done', "
                    "        10, 5, 15, 0, NULL, :ts, :ts, 123)"
                ),
                {"ts": ts},
            )
            await db.commit()
        return {"rel": rel, "digest": digest, "content": content}

    async def test_backup_restore_isolated_validates_and_replays_deletions(self) -> None:
        user_a, _ = self.env.create_user(name="账号A")
        user_b, _ = self.env.create_user(name="账号B")
        user_c, _ = self.env.create_user(name="账号C")
        uid_a, uid_b, uid_c = str(user_a["id"]), str(user_b["id"]), str(user_c["id"])
        seeded_a = await self._seed_tenant(uid_a)
        await self._seed_tenant(uid_b, "# B 正文\n")
        await self._seed_tenant(uid_c, "# C 正文\n")
        # B 备份前已禁用，恢复后必须保持禁用
        admin_db.update_api_user(uid_b, enabled=False)

        backup_dir = self.env.tmp_dir / "backup-1"
        manifest = create_backup(backup_dir, data_dir=self.env.tmp_dir)
        self.assertEqual(manifest["format"], "learnflow-server-backup-v1")
        self.assertEqual(set(manifest["tenants"].keys()), {uid_a, uid_b, uid_c})
        self.assertTrue((backup_dir / "admin.db").is_file())
        self.assertTrue((backup_dir / "users" / uid_a / "learnflow.db").is_file())

        # 备份之后注销 C（写入可靠删除清单并清理租户目录）
        admin_db.mark_api_user_deleting(uid_c)
        await tenant_engine_pool.close_tenant(uid_c)
        shutil.rmtree(tenant_engine_pool.tenant_dir(uid_c), ignore_errors=True)
        self.assertTrue(admin_db.delete_api_user(uid_c))
        manifest_file = self.env.tmp_dir / "deletion_manifest.json"
        self.assertTrue(manifest_file.is_file())
        self.assertIn(uid_c, manifest_file.read_text(encoding="utf-8"))

        admin_db.update_api_user(uid_a, enabled=False)
        with self.assertRaises(BackupError):
            restore_backup(backup_dir, self.env.tmp_dir / "unsafe", live_data_dir=self.env.tmp_dir / "missing")
        restored = self.env.tmp_dir / "restored-isolated"
        report = restore_backup(
            backup_dir, restored, live_data_dir=self.env.tmp_dir
        )
        self.assertTrue(report["ok"])
        self.assertIn(uid_c, report["deleted_users_removed"])
        self.assertNotIn(uid_c, {u["id"] for u in report["users"]})
        self.assertEqual(report["tenants"][uid_a]["body_versions_checked"], 1)
        self.assertEqual(report["tenants"][uid_a]["settings_count"], 1)
        self.assertEqual(report["tenants"][uid_a]["secrets_count"], 1)
        self.assertEqual(report["tenants"][uid_a]["usage_attempts"], 1)
        self.assertEqual(report["tenants"][uid_a]["usage_tokens"], 15)
        self.assertTrue(report["validation"]["body_digests"])
        self.assertTrue(report["validation"]["settings"])
        self.assertTrue(report["validation"]["usage"])
        self.assertTrue(report["validation"]["disabled_state_preserved"])

        # 检查恢复后的管理库：C 已移除，B 仍禁用，删除清单保留
        conn = sqlite3.connect(str(restored / "admin.db"))
        try:
            conn.row_factory = sqlite3.Row
            rows = {
                str(r["id"]): r
                for r in conn.execute(
                    "SELECT id, enabled, deleting FROM api_users"
                ).fetchall()
            }
            self.assertIn(uid_a, rows)
            self.assertIn(uid_b, rows)
            self.assertNotIn(uid_c, rows)
            self.assertEqual(int(rows[uid_a]["enabled"]), 0)
            self.assertEqual(int(rows[uid_b]["enabled"]), 0)
            manifest_rows = conn.execute(
                "SELECT user_id FROM deletion_manifest WHERE user_id = ?", (uid_c,)
            ).fetchall()
            self.assertEqual(len(manifest_rows), 1)
        finally:
            conn.close()
        self.assertFalse((restored / "users" / uid_c).exists())
        self.assertTrue((restored / "users" / uid_a / "learnflow.db").is_file())
        restored_body = (
            restored / "users" / uid_a / "files" / seeded_a["rel"]
        ).read_text(encoding="utf-8")
        self.assertEqual(restored_body, seeded_a["content"])
        self.assertTrue(
            (
                restored
                / "users"
                / uid_a
                / "files"
                / "courses"
                / "c1"
                / "originals"
                / "00_notes.txt"
            ).is_file()
        )

        # 仅允许恢复到全新隔离目录：拒绝当前数据目录本身、租户目录内、非空目录
        with self.assertRaises(BackupError):
            restore_backup(backup_dir, self.env.tmp_dir, live_data_dir=self.env.tmp_dir)
        with self.assertRaises(BackupError):
            restore_backup(
                backup_dir,
                self.env.tmp_dir / "users" / "inside-live",
                live_data_dir=self.env.tmp_dir,
            )
        nonempty = self.env.tmp_dir / "nonempty-target"
        nonempty.mkdir()
        (nonempty / "x.txt").write_text("x", encoding="utf-8")
        with self.assertRaises(BackupError):
            restore_backup(backup_dir, nonempty, live_data_dir=self.env.tmp_dir)

        # 备份被篡改时恢复失败，不留下半成品目标
        tampered = self.env.tmp_dir / "backup-tampered"
        shutil.copytree(backup_dir, tampered)
        body_path = tampered / "users" / uid_a / "files" / seeded_a["rel"]
        body_path.write_text("被篡改正文", encoding="utf-8")
        bad_target = self.env.tmp_dir / "bad-restore"
        with self.assertRaises(BackupError):
            restore_backup(tampered, bad_target, live_data_dir=self.env.tmp_dir)
        self.assertFalse(bad_target.exists())

    async def test_backup_failure_keeps_previous_valid_backup(self) -> None:
        user_a, _ = self.env.create_user(name="备份失败验证")
        uid_a = str(user_a["id"])
        seeded = await self._seed_tenant(uid_a)
        backup1 = self.env.tmp_dir / "backup-ok"
        create_backup(backup1, data_dir=self.env.tmp_dir)
        self.assertTrue((backup1 / "manifest.json").is_file())

        # 模拟受管正文文件缺失：备份必须明确失败且不产生新备份
        (tenant_engine_pool.tenant_dir(uid_a) / "files" / seeded["rel"]).unlink()
        backup2 = self.env.tmp_dir / "backup-failed"
        with self.assertRaises(BackupError):
            create_backup(backup2, data_dir=self.env.tmp_dir)
        self.assertFalse(backup2.exists())
        self.assertTrue((backup1 / "manifest.json").is_file())
        # 上一次有效备份仍可恢复到隔离目录
        target = self.env.tmp_dir / "restore-from-ok"
        report = restore_backup(backup1, target, live_data_dir=self.env.tmp_dir)
        self.assertTrue(report["ok"])
        self.assertTrue((target / "users" / uid_a / "learnflow.db").is_file())

    async def test_schema_upgrade_backup_failure_isolation_and_future_reject(self) -> None:
        user_a, _ = self.env.create_user(name="升级成功")
        user_b, _ = self.env.create_user(name="升级失败")
        user_d, _ = self.env.create_user(name="未来版本")
        uid_a, uid_b, uid_d = str(user_a["id"]), str(user_b["id"]), str(user_d["id"])

        # 先正常建立当前版本租户库，再改回 schema_version=0 模拟待升级旧库
        for uid in (uid_a, uid_b, uid_d):
            async with tenant_engine_pool.session(uid) as db:
                await db.execute(
                    text(
                        "INSERT INTO tenant_settings (key, value, updated_at) "
                        "VALUES ('preferences', '{}', '2027-01-01T00:00:00+00:00')"
                    )
                )
                await db.commit()
        await tenant_engine_pool.close_all()
        for uid in (uid_a, uid_b):
            conn = sqlite3.connect(str(tenant_engine_pool.db_path_for(uid)))
            try:
                conn.execute(
                    "UPDATE schema_meta SET value = '0' WHERE key = 'schema_version'"
                )
                conn.commit()
            finally:
                conn.close()

        # A：逐库升级前备份并成功升级到当前版本
        async with tenant_engine_pool.session(uid_a) as db:
            version_a = (
                await db.execute(
                    text("SELECT value FROM schema_meta WHERE key = 'schema_version'")
                )
            ).scalar_one()
        self.assertEqual(str(version_a), str(CURRENT_SCHEMA_VERSION))
        upgrade_dir = self.env.tmp_dir / "backups" / "upgrades" / uid_a
        backups_a = list(upgrade_dir.glob("*.db"))
        self.assertEqual(len(backups_a), 1)
        snap = sqlite3.connect(str(backups_a[0]))
        try:
            self.assertEqual(
                str(
                    snap.execute(
                        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                    ).fetchone()[0]
                ),
                "0",
            )
        finally:
            snap.close()

        # B：升级步骤抛错 -> 暂停该租户、保留备份并还原原库；不影响其他租户
        async def _boom(_conn):
            raise RuntimeError("simulated migration failure")

        with patch.dict(tenant_db._MIGRATION_STEPS, {0: _boom}):
            with self.assertRaises(TenantSchemaUpgradeError) as ctx:
                async with tenant_engine_pool.session(uid_b) as db:
                    await db.execute(text("SELECT 1"))
            self.assertIn("升级", str(ctx.exception))
        failure = admin_db.get_tenant_upgrade_failure(uid_b)
        self.assertIsNotNone(failure)
        self.assertTrue(Path(failure["backup_path"]).is_file())
        # 原库已还原为 schema_version=0
        conn = sqlite3.connect(str(tenant_engine_pool.db_path_for(uid_b)))
        try:
            self.assertEqual(
                str(
                    conn.execute(
                        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                    ).fetchone()[0]
                ),
                "0",
            )
        finally:
            conn.close()
        # 后续仍被隔离拒绝，不重复升级
        with self.assertRaises(TenantSchemaUpgradeError):
            async with tenant_engine_pool.session(uid_b) as db:
                await db.execute(text("SELECT 1"))
        # A 和其他新租户不受影响
        async with tenant_engine_pool.session(uid_a) as db:
            self.assertEqual(
                str(
                    (
                        await db.execute(
                            text("SELECT value FROM schema_meta WHERE key = 'schema_version'")
                        )
                    ).scalar_one()
                ),
                str(CURRENT_SCHEMA_VERSION),
            )
        user_other, _ = self.env.create_user(name="其他租户")
        uid_other = str(user_other["id"])
        async with tenant_engine_pool.session(uid_other) as db:
            self.assertEqual(
                str(
                    (
                        await db.execute(
                            text("SELECT value FROM schema_meta WHERE key = 'schema_version'")
                        )
                    ).scalar_one()
                ),
                str(CURRENT_SCHEMA_VERSION),
            )
        # 清除隔离后可重试并升级成功，历史备份仍在
        admin_db.clear_tenant_upgrade_failure(uid_b)
        async with tenant_engine_pool.session(uid_b) as db:
            self.assertEqual(
                str(
                    (
                        await db.execute(
                            text("SELECT value FROM schema_meta WHERE key = 'schema_version'")
                        )
                    ).scalar_one()
                ),
                str(CURRENT_SCHEMA_VERSION),
            )
        self.assertTrue(Path(failure["backup_path"]).is_file())

        # D：未来版本必须拒绝打开且不修改库
        await tenant_engine_pool.close_all()
        conn = sqlite3.connect(str(tenant_engine_pool.db_path_for(uid_d)))
        try:
            conn.execute(
                "UPDATE schema_meta SET value = '999' WHERE key = 'schema_version'"
            )
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(TenantSchemaVersionError) as ctx:
            async with tenant_engine_pool.session(uid_d) as db:
                await db.execute(text("SELECT 1"))
        self.assertIn("高于", str(ctx.exception))
        self.assertIn("拒绝", str(ctx.exception))
        conn = sqlite3.connect(str(tenant_engine_pool.db_path_for(uid_d)))
        try:
            self.assertEqual(
                str(
                    conn.execute(
                        "SELECT value FROM schema_meta WHERE key = 'schema_version'"
                    ).fetchone()[0]
                ),
                "999",
            )
        finally:
            conn.close()
        # 未来版本库存在时备份会明确拒绝
        with self.assertRaises(BackupError):
            create_backup(self.env.tmp_dir / "backup-future", data_dir=self.env.tmp_dir)

    async def test_cli_backup_and_restore_only_to_isolated_dir(self) -> None:
        user, _ = self.env.create_user(name="CLI用户")
        uid = str(user["id"])
        await self._seed_tenant(uid)
        await tenant_engine_pool.close_all()
        repo_root = Path(__file__).resolve().parent.parent
        env = dict(os.environ)
        env["DATA_DIR"] = str(self.env.tmp_dir)
        out = self.env.tmp_dir / "cli-backup"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "server.admin_cli",
                "backup",
                "--out",
                str(out),
                "--data-dir",
                str(self.env.tmp_dir),
            ],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue((out / "manifest.json").is_file())
        target = self.env.tmp_dir / "cli-restore-isolated"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "server.admin_cli",
                "restore",
                "--backup",
                str(out),
                "--target",
                str(target),
                "--data-dir",
                str(self.env.tmp_dir),
            ],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue((target / "admin.db").is_file())
        self.assertTrue((target / "users" / uid / "learnflow.db").is_file())
        # 恢复到当前数据目录必须被 CLI 拒绝
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "server.admin_cli",
                "restore",
                "--backup",
                str(out),
                "--target",
                str(self.env.tmp_dir),
                "--data-dir",
                str(self.env.tmp_dir),
            ],
            cwd=str(repo_root),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        self.assertNotEqual(proc.returncode, 0)

    async def test_close_timeout_does_not_discard_busy_tenant(self):
        user, _ = self.env.create_user(name="仍有在途任务")
        uid = user["id"]
        async with tenant_engine_pool.session(uid):
            with self.assertRaises(TimeoutError):
                await tenant_engine_pool.close_tenant(uid, timeout=0.01)
            self.assertIn(uid, tenant_engine_pool.cached_user_ids())
        await tenant_engine_pool.close_tenant(uid)
        self.assertNotIn(uid, tenant_engine_pool.cached_user_ids())

    async def test_tenant_activity_waits_for_inflight_requests(self) -> None:
        uid = "activity-user"
        tenant_activity.enter(uid)
        try:
            self.assertFalse(await tenant_activity.wait_idle(uid, timeout=0.05))
            self.assertEqual(tenant_activity.count(uid), 1)
        finally:
            tenant_activity.leave(uid)
        self.assertTrue(await tenant_activity.wait_idle(uid, timeout=0.5))


if __name__ == "__main__":
    unittest.main()
