"""云端租户独立学习库（learnflow.db）异步 SQLite 引擎池与密钥轮换。

- 每个 API 用户一份 ``data/users/<user_id>/learnflow.db``，绝不触碰旧 ``relay.db``。
- 引擎按 LRU 缓存并限制数量（默认 32，可用 ``SERVER_MAX_TENANT_ENGINES`` 覆盖）；
  超限仅淘汰空闲（refcount == 0）且非 draining 的引擎，in-flight 会话绝不阻塞其他账号。
- 打开会话前校验管理库用户存在、enabled、未 deleting、session_gen 匹配；不通过直接抛错，
  不创建目录、不创建数据库文件。
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import shutil
import sqlite3
from typing import Any, AsyncIterator, Optional

from sqlalchemy import event, text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from learnflow_core.secretbox import EnvSecretBox, SecretBoxUnavailableError
from learnflow_core.workspace import WorkspaceError

from server.admin_db import admin_db, now_iso
from server.config import settings
from server.tenancy import get_tenants_root

logger = logging.getLogger("server.tenant_db")

DEFAULT_MAX_ENGINES = 32
DEFAULT_BUSY_TIMEOUT_MS = 30000
CURRENT_SCHEMA_VERSION = 1


class TenantSchemaError(WorkspaceError):
    """租户库 schema 版本/升级错误（应阻断该租户写入并提示恢复）。"""

    code = "TENANT_SCHEMA_ERROR"

    def __init__(
        self,
        message: str,
        *,
        user_id: str = "",
        code: Optional[str] = None,
        backup_path: str = "",
    ) -> None:
        super().__init__(message)
        self.user_id = str(user_id)
        self.code = str(code or self.code)
        self.backup_path = str(backup_path or "")


class TenantSchemaVersionError(TenantSchemaError):
    """租户库 schema_version 高于当前服务端支持版本。"""

    code = "TENANT_SCHEMA_VERSION_TOO_NEW"


class TenantSchemaUpgradeError(TenantSchemaError):
    """租户库升级失败或处于升级失败隔离状态。"""

    code = "TENANT_SCHEMA_UPGRADE_FAILED"

SCHEMA_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tenant_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tenant_secrets (
        key TEXT PRIMARY KEY,
        ciphertext TEXT NOT NULL,
        key_version TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_state (
        domain TEXT PRIMARY KEY,
        cursor TEXT NOT NULL DEFAULT '',
        base_revision TEXT NOT NULL DEFAULT '',
        enabled INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tombstones (
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        deleted_at TEXT NOT NULL,
        PRIMARY KEY (entity_type, entity_id)
    )
    """,
    # ---- 批次 5 第二轮：三方基准、冲突、同步操作幂等与设备游标 ----
    """
    CREATE TABLE IF NOT EXISTS sync_bases (
        domain TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        base_revision TEXT NOT NULL DEFAULT '',
        base_digest TEXT NOT NULL DEFAULT '',
        base_snapshot TEXT NOT NULL DEFAULT 'null',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (domain, entity_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_conflicts (
        id TEXT PRIMARY KEY,
        domain TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'fields',
        status TEXT NOT NULL DEFAULT 'open',
        local_json TEXT NOT NULL DEFAULT 'null',
        remote_json TEXT NOT NULL DEFAULT 'null',
        base_json TEXT NOT NULL DEFAULT 'null',
        base_revision TEXT NOT NULL DEFAULT '',
        local_revision TEXT NOT NULL DEFAULT '',
        remote_revision TEXT NOT NULL DEFAULT '',
        resolution TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        resolved_at TEXT,
        resolved_revision TEXT NOT NULL DEFAULT '',
        resolved_payload_json TEXT NOT NULL DEFAULT 'null',
        resolved_deleted INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_sync_conflicts_open
    ON sync_conflicts(domain, entity_id) WHERE status = 'open'
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_operations (
        device_id TEXT NOT NULL,
        operation_id TEXT NOT NULL,
        input_digest TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ok',
        response_json TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        PRIMARY KEY (device_id, operation_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_cursors (
        device_id TEXT NOT NULL,
        domain TEXT NOT NULL,
        cursor TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (device_id, domain)
    )
    """,
    # ---- 批次 1：云端课程、文档版本、段落索引与幂等记录 ----
    """
    CREATE TABLE IF NOT EXISTS courses (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        topic TEXT NOT NULL DEFAULT '',
        level TEXT,
        outline TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'ready',
        course_settings TEXT NOT NULL DEFAULT '{}',
        scope TEXT,
        chapter_count INTEGER,
        outline_version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_courses_updated ON courses(updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS documents (
        id TEXT PRIMARY KEY,
        course_id TEXT NOT NULL REFERENCES courses(id) ON DELETE CASCADE,
        chapter_index INTEGER NOT NULL,
        title TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        file_path TEXT,
        summary TEXT,
        status TEXT NOT NULL DEFAULT 'done',
        source TEXT NOT NULL DEFAULT 'generated',
        updated_at TEXT NOT NULL,
        error TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_documents_course ON documents(course_id, chapter_index)
    """,
    """
    CREATE TABLE IF NOT EXISTS document_versions (
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        version INTEGER NOT NULL,
        file_path TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (document_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sections (
        id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        version INTEGER NOT NULL,
        order_index INTEGER NOT NULL,
        block_type TEXT NOT NULL,
        heading_path TEXT NOT NULL DEFAULT '[]',
        content_hash TEXT NOT NULL,
        text_excerpt TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_sections_document ON sections(document_id, order_index)
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS fts_sections USING fts5(
        document_id UNINDEXED, section_id UNINDEXED, heading, body
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS course_imports (
        import_id TEXT PRIMARY KEY,
        spec_digest TEXT NOT NULL,
        course_id TEXT NOT NULL DEFAULT '',
        response_json TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS idempotency_keys (
        operation TEXT NOT NULL,
        request_id TEXT NOT NULL,
        input_digest TEXT NOT NULL,
        status_code INTEGER NOT NULL DEFAULT 0,
        response_json TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        PRIMARY KEY (operation, request_id)
    )
    """,
    # ---- 批次 1：批注与批注会话 ----
    """
    CREATE TABLE IF NOT EXISTS annotations (
        id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        section_id TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        exact TEXT NOT NULL,
        prefix TEXT NOT NULL DEFAULT '',
        suffix TEXT NOT NULL DEFAULT '',
        start_offset INTEGER NOT NULL DEFAULT 0,
        end_offset INTEGER NOT NULL DEFAULT 0,
        color TEXT NOT NULL DEFAULT 'yellow',
        note TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        is_auto INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_annotations_document ON annotations(document_id, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_annotations_section ON annotations(section_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL DEFAULT 'annotation',
        annotation_id TEXT UNIQUE REFERENCES annotations(id) ON DELETE CASCADE,
        context_type TEXT NOT NULL DEFAULT '',
        context_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        meta TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON messages(conversation_id, created_at)
    """,
    # ---- 批次 4 第一轮：云端 AI 助教写工具待确认记录 ----
    """
    CREATE TABLE IF NOT EXISTS assistant_tool_calls (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        turn_id TEXT NOT NULL DEFAULT '',
        session_gen INTEGER NOT NULL DEFAULT 0,
        confirm_seq INTEGER NOT NULL DEFAULT 0,
        tool_name TEXT NOT NULL,
        label TEXT NOT NULL DEFAULT '',
        summary TEXT NOT NULL DEFAULT '',
        destructive INTEGER NOT NULL DEFAULT 0,
        args_json TEXT NOT NULL DEFAULT '{}',
        target_resource_type TEXT NOT NULL DEFAULT '',
        target_resource_id TEXT NOT NULL DEFAULT '',
        target_version TEXT NOT NULL DEFAULT '',
        input_digest TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        decision TEXT NOT NULL DEFAULT '',
        result_json TEXT NOT NULL DEFAULT '',
        invalidate_json TEXT NOT NULL DEFAULT '[]',
        error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        decided_at TEXT,
        finished_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_assistant_tool_calls_conversation
    ON assistant_tool_calls(conversation_id, status, confirm_seq)
    """,
    # ---- 批次 4 第二轮：云端思维导图与 AI 修改确认 ----
    """
    CREATE TABLE IF NOT EXISTS mind_maps (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL DEFAULT '新建思维导图',
        topic TEXT NOT NULL DEFAULT '',
        root TEXT NOT NULL DEFAULT '{}',
        settings TEXT NOT NULL DEFAULT '{}',
        source TEXT NOT NULL DEFAULT 'manual',
        course_id TEXT,
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_mind_maps_updated ON mind_maps(updated_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS mindmap_tool_calls (
        id TEXT PRIMARY KEY,
        mindmap_id TEXT NOT NULL REFERENCES mind_maps(id) ON DELETE CASCADE,
        turn_id TEXT NOT NULL DEFAULT '',
        session_gen INTEGER NOT NULL DEFAULT 0,
        confirm_seq INTEGER NOT NULL,
        tool_name TEXT NOT NULL,
        args_json TEXT NOT NULL DEFAULT '{}',
        summary TEXT NOT NULL DEFAULT '',
        target_version INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending',
        decision TEXT NOT NULL DEFAULT '',
        result_json TEXT NOT NULL DEFAULT '',
        error TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        decided_at TEXT,
        finished_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_mindmap_tool_calls_mindmap
    ON mindmap_tool_calls(mindmap_id, status, confirm_seq)
    """,
    # ---- 批次 2：持久化生成任务、步骤检查点、调用尝试用量与进度事件 ----
    """
    CREATE TABLE IF NOT EXISTS generation_tasks (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL DEFAULT 'course_generate',
        course_id TEXT NOT NULL DEFAULT '',
        input_version INTEGER NOT NULL DEFAULT 1,
        dedupe_key TEXT NOT NULL DEFAULT '',
        session_gen INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'pending',
        request_json TEXT NOT NULL DEFAULT '{}',
        error TEXT,
        last_seq INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_generation_tasks_course
    ON generation_tasks(course_id, created_at DESC)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_generation_tasks_active_course
    ON generation_tasks(course_id)
    WHERE kind = 'course_generate' AND status IN ('pending', 'running')
    """,
    """
    CREATE TABLE IF NOT EXISTS task_steps (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL REFERENCES generation_tasks(id) ON DELETE CASCADE,
        course_id TEXT NOT NULL DEFAULT '',
        document_id TEXT NOT NULL DEFAULT '',
        chapter_index INTEGER NOT NULL DEFAULT 0,
        operation TEXT NOT NULL DEFAULT 'chapter',
        input_version INTEGER NOT NULL DEFAULT 1,
        round INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'pending',
        attempt_count INTEGER NOT NULL DEFAULT 0,
        output_file_path TEXT,
        output_content_hash TEXT,
        summary TEXT,
        meta_json TEXT,
        error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(task_id, chapter_index, operation, input_version, round)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_task_steps_task ON task_steps(task_id, chapter_index)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_task_steps_document ON task_steps(document_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS model_attempts (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL DEFAULT '',
        step_id TEXT NOT NULL DEFAULT '',
        chapter_index INTEGER NOT NULL DEFAULT 0,
        operation TEXT NOT NULL DEFAULT '',
        round INTEGER NOT NULL DEFAULT 1,
        scene TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'running',
        prompt_tokens INTEGER NOT NULL DEFAULT 0,
        completion_tokens INTEGER NOT NULL DEFAULT 0,
        total_tokens INTEGER NOT NULL DEFAULT 0,
        usage_estimated INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        duration_ms INTEGER
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_model_attempts_task ON model_attempts(task_id, started_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS task_events (
        task_id TEXT NOT NULL REFERENCES generation_tasks(id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        PRIMARY KEY (task_id, seq)
    )
    """,
    # ---- 批次 2 第二轮：知识点持久化 ----
    """
    CREATE TABLE IF NOT EXISTS knowledge_points (
        id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
        title TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        section_ids TEXT NOT NULL DEFAULT '[]',
        tags TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_knowledge_points_document
    ON knowledge_points(document_id, created_at)
    """,
    # ---- 批次 3 第一轮：课程练习、作答、小测、复做计划与学习时长 ----
    """
    CREATE TABLE IF NOT EXISTS exercises (
        id TEXT PRIMARY KEY,
        knowledge_point_id TEXT NOT NULL DEFAULT '',
        document_id TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL DEFAULT 'code',
        title TEXT NOT NULL DEFAULT '',
        task_md TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT '',
        skeleton_code TEXT NOT NULL DEFAULT '',
        expected_output TEXT NOT NULL DEFAULT '',
        reference_answer TEXT NOT NULL DEFAULT '',
        options TEXT NOT NULL DEFAULT '',
        answer TEXT NOT NULL DEFAULT '',
        quiz_id TEXT NOT NULL DEFAULT '',
        order_index INTEGER NOT NULL DEFAULT 0,
        hints TEXT NOT NULL DEFAULT '[]',
        reference_code TEXT NOT NULL DEFAULT '',
        is_hard_bone INTEGER NOT NULL DEFAULT 0,
        parent_exercise_id TEXT NOT NULL DEFAULT '',
        self_verified INTEGER NOT NULL DEFAULT 0,
        teaching_files TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_exercises_document
    ON exercises(document_id, knowledge_point_id, created_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_exercises_quiz ON exercises(quiz_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_exercises_parent ON exercises(parent_exercise_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS exercise_attempts (
        id TEXT PRIMARY KEY,
        exercise_id TEXT NOT NULL REFERENCES exercises(id) ON DELETE CASCADE,
        content TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'graded',
        exit_code INTEGER,
        stdout TEXT NOT NULL DEFAULT '',
        stderr TEXT NOT NULL DEFAULT '',
        duration_ms INTEGER,
        passed INTEGER,
        is_doubtful INTEGER NOT NULL DEFAULT 0,
        feedback TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        is_revoked INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_exercise_attempts_exercise
    ON exercise_attempts(exercise_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS quizzes (
        id TEXT PRIMARY KEY,
        document_id TEXT NOT NULL,
        course_id TEXT NOT NULL DEFAULT '',
        kp_ids TEXT NOT NULL DEFAULT '[]',
        title TEXT NOT NULL DEFAULT '随堂小测',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_quizzes_document ON quizzes(document_id, created_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS revisit_plans (
        id TEXT PRIMARY KEY,
        exercise_id TEXT NOT NULL,
        document_id TEXT NOT NULL DEFAULT '',
        knowledge_point_id TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT 'wrong',
        status TEXT NOT NULL DEFAULT 'waiting',
        next_date TEXT NOT NULL DEFAULT '',
        interval_days INTEGER NOT NULL DEFAULT 1,
        streak INTEGER NOT NULL DEFAULT 0,
        last_done_date TEXT NOT NULL DEFAULT '',
        skipped_date TEXT NOT NULL DEFAULT '',
        is_manual INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_revisit_plans_exercise
    ON revisit_plans(exercise_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_revisit_plans_status
    ON revisit_plans(status, next_date)
    """,
    """
    CREATE TABLE IF NOT EXISTS revisit_events (
        id TEXT PRIMARY KEY,
        plan_id TEXT NOT NULL DEFAULT '',
        exercise_id TEXT NOT NULL,
        day TEXT NOT NULL DEFAULT '',
        result TEXT NOT NULL DEFAULT 'failed',
        used_hint INTEGER NOT NULL DEFAULT 0,
        used_answer INTEGER NOT NULL DEFAULT 0,
        used_history INTEGER NOT NULL DEFAULT 0,
        content TEXT NOT NULL DEFAULT '',
        stdout TEXT NOT NULL DEFAULT '',
        stderr TEXT NOT NULL DEFAULT '',
        gap_days INTEGER NOT NULL DEFAULT 0,
        status_after TEXT NOT NULL DEFAULT 'waiting',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_revisit_events_exercise
    ON revisit_events(exercise_id, created_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_revisit_events_plan ON revisit_events(plan_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS study_days (
        day TEXT PRIMARY KEY,
        seconds INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL
    )
    """,
    # ---- 批次 3 第二轮：独立题库（题库课程、题库、题目、作答） ----
    """
    CREATE TABLE IF NOT EXISTS bank_courses (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        description TEXT NOT NULL DEFAULT '',
        linked_course_id TEXT NOT NULL DEFAULT '',
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS question_banks (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        source_file TEXT NOT NULL DEFAULT '',
        question_count INTEGER NOT NULL DEFAULT 0,
        ai_prompt TEXT NOT NULL DEFAULT '',
        bank_course_id TEXT NOT NULL DEFAULT '',
        chapter_order INTEGER NOT NULL DEFAULT 0,
        sort_order INTEGER NOT NULL DEFAULT 0,
        document_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_qbanks_course ON question_banks(bank_course_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_qbanks_document ON question_banks(document_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS bank_questions (
        id TEXT PRIMARY KEY,
        bank_id TEXT NOT NULL REFERENCES question_banks(id) ON DELETE CASCADE,
        seq INTEGER NOT NULL,
        qtype TEXT NOT NULL,
        title TEXT NOT NULL,
        options TEXT NOT NULL DEFAULT '[]',
        answer TEXT NOT NULL DEFAULT '',
        answer_raw TEXT NOT NULL DEFAULT '',
        difficulty TEXT NOT NULL DEFAULT '',
        explanation TEXT NOT NULL DEFAULT '',
        ai_explanation TEXT NOT NULL DEFAULT '',
        images TEXT NOT NULL DEFAULT '[]',
        knowledge_point_id TEXT NOT NULL DEFAULT '',
        is_favorite INTEGER NOT NULL DEFAULT 0,
        is_key INTEGER NOT NULL DEFAULT 0,
        is_slain INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_bquestions_bank ON bank_questions(bank_id)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_bquestions_bank_seq ON bank_questions(bank_id, seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS bank_attempts (
        id TEXT PRIMARY KEY,
        bank_id TEXT NOT NULL,
        question_id TEXT NOT NULL REFERENCES bank_questions(id) ON DELETE CASCADE,
        content TEXT NOT NULL DEFAULT '',
        passed INTEGER NOT NULL DEFAULT 0,
        is_doubtful INTEGER NOT NULL DEFAULT 0,
        is_revoked INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_battempts_bank ON bank_attempts(bank_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_battempts_question ON bank_attempts(question_id, created_at)
    """,
    # ---- 批次 3 最后一轮：学习者画像与认知盲区 ----
    """
    CREATE TABLE IF NOT EXISTS learner_profiles (
        id TEXT PRIMARY KEY,
        background_summary TEXT NOT NULL DEFAULT '',
        socratic_mode INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL DEFAULT '',
        revision INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS learner_misconceptions (
        id TEXT PRIMARY KEY,
        topic TEXT NOT NULL DEFAULT '',
        tag TEXT NOT NULL DEFAULT '',
        evidence TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'active',
        resolved_at TEXT,
        scope TEXT NOT NULL DEFAULT 'general',
        source_type TEXT NOT NULL DEFAULT '',
        source_id TEXT NOT NULL DEFAULT '',
        evidence_sources TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_lmisconceptions_status
    ON learner_misconceptions(status, created_at DESC)
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_lmisconceptions_unique
    ON learner_misconceptions(scope, topic, tag)
    """,
)


