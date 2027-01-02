"""批次 0.3a-1 定向验收：EnvSecretBox 轮换与云端租户 learnflow.db 引擎池。"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import text

from learnflow_core.secretbox import (
    EnvSecretBox,
    SecretBoxDecryptError,
    SecretBoxUnavailableError,
)
from learnflow_core.workspace import WorkspaceError

from server._test_support import IsolatedEnv
from server.admin_db import admin_db, now_iso
from server.tenant_db import TenantEnginePool, rotate_tenant_secrets, tenant_engine_pool
from server.workspace import ServerLearningWorkspace


class SecretBoxAndTenantStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.env = IsolatedEnv().start()
        await tenant_engine_pool.close_all()

    async def asyncTearDown(self) -> None:
        await tenant_engine_pool.close_all()
        self.env.stop()

    def _relay_dbs(self) -> list[Path]:
        return list(self.env.tmp_dir.rglob("relay.db"))

    async def test_env_secret_box_rotation_roundtrip(self) -> None:
        empty = EnvSecretBox("")
        self.assertFalse(empty.is_configured)
        self.assertIsNone(empty.primary_key_id)
        with self.assertRaises(SecretBoxUnavailableError):
            empty.encrypt("top-secret")
        self.assertFalse(empty.needs_reencrypt("whatever"))

        box1 = EnvSecretBox(" k1 , ")
        self.assertTrue(box1.is_configured)
        ciphertext, key_id = box1.encrypt("我的云端模型密钥")
        self.assertTrue(ciphertext.startswith("v1:"))
        self.assertEqual(key_id, box1.primary_key_id)
        self.assertEqual(box1.decrypt(ciphertext), "我的云端模型密钥")
        self.assertFalse(box1.needs_reencrypt(ciphertext))
        self.assertTrue(box1.needs_reencrypt("legacy-plaintext"))

        box21 = EnvSecretBox("k2,k1")
        self.assertNotEqual(box21.primary_key_id, key_id)
        self.assertEqual(box21.decrypt(ciphertext), "我的云端模型密钥")
        self.assertTrue(box21.needs_reencrypt(ciphertext))
        with self.assertRaises(SecretBoxDecryptError):
            EnvSecretBox("other").decrypt(ciphertext)

        user, _ = self.env.create_user(name="轮换用户")
        uid = str(user["id"])
        now = now_iso()
        async with tenant_engine_pool.session(uid) as db_session:
            await db_session.execute(
                text(
                    "INSERT INTO tenant_secrets (key, ciphertext, key_version, updated_at) "
                    "VALUES (:key, :ciphertext, :key_version, :updated_at)"
                ),
                {
                    "key": "server_llm_api_key",
                    "ciphertext": ciphertext,
                    "key_version": key_id,
                    "updated_at": now,
                },
            )
            # 额外塞入两行旧密文以覆盖 batch_size 分批
            for idx in range(2):
                ct, kid = box1.encrypt(f"extra-{idx}")
                await db_session.execute(
                    text(
                        "INSERT INTO tenant_secrets (key, ciphertext, key_version, updated_at) "
                        "VALUES (:key, :ciphertext, :key_version, :updated_at)"
                    ),
                    {
                        "key": f"extra_{idx}",
                        "ciphertext": ct,
                        "key_version": kid,
                        "updated_at": now,
                    },
                )
            await db_session.commit()

        result = await rotate_tenant_secrets(
            tenant_engine_pool, uid, box21, batch_size=2
        )
        self.assertEqual(result, {"reencrypted": 3, "remaining_old": 0})

        box2 = EnvSecretBox("k2")
        async with tenant_engine_pool.session(uid) as db_session:
            rows = (
                await db_session.execute(
                    text("SELECT key, ciphertext, key_version FROM tenant_secrets")
                )
            ).mappings().all()
        by_key = {row["key"]: row for row in rows}
        self.assertEqual(len(by_key), 3)
        for row in rows:
            self.assertEqual(row["key_version"], box2.primary_key_id)
            self.assertFalse(box2.needs_reencrypt(row["ciphertext"]))
        self.assertEqual(box2.decrypt(by_key["server_llm_api_key"]["ciphertext"]), "我的云端模型密钥")
        self.assertEqual(box2.decrypt(by_key["extra_0"]["ciphertext"]), "extra-0")
        self.assertEqual(box2.decrypt(by_key["extra_1"]["ciphertext"]), "extra-1")
        self.assertEqual(self._relay_dbs(), [])

    async def test_two_accounts_have_isolated_learnflow_db(self) -> None:
        user_a, _ = self.env.create_user(name="账号A")
        user_b, _ = self.env.create_user(name="账号B")
        uid_a, uid_b = str(user_a["id"]), str(user_b["id"])

        async with tenant_engine_pool.session(uid_a) as sa:
            await sa.execute(
                text(
                    "INSERT INTO tenant_settings (key, value, updated_at) VALUES ('theme', 'a', :ts)"
                ),
                {"ts": now_iso()},
            )
            await sa.commit()
        async with tenant_engine_pool.session(uid_b) as sb:
            rows = (
                await sb.execute(text("SELECT key FROM tenant_settings"))
            ).scalars().all()
            await sb.execute(
                text(
                    "INSERT INTO tenant_settings (key, value, updated_at) VALUES ('theme', 'b', :ts)"
                ),
                {"ts": now_iso()},
            )
            await sb.commit()

        self.assertEqual(rows, [])

        db_a = tenant_engine_pool.db_path_for(uid_a)
        db_b = tenant_engine_pool.db_path_for(uid_b)
        self.assertTrue(db_a.is_file())
        self.assertTrue(db_b.is_file())
        self.assertNotEqual(db_a, db_b)
        self.assertEqual(db_a.name, "learnflow.db")
        self.assertEqual(db_b.name, "learnflow.db")
        self.assertTrue(db_a.parent.name == uid_a and db_b.parent.name == uid_b)
        self.assertEqual(self._relay_dbs(), [])

        async with tenant_engine_pool.session(uid_a) as sa:
            val_a = (
                await sa.execute(text("SELECT value FROM tenant_settings WHERE key='theme'"))
            ).scalar_one()
            meta = dict(
                (await sa.execute(text("SELECT key, value FROM schema_meta"))).all()
            )
        self.assertEqual(val_a, "a")
        self.assertEqual(meta["schema_version"], "1")
        self.assertEqual(meta["workspace_id"], uid_a)
        self.assertIn("created_at", meta)
        self.assertEqual(self._relay_dbs(), [])

    async def test_max_engines_one_busy_tenant_does_not_block_other(self) -> None:
        user_a, _ = self.env.create_user(name="并发A")
        user_b, _ = self.env.create_user(name="并发B")
        uid_a, uid_b = str(user_a["id"]), str(user_b["id"])

        pool = TenantEnginePool(max_engines=1)
        try:
            async with pool.session(uid_a) as sa:
                await sa.execute(
                    text(
                        "INSERT INTO tenant_settings (key, value, updated_at) "
                        "VALUES ('persist', 'from-a', :ts)"
                    ),
                    {"ts": now_iso()},
                )
                await sa.commit()
                # A 仍持有在途会话，B 打开不得阻塞
                async def open_b() -> str:
                    async with pool.session(uid_b) as sb:
                        await sb.execute(
                            text(
                                "INSERT INTO tenant_settings (key, value, updated_at) "
                                "VALUES ('persist', 'from-b', :ts)"
                            ),
                            {"ts": now_iso()},
                        )
                        await sb.commit()
                        return str(
                            (
                                await sb.execute(
                                    text("SELECT value FROM tenant_settings WHERE key='persist'")
                                )
                            ).scalar_one()
                        )

                self.assertEqual(await asyncio.wait_for(open_b(), timeout=3.0), "from-b")
            # 关闭/重建池后数据仍在
            await pool.close_all()
            rebuilt = TenantEnginePool(max_engines=1)
            try:
                async with rebuilt.session(uid_a) as sa:
                    val_a = (
                        await sa.execute(
                            text("SELECT value FROM tenant_settings WHERE key='persist'")
                        )
                    ).scalar_one()
                async with rebuilt.session(uid_b) as sb:
                    val_b = (
                        await sb.execute(
                            text("SELECT value FROM tenant_settings WHERE key='persist'")
                        )
                    ).scalar_one()
                self.assertEqual((val_a, val_b), ("from-a", "from-b"))
            finally:
                await rebuilt.close_all()
        finally:
            await pool.close_all()
        self.assertEqual(self._relay_dbs(), [])

    async def test_disabled_account_rejected_without_creating_dir(self) -> None:
        user, _ = self.env.create_user(name="禁用用户")
        uid = str(user["id"])
        admin_db.update_api_user(uid, enabled=False)

        with self.assertRaises(WorkspaceError):
            async with tenant_engine_pool.session(uid):
                pass
        self.assertFalse(tenant_engine_pool.tenant_dir(uid).exists())
        self.assertFalse(tenant_engine_pool.db_path_for(uid).exists())
        self.assertEqual(self._relay_dbs(), [])

        # 代次不匹配同样拒绝且不建目录
        user2, _ = self.env.create_user(name="代次用户")
        uid2 = str(user2["id"])
        with self.assertRaises(WorkspaceError):
            async with tenant_engine_pool.session(uid2, expected_session_gen=999):
                pass
        self.assertFalse(tenant_engine_pool.tenant_dir(uid2).exists())

        # deleting 标记（过渡期列未落地时按默认值读取，此处模拟已落地）
        user3, _ = self.env.create_user(name="删除中用户")
        uid3 = str(user3["id"])
        deleting_row = dict(admin_db.get_api_user_by_id(uid3) or {})
        deleting_row["deleting"] = True
        with patch.object(admin_db, "get_api_user_by_id", return_value=deleting_row):
            with self.assertRaises(WorkspaceError):
                async with tenant_engine_pool.session(uid3):
                    pass
        self.assertFalse(tenant_engine_pool.tenant_dir(uid3).exists())

    async def test_workspace_adapter_uses_tenant_pool_lazily(self) -> None:
        user, _ = self.env.create_user(name="工作空间用户")
        uid = str(user["id"])
        ws = ServerLearningWorkspace(uid, session_gen=1)
        self.assertIsInstance(ws.secret_box, EnvSecretBox)
        self.assertFalse(ws.files_root.exists())
        self.assertFalse(tenant_engine_pool.tenant_dir(uid).exists())

        cm = ws.session()
        self.assertFalse(ws.files_root.exists())
        self.assertFalse(tenant_engine_pool.tenant_dir(uid).exists())

        async with cm as db_session:
            await db_session.execute(
                text(
                    "INSERT INTO tenant_settings (key, value, updated_at) "
                    "VALUES ('ws', 'yes', :ts)"
                ),
                {"ts": now_iso()},
            )
            await db_session.commit()
        self.assertTrue(tenant_engine_pool.db_path_for(uid).is_file())
        self.assertEqual(self._relay_dbs(), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