async def _apply_tenant_migrations(conn: Any) -> None:
    """老租户库幂等补列（SQLite create_all 不会为已有表加列）。"""
    rows = (await conn.execute(text("PRAGMA table_info(courses)"))).all()
    existing = {str(row[1]) for row in rows}
    if existing and "outline_version" not in existing:
        await conn.execute(
            text(
                "ALTER TABLE courses ADD COLUMN outline_version INTEGER NOT NULL DEFAULT 1"
            )
        )
    step_rows = (await conn.execute(text("PRAGMA table_info(task_steps)"))).all()
    step_cols = {str(row[1]) for row in step_rows}
    if step_cols and "meta_json" not in step_cols:
        await conn.execute(text("ALTER TABLE task_steps ADD COLUMN meta_json TEXT"))
    attempt_rows = (await conn.execute(text("PRAGMA table_info(exercise_attempts)"))).all()
    attempt_cols = {str(row[1]) for row in attempt_rows}
    if attempt_cols:
        if "is_revoked" not in attempt_cols:
            await conn.execute(
                text(
                    "ALTER TABLE exercise_attempts ADD COLUMN is_revoked INTEGER NOT NULL DEFAULT 0"
                )
            )
        if "updated_at" not in attempt_cols:
            await conn.execute(
                text(
                    "ALTER TABLE exercise_attempts ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
                )
            )
    bank_attempt_rows = (await conn.execute(text("PRAGMA table_info(bank_attempts)"))).all()
    bank_attempt_cols = {str(row[1]) for row in bank_attempt_rows}
    if bank_attempt_cols:
        if "is_revoked" not in bank_attempt_cols:
            await conn.execute(
                text(
                    "ALTER TABLE bank_attempts ADD COLUMN is_revoked INTEGER NOT NULL DEFAULT 0"
                )
            )
        if "updated_at" not in bank_attempt_cols:
            await conn.execute(
                text(
                    "ALTER TABLE bank_attempts ADD COLUMN updated_at TEXT NOT NULL DEFAULT ''"
                )
            )
    bank_q_rows = (await conn.execute(text("PRAGMA table_info(bank_questions)"))).all()
    bank_q_cols = {str(row[1]) for row in bank_q_rows}
    if bank_q_cols:
        for col, ddl in (
            ("ai_explanation", "TEXT NOT NULL DEFAULT ''"),
            ("images", "TEXT NOT NULL DEFAULT '[]'"),
            ("knowledge_point_id", "TEXT NOT NULL DEFAULT ''"),
            ("is_favorite", "INTEGER NOT NULL DEFAULT 0"),
            ("is_key", "INTEGER NOT NULL DEFAULT 0"),
            ("is_slain", "INTEGER NOT NULL DEFAULT 0"),
            ("updated_at", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in bank_q_cols:
                await conn.execute(
                    text(f"ALTER TABLE bank_questions ADD COLUMN {col} {ddl}")
                )
    profile_rows = (await conn.execute(text("PRAGMA table_info(learner_profiles)"))).all()
    profile_cols = {str(row[1]) for row in profile_rows}
    if profile_cols and "revision" not in profile_cols:
        await conn.execute(
            text(
                "ALTER TABLE learner_profiles ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
            )
        )
    conv_rows = (await conn.execute(text("PRAGMA table_info(conversations)"))).all()
    conv_cols = {str(row[1]) for row in conv_rows}
    if conv_cols:
        if "context_type" not in conv_cols:
            await conn.execute(
                text(
                    "ALTER TABLE conversations ADD COLUMN context_type TEXT NOT NULL DEFAULT ''"
                )
            )
        if "context_id" not in conv_cols:
            await conn.execute(
                text(
                    "ALTER TABLE conversations ADD COLUMN context_id TEXT NOT NULL DEFAULT ''"
                )
            )
        await conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_conversations_assistant_session "
                "ON conversations(kind, context_type, context_id) "
                "WHERE kind = 'assistant'"
            )
        )
    mindmap_rows = (await conn.execute(text("PRAGMA table_info(mind_maps)"))).all()
    mindmap_cols = {str(row[1]) for row in mindmap_rows}
    if mindmap_cols and "version" not in mindmap_cols:
        await conn.execute(
            text("ALTER TABLE mind_maps ADD COLUMN version INTEGER NOT NULL DEFAULT 1")
        )
    misc_rows = (await conn.execute(text("PRAGMA table_info(learner_misconceptions)"))).all()
    misc_cols = {str(row[1]) for row in misc_rows}
    if misc_cols and "evidence_sources" not in misc_cols:
        await conn.execute(
            text(
                "ALTER TABLE learner_misconceptions ADD COLUMN "
                "evidence_sources TEXT NOT NULL DEFAULT '[]'"
            )
        )


async def _migrate_tenant_0_to_1(conn: Any) -> None:
    """0 -> 1：建立首个统一 schema（全新库或缺少 schema_meta 的早期空壳库）。"""
    for statement in SCHEMA_DDL:
        await conn.execute(text(statement))
    await _apply_tenant_migrations(conn)


# 按 schema_version 逐级升级；键为升级前版本号，值为异步迁移函数。
# 后续发布新表结构时只需追加迁移并提高 CURRENT_SCHEMA_VERSION。
_MIGRATION_STEPS: dict[int, Any] = {
    0: _migrate_tenant_0_to_1,
}


async def _ensure_current_schema(conn: Any, *, from_version: int, user_id: str) -> None:
    """按 schema_version 逐级升级到当前版本；已是最新时保持幂等补列兼容。"""
    if from_version > CURRENT_SCHEMA_VERSION:
        raise TenantSchemaVersionError(
            f"租户库 schema_version={from_version} 高于当前支持版本 "
            f"{CURRENT_SCHEMA_VERSION}，已拒绝打开；请升级服务端或恢复升级前备份",
            user_id=user_id,
            code="TENANT_SCHEMA_VERSION_TOO_NEW",
        )
    if from_version < CURRENT_SCHEMA_VERSION:
        version = int(from_version)
        while version < CURRENT_SCHEMA_VERSION:
            step = _MIGRATION_STEPS.get(version)
            if step is None:
                raise TenantSchemaError(
                    f"缺少租户库升级步骤：schema_version {version} -> {version + 1}",
                    user_id=user_id,
                )
            await step(conn)
            version += 1
            await conn.execute(
                text(
                    "INSERT INTO schema_meta (key, value) VALUES ('schema_version', :value) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
                ),
                {"value": str(version)},
            )
    else:
        # 同版本内的历史增量字段补齐（不改变版本号）
        for statement in SCHEMA_DDL:
            await conn.execute(text(statement))
        await _apply_tenant_migrations(conn)

    now = now_iso()
    await conn.execute(
        text(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES "
            "('workspace_id', :workspace_id)"
        ),
        {"workspace_id": user_id},
    )
    await conn.execute(
        text(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES "
            "('created_at', :created_at)"
        ),
        {"created_at": now},
    )
    await conn.execute(
        text(
            "INSERT INTO schema_meta (key, value) VALUES ('schema_version', :value) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        ),
        {"value": str(CURRENT_SCHEMA_VERSION)},
    )


def _inspect_schema_file(db_path: Path) -> tuple[int, bool]:
    """读取现有租户库的 schema_version；返回 (version, existing_db)。

    不修改数据库；空文件或不存在视为全新库（version=0, existing=False）。
    """
    try:
        if not db_path.exists() or db_path.stat().st_size == 0:
            return 0, False
    except OSError:
        return 0, False
    conn: Optional[sqlite3.Connection] = None
    try:
        try:
            src_uri = db_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(src_uri, uri=True, timeout=5.0)
        except sqlite3.Error:
            conn = sqlite3.connect(str(db_path), timeout=5.0)
        tables = {
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        if "schema_meta" not in tables:
            return 0, True
        row = conn.execute(
            "SELECT value FROM schema_meta WHERE key = 'schema_version'"
        ).fetchone()
        if row is None or not str(row[0] or "").strip():
            return 0, True
        try:
            return int(str(row[0]).strip()), True
        except ValueError as exc:
            raise TenantSchemaError(
                f"租户库 schema_version 非法：{row[0]!r}"
            ) from exc
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass


def _backup_before_upgrade(user_id: str, db_path: Path, from_version: int) -> Path:
    """升级前对单租户库做一致快照（SQLite backup API）并校验完整性。"""
    from server.backup import snapshot_sqlite_file

    backup_root = settings.data_dir / "backups" / "upgrades" / _safe_user_component(user_id)
    backup_root.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = backup_root / (
        f"learnflow-v{from_version}-to-v{CURRENT_SCHEMA_VERSION}-{stamp}.db"
    )
    tmp = target.with_name(target.name + ".partial")
    try:
        snapshot_sqlite_file(db_path, tmp)
        tmp.replace(target)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _restore_sqlite_from_backup(backup_path: Path, db_path: Path) -> None:
    """升级失败后把原库快照还原回原位（清理 -wal/-shm 残留）。"""
    tmp = db_path.with_name(db_path.name + ".restore_tmp")
    try:
        shutil.copyfile(backup_path, tmp)
        for suffix in ("-wal", "-shm"):
            side = Path(str(db_path) + suffix)
            try:
                side.unlink(missing_ok=True)
            except OSError:
                pass
        tmp.replace(db_path)
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _safe_user_component(user_id: str) -> str:
    safe = "".join(ch for ch in str(user_id) if ch.isalnum() or ch in ("-", "_"))
    if not safe or safe != str(user_id):
        raise WorkspaceError(f"非法租户标识：{user_id!r}")
    return safe


def _resolve_max_engines(explicit: Optional[int] = None) -> int:
    if explicit is not None:
        try:
            value = int(explicit)
        except (TypeError, ValueError):
            value = 0
        return value if value > 0 else DEFAULT_MAX_ENGINES
    raw = os.getenv("SERVER_MAX_TENANT_ENGINES", "").strip()
    if raw:
        try:
            value = int(raw)
            if value > 0:
                return value
        except ValueError:
            pass
    return DEFAULT_MAX_ENGINES


def _install_sqlite_pragmas(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _on_connect(dbapi_connection, _connection_record):  # noqa: ANN001
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute(f"PRAGMA busy_timeout={DEFAULT_BUSY_TIMEOUT_MS}")
        finally:
            cursor.close()


class _TenantSlot:
    """单租户引擎槽位。"""

    def __init__(self, *, user_id: str, db_path: Path, files_root: Path, engine: AsyncEngine) -> None:
        self.user_id = user_id
        self.db_path = db_path
        self.files_root = files_root
        self.engine = engine
        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            engine, expire_on_commit=False
        )
        self.refcount = 0
        self.last_used = 0.0
        self.draining = False
        self.idle_event = asyncio.Event()
        self.idle_event.set()


class TenantEnginePool:
    """按租户缓存的异步 SQLite 引擎池（WAL + 外键 + busy_timeout）。"""

    def __init__(self, max_engines: Optional[int] = None) -> None:
        self.max_engines = _resolve_max_engines(max_engines)
        self._slots: dict[str, _TenantSlot] = {}
        self._lock = asyncio.Lock()

    # ---------------- 路径 ----------------
    @staticmethod
    def tenant_dir(user_id: str) -> Path:
        safe = _safe_user_component(user_id)
        return get_tenants_root() / safe

    @staticmethod
    def db_path_for(user_id: str) -> Path:
        return TenantEnginePool.tenant_dir(user_id) / "learnflow.db"

    @staticmethod
    def files_root_for(user_id: str) -> Path:
        return TenantEnginePool.tenant_dir(user_id) / "files"

    # ---------------- 用户校验 ----------------
    @staticmethod
    def _validate_user(user_id: str, expected_session_gen: Optional[int]) -> dict[str, Any]:
        user = admin_db.get_api_user_by_id(user_id)
        if not user:
            raise WorkspaceError(f"租户不存在或已被删除：{user_id!r}")
        if not user.get("enabled", False):
            raise WorkspaceError(f"租户已被禁用：{user_id!r}")
        if user.get("deleting", False):
            raise WorkspaceError(f"租户正在删除中：{user_id!r}")
        if expected_session_gen is not None:
            actual_gen = user.get("session_gen", 1)
            try:
                actual_int = int(actual_gen)
            except (TypeError, ValueError):
                actual_int = -1
            if actual_int != int(expected_session_gen):
                raise WorkspaceError(
                    f"租户会话代次不匹配：期望 {expected_session_gen}，实际 {actual_gen!r}"
                )
        return user

    # ---------------- 引擎创建 ----------------
    async def _create_slot(self, user_id: str, files_root: Path, db_path: Path) -> _TenantSlot:
        try:
            from_version, existing_db = _inspect_schema_file(db_path)
        except TenantSchemaError as exc:
            msg = str(exc)
            try:
                admin_db.mark_tenant_upgrade_failed(
                    user_id,
                    from_version="",
                    target_version=str(CURRENT_SCHEMA_VERSION),
                    error=msg,
                )
            except Exception:  # noqa: BLE001
                pass
            raise TenantSchemaUpgradeError(msg, user_id=user_id) from exc

        if existing_db and from_version > CURRENT_SCHEMA_VERSION:
            msg = (
                f"租户库 schema_version={from_version} 高于当前支持版本 "
                f"{CURRENT_SCHEMA_VERSION}，已拒绝打开；请升级服务端或恢复升级前备份"
            )
            try:
                admin_db.mark_tenant_upgrade_failed(
                    user_id,
                    from_version=str(from_version),
                    target_version=str(CURRENT_SCHEMA_VERSION),
                    error=msg,
                )
            except Exception:  # noqa: BLE001
                pass
            raise TenantSchemaVersionError(msg, user_id=user_id)

        failure = admin_db.get_tenant_upgrade_failure(user_id)
        if failure:
            backup_hint = failure.get("backup_path") or "无"
            raise TenantSchemaUpgradeError(
                "租户库此前升级失败并已暂停写入："
                f"{failure.get('error') or '未知错误'}；请从升级前备份恢复后清除故障标记"
                f"（备份：{backup_hint}）",
                user_id=user_id,
                backup_path=str(failure.get("backup_path") or ""),
            )

        upgrade_backup: Optional[Path] = None
        if existing_db and from_version < CURRENT_SCHEMA_VERSION:
            try:
                upgrade_backup = await asyncio.to_thread(
                    _backup_before_upgrade, user_id, db_path, from_version
                )
            except Exception as exc:  # noqa: BLE001
                msg = (
                    f"租户库升级前备份失败，已暂停打开并保留原库（schema_version="
                    f"{from_version} -> {CURRENT_SCHEMA_VERSION}）：{exc}"
                )
                try:
                    admin_db.mark_tenant_upgrade_failed(
                        user_id,
                        from_version=str(from_version),
                        target_version=str(CURRENT_SCHEMA_VERSION),
                        error=msg,
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise TenantSchemaUpgradeError(msg, user_id=user_id) from exc

        db_path.parent.mkdir(parents=True, exist_ok=True)
        url = URL.create("sqlite+aiosqlite", database=str(db_path))
        engine = create_async_engine(url, connect_args={"timeout": 30})
        _install_sqlite_pragmas(engine)
        slot = _TenantSlot(user_id=user_id, db_path=db_path, files_root=files_root, engine=engine)
        try:
            async with engine.begin() as conn:
                await _ensure_current_schema(
                    conn,
                    from_version=from_version if existing_db else 0,
                    user_id=user_id,
                )
        except Exception as exc:  # noqa: BLE001
            await engine.dispose()
            if existing_db:
                if upgrade_backup is not None:
                    try:
                        await asyncio.to_thread(
                            _restore_sqlite_from_backup, upgrade_backup, db_path
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("升级失败后还原租户库快照失败：%s", user_id)
                msg = (
                    f"租户库升级到 schema_version={CURRENT_SCHEMA_VERSION} 失败，"
                    f"已隔离该租户并暂停写入；请从升级前备份恢复"
                    f"（备份：{upgrade_backup or '无'}）：{exc}"
                )
                try:
                    admin_db.mark_tenant_upgrade_failed(
                        user_id,
                        from_version=str(from_version),
                        target_version=str(CURRENT_SCHEMA_VERSION),
                        error=msg,
                        backup_path=str(upgrade_backup or ""),
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise TenantSchemaUpgradeError(
                    msg,
                    user_id=user_id,
                    backup_path=str(upgrade_backup or ""),
                ) from exc
            raise
        if upgrade_backup is not None:
            try:
                admin_db.clear_tenant_upgrade_failure(user_id)
            except Exception:  # noqa: BLE001
                pass
        return slot

    def _evict_over_capacity_locked(self) -> list[AsyncEngine]:
        """调用方持锁；仅摘除空闲（refcount == 0）LRU 引擎，dispose 由调用方在锁外完成。"""
        victims: list[AsyncEngine] = []
        while len(self._slots) > self.max_engines:
            candidates = [
                slot
                for slot in self._slots.values()
                if slot.refcount == 0 and not slot.draining
            ]
            if not candidates:
                break
            victim = min(candidates, key=lambda s: s.last_used)
            self._slots.pop(victim.user_id, None)
            victim.draining = True
            victims.append(victim.engine)
        return victims

    # ---------------- 会话上下文 ----------------
    @asynccontextmanager
    async def session(
        self,
        user_id: str,
        expected_session_gen: Optional[int] = None,
    ) -> AsyncIterator[AsyncSession]:
        safe = _safe_user_component(user_id)
        existing = self._slots.get(safe)
        if existing is not None and existing.draining:
            raise WorkspaceError(f"租户正在关闭：{safe!r}")
        self._validate_user(safe, expected_session_gen)

        files_root = self.files_root_for(safe)
        db_path = self.db_path_for(safe)

        victims: list[AsyncEngine] = []
        async with self._lock:
            slot = self._slots.get(safe)
            if slot is not None and slot.draining:
                raise WorkspaceError(f"租户正在关闭：{safe!r}")
            if slot is None:
                self._validate_user(safe, expected_session_gen)
                slot = await self._create_slot(safe, files_root, db_path)
                self._slots[safe] = slot
            slot.refcount += 1
            slot.last_used = asyncio.get_running_loop().time()
            slot.idle_event.clear()
            victims = self._evict_over_capacity_locked()

        for engine in victims:
            try:
                await engine.dispose()
            except Exception:  # noqa: BLE001
                pass

        try:
            async with slot.session_factory() as db_session:
                yield db_session
        finally:
            slot.refcount = max(0, slot.refcount - 1)
            slot.last_used = asyncio.get_running_loop().time()
            if slot.refcount == 0:
                slot.idle_event.set()

    # ---------------- 关闭 ----------------
    async def close_tenant(self, user_id: str, timeout: float = 5.0) -> None:
        safe = _safe_user_component(user_id)
        async with self._lock:
            slot = self._slots.get(safe)
            if slot is None:
                return
            slot.draining = True
            wait_needed = slot.refcount > 0
            wait_event = slot.idle_event
        if wait_needed:
            try:
                await asyncio.wait_for(wait_event.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                raise TimeoutError("租户仍有活动会话，暂停清理，稍后重试")
        async with self._lock:
            current = self._slots.get(safe)
            if current is slot:
                self._slots.pop(safe, None)
        try:
            await slot.engine.dispose()
        except Exception:  # noqa: BLE001
            pass

    async def close_all(self) -> None:
        async with self._lock:
            slots = list(self._slots.values())
            self._slots.clear()
            for slot in slots:
                slot.draining = True
        for slot in slots:
            try:
                await slot.engine.dispose()
            except Exception:  # noqa: BLE001
                pass

    # ---------------- 观测辅助 ----------------
    def cached_user_ids(self) -> list[str]:
        return list(self._slots.keys())


tenant_engine_pool = TenantEnginePool()


async def rotate_tenant_secrets(
    pool: TenantEnginePool,
    user_id: str,
    secret_box: EnvSecretBox,
    batch_size: int = 100,
) -> dict[str, int]:
    """分批把租户库内旧主密钥加密的 ``tenant_secrets`` 行重加密为当前主密钥。"""
    if not secret_box.is_configured:
        raise SecretBoxUnavailableError("未配置密钥封装盒，无法轮换租户密钥")
    batch = max(1, int(batch_size))
    reencrypted = 0
    primary = secret_box.primary_key_id
    async with pool.session(user_id) as db_session:
        last_key = ""
        while True:
            rows = (
                await db_session.execute(
                    text(
                        "SELECT key, ciphertext, key_version FROM tenant_secrets "
                        "WHERE key > :last_key ORDER BY key LIMIT :limit"
                    ),
                    {"last_key": last_key, "limit": batch},
                )
            ).mappings().all()
            if not rows:
                break
            now = now_iso()
            for row in rows:
                last_key = row["key"]
                ciphertext = row["ciphertext"]
                version = row["key_version"]
                if version == primary and not secret_box.needs_reencrypt(ciphertext):
                    continue
                plaintext = secret_box.decrypt(ciphertext)
                new_ciphertext, new_key_id = secret_box.encrypt(plaintext)
                await db_session.execute(
                    text(
                        "UPDATE tenant_secrets SET ciphertext = :ciphertext, "
                        "key_version = :key_version, updated_at = :updated_at WHERE key = :key"
                    ),
                    {
                        "ciphertext": new_ciphertext,
                        "key_version": new_key_id,
                        "updated_at": now,
                        "key": row["key"],
                    },
                )
                reencrypted += 1
            await db_session.commit()
        remaining_old = 0
        if primary is not None:
            count_rows = (
                await db_session.execute(
                    text("SELECT ciphertext, key_version FROM tenant_secrets")
                )
            ).mappings().all()
            for row in count_rows:
                if row["key_version"] != primary or secret_box.needs_reencrypt(row["ciphertext"]):
                    remaining_old += 1
    return {"reencrypted": reencrypted, "remaining_old": remaining_old}


__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "TenantEnginePool",
    "TenantSchemaError",
    "TenantSchemaUpgradeError",
    "TenantSchemaVersionError",
    "tenant_engine_pool",
    "rotate_tenant_secrets",
    "SCHEMA_DDL",
]
