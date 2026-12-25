"""云端 SQLite 数据持久化与查询引擎。

支持：
1. 本地客户端推送上来的结构化数据（课程、文档讲义、题库、错题、思维导图、批注等）的批量事务存储与增量 Upsert。
2. 当本地 Worker 离线时，云端服务直接根据 SQLite 中的数据提供查询服务，实现外网随时查看讲义与题库。
3. 纯 Python 标准库 sqlite3 实现，开启 WAL 模式保证高并发读性能与极致稳定性。
"""
import asyncio
from contextlib import contextmanager
import threading
import json
import logging
import random
import re
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from server.config import settings
from server.prompt import format_correct_answer, judge_answer

logger = logging.getLogger("server.db")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _images_to_column(raw: Any) -> str:
    """题目 images 字段 → SQLite TEXT 列（JSON 数组字符串）。"""
    if raw is None:
        return "[]"
    if isinstance(raw, (list, dict)):
        return json.dumps(raw, ensure_ascii=False)
    s = str(raw).strip()
    return s or "[]"


def _images_to_list(raw: Any) -> list:
    """SQLite images 列/raw_json → 前端响应数组；损坏按空数组。"""
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:
        return []
    return parsed if isinstance(parsed, list) else []


_BANK_IMAGE_UPDATE_RE = re.compile(
    r"^data:image/(?:jpeg|png|webp|gif);base64,.+$", re.IGNORECASE | re.DOTALL
)


def _sanitize_images_update(raw: Any) -> list[str]:
    """云端改题 images 入参轻量清洗：最多 5 张、单张 ≤ 200 万字符、仅图片 data URL。"""
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for item in raw[:5]:
        if (
            isinstance(item, str)
            and len(item) <= 2_000_000
            and _BANK_IMAGE_UPDATE_RE.match(item)
        ):
            out.append(item)
    return out


class RelayDatabase:
    """云端数据存储引擎。"""

    def __init__(self, db_path: Optional[Path] = None):
        self.db_path = db_path or (settings.data_dir / "relay.db")

    _profile_lock = threading.Lock()

    # 题库写路径按 bank 粒度串行（v0.5.8 体检 P2，对齐桌面端 _bank_lock 模式）：
    # 云端此前全部 bank 写路径无锁、SELECT 在事务外，并发改题+作答存在判分/重判交错
    _bank_write_locks: dict = {}
    _bank_write_locks_guard = threading.Lock()

    @classmethod
    def _bank_write_lock(cls, bank_id: str) -> threading.Lock:
        with cls._bank_write_locks_guard:
            lock = cls._bank_write_locks.get(bank_id)
            if lock is None:
                lock = threading.Lock()
                cls._bank_write_locks[bank_id] = lock
            return lock

    @contextmanager
    def _get_connection(self):
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA foreign_keys = ON")
            yield conn
            if conn.in_transaction:
                conn.commit()
        except Exception:
            if conn.in_transaction:
                conn.rollback()
            raise
        finally:
            conn.close()

    def init_db_sync(self):
        """同步初始化表结构。"""
        with self._get_connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript("""
            CREATE TABLE IF NOT EXISTS courses (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                topic TEXT DEFAULT '',
                level TEXT,
                outline TEXT,
                status TEXT DEFAULT 'draft',
                course_settings TEXT DEFAULT '{}',
                scope TEXT,
                chapter_count INTEGER DEFAULT 0,
                created_at TEXT,
                updated_at TEXT,
                raw_json TEXT
            );

            CREATE TABLE IF NOT EXISTS documents (
                id TEXT PRIMARY KEY,
                course_id TEXT NOT NULL,
                chapter_index INTEGER DEFAULT 0,
                title TEXT NOT NULL,
                version INTEGER DEFAULT 1,
                content TEXT DEFAULT '',
                summary TEXT DEFAULT '',
                status TEXT DEFAULT 'done',
                source TEXT DEFAULT 'generated',
                created_at TEXT,
                updated_at TEXT,
                raw_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_docs_course ON documents(course_id);

            CREATE TABLE IF NOT EXISTS question_banks (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source_file TEXT DEFAULT '',
                question_count INTEGER DEFAULT 0,
                ai_prompt TEXT DEFAULT '',
                created_at TEXT,
                updated_at TEXT,
                raw_json TEXT
            );

            CREATE TABLE IF NOT EXISTS bank_questions (
                id TEXT PRIMARY KEY,
                bank_id TEXT NOT NULL,
                seq INTEGER DEFAULT 0,
                qtype TEXT DEFAULT 'single',
                title TEXT NOT NULL,
                options TEXT DEFAULT '[]',
                answer TEXT DEFAULT '',
                analysis TEXT DEFAULT '',
                difficulty TEXT DEFAULT '',
                images TEXT DEFAULT '[]',
                knowledge_point_id TEXT DEFAULT '',
                is_favorite INTEGER DEFAULT 0,
                is_key INTEGER DEFAULT 0,
                is_slain INTEGER DEFAULT 0,
                created_at TEXT,
                raw_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_bquestions_bank ON bank_questions(bank_id);

            CREATE TABLE IF NOT EXISTS bank_attempts (
                id TEXT PRIMARY KEY,
                bank_id TEXT NOT NULL,
                question_id TEXT NOT NULL,
                user_answer TEXT DEFAULT '',
                is_correct INTEGER DEFAULT 1,
                is_doubtful INTEGER DEFAULT 0,
                is_revoked INTEGER DEFAULT 0,
                created_at TEXT,
                raw_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_battempts_bank ON bank_attempts(bank_id);

            CREATE TABLE IF NOT EXISTS mistakes (
                id TEXT PRIMARY KEY,
                bank_id TEXT NOT NULL,
                question_id TEXT NOT NULL,
                wrong_count INTEGER DEFAULT 1,
                last_attempt_at TEXT,
                raw_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_mistakes_bank ON mistakes(bank_id);

            CREATE TABLE IF NOT EXISTS mindmaps (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                topic TEXT DEFAULT '',
                nodes TEXT DEFAULT '[]',
                created_at TEXT,
                updated_at TEXT,
                raw_json TEXT
            );

            CREATE TABLE IF NOT EXISTS annotations (
                id TEXT PRIMARY KEY,
                document_id TEXT NOT NULL,
                color TEXT DEFAULT 'yellow',
                note TEXT DEFAULT '',
                anchor TEXT DEFAULT '{}',
                status TEXT DEFAULT 'active',
                created_at TEXT,
                updated_at TEXT,
                raw_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_annotations_doc ON annotations(document_id);

            CREATE TABLE IF NOT EXISTS learner_profile (
                id TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS sync_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            -- 每用户租户库内的服务端元信息（如桌面端同步来的掌握阈值）；随租户库天然隔离
            CREATE TABLE IF NOT EXISTS server_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT
            );

            CREATE TABLE IF NOT EXISTS sync_tombstones (
                object_id TEXT PRIMARY KEY,
                kind TEXT NOT NULL,
                deleted_at TEXT
            );

            -- 每用户租户库内的私有配置（如云端大模型 API 配置）；管理员面板不可见
            CREATE TABLE IF NOT EXISTS user_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT
            );

            -- 每用户私有 AI 用量明细（云端大模型调用），仅用户本人接口可读
            CREATE TABLE IF NOT EXISTS ai_usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                date TEXT NOT NULL,
                scene TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                calls INTEGER NOT NULL DEFAULT 1,
                created_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_ai_usage_date ON ai_usage(date);
            """)

            # 轻量迁移：create 风格 DDL 不给已存在的表加列，按列名探测补齐（幂等）
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(bank_attempts)")
            if "is_revoked" not in {row[1] for row in cursor.fetchall()}:
                cursor.execute("ALTER TABLE bank_attempts ADD COLUMN is_revoked INTEGER DEFAULT 0")

            cursor.execute("PRAGMA table_info(bank_questions)")
            _bq_cols = {row[1] for row in cursor.fetchall()}
            for _col in ("is_favorite", "is_key", "is_slain"):
                if _col not in _bq_cols:
                    cursor.execute(
                        f"ALTER TABLE bank_questions ADD COLUMN {_col} INTEGER DEFAULT 0"
                    )
            if "images" not in _bq_cols:
                cursor.execute(
                    "ALTER TABLE bank_questions ADD COLUMN images TEXT DEFAULT '[]'"
                )
            if "knowledge_point_id" not in _bq_cols:
                cursor.execute(
                    "ALTER TABLE bank_questions ADD COLUMN knowledge_point_id TEXT DEFAULT ''"
                )

            # v0.5.5 一次性数据修复：撤回历史误触重答流水（marker 门控，幂等）
            self._revoke_misclick_double_submissions(cursor)

    def _revoke_misclick_double_submissions(self, cursor) -> None:
        """撤回「误触提交后退出重进重答」产生的错误流水（与桌面端 core/db.py 同签名同阈值）。

        Web 端刷题走服务端原生引擎，同样受恢复草稿重复提交 bug 影响。签名：同题
        「连续错误段 + 紧随正确收尾」总跨度 ≤ 10 分钟；一次性执行后落 sync_metadata
        标记，此后错题重刷等正常场景的快速答对绝不误撤。除 is_revoked 列外同步改写
        raw_json，使下次客户端 pull 时标记一并携带回桌面端。
        """
        key = "v0.5.5_revoke_misclick_double_submissions"
        if cursor.execute("SELECT 1 FROM sync_metadata WHERE key = ?", (key,)).fetchone():
            return

        rows = cursor.execute(
            "SELECT id, question_id, is_correct, created_at, raw_json FROM bank_attempts "
            "ORDER BY question_id, created_at"
        ).fetchall()
        by_q: dict = {}
        for aid, qid, ok, ts, raw in rows:
            by_q.setdefault(qid, []).append((aid, int(ok or 0), ts, raw))

        to_revoke: list[tuple[str, str]] = []  # (id, 新 raw_json)
        for seq in by_q.values():
            i = 0
            while i < len(seq):
                if seq[i][1] == 0:  # 连续错误段起点
                    j = i
                    while j < len(seq) and seq[j][1] == 0:
                        j += 1
                    if j < len(seq) and seq[j][1] == 1:  # 紧随正确收尾
                        try:
                            span = (
                                datetime.fromisoformat(seq[j][2]) - datetime.fromisoformat(seq[i][2])
                            ).total_seconds()
                        except ValueError:
                            span = -1.0  # 时间戳畸形宁可漏放不可误撤
                        if 0 <= span <= 600:
                            for k in range(i, j):
                                aid, _, _, raw = seq[k]
                                try:
                                    doc = json.loads(raw) if raw else {}
                                except Exception:
                                    doc = {}
                                doc["is_revoked"] = True
                                to_revoke.append((aid, json.dumps(doc, ensure_ascii=False)))
                    i = j
                else:
                    i += 1

        for aid, raw in to_revoke:
            cursor.execute(
                "UPDATE bank_attempts SET is_revoked = 1, raw_json = ? WHERE id = ?",
                (raw, aid),
            )
        cursor.execute(
            "INSERT OR REPLACE INTO sync_metadata (key, value, updated_at) VALUES (?, ?, ?)",
            (key, "done", datetime.now(timezone.utc).isoformat()),
        )
        if to_revoke:
            logging.getLogger(__name__).info(
                "数据修复：已撤回 %d 条误触重答流水（签名：错误 → 10 分钟内同题答对）",
                len(to_revoke),
            )

    async def init_db(self):
        """异步初始化数据库。"""
        await asyncio.to_thread(self.init_db_sync)

    _BANK_MASTERY_THRESHOLD_KEY = "bank_mastery_threshold"

    @staticmethod
    def _coerce_mastery_threshold(raw: Any) -> int:
        """掌握阈值统一夹取到 1–5；None/非法值回退默认 2。"""
        if raw is None or isinstance(raw, bool):
            return 2
        try:
            n = int(str(raw).strip()) if isinstance(raw, str) else int(raw)
        except (TypeError, ValueError):
            return 2
        return max(1, min(5, n))

    def get_bank_mastery_threshold_sync(self) -> int:
        try:
            with self._get_connection() as conn:
                row = conn.execute(
                    "SELECT value FROM server_meta WHERE key = ?",
                    (self._BANK_MASTERY_THRESHOLD_KEY,),
                ).fetchone()
            return self._coerce_mastery_threshold(row[0] if row else None)
        except sqlite3.Error:
            return 2

    async def get_bank_mastery_threshold(self) -> int:
        return await asyncio.to_thread(self.get_bank_mastery_threshold_sync)

    def set_bank_mastery_threshold_sync(self, threshold: Any) -> int:
        value = self._coerce_mastery_threshold(threshold)
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO server_meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                (self._BANK_MASTERY_THRESHOLD_KEY, str(value), _now_iso()),
            )
            conn.commit()
        return value

    async def set_bank_mastery_threshold(self, threshold: Any) -> int:
        return await asyncio.to_thread(self.set_bank_mastery_threshold_sync, threshold)

    def save_sync_payload_sync(self, payload: dict[str, Any]) -> dict[str, Any]:
        """批量持久化本地同步上来的数据（事务支持）。"""
        counts = {
            "courses": 0,
            "documents": 0,
            "banks": 0,
            "bank_questions": 0,
            "bank_attempts": 0,
            "mistakes": 0,
            "mindmaps": 0,
            "annotations": 0,
        }
        now_str = _now_iso()

        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()

            def _is_stale_incoming(existing_ts: str, incoming_ts: str) -> bool:
                """新者胜比较：空串视为最旧，仅在 incoming < existing 时拒绝旧快照覆盖。"""
                return bool(existing_ts) and incoming_ts < existing_ts

            def _fetch_existing_ts(table: str, ids: list[str]) -> dict[str, str]:
                out_ts: dict[str, str] = {}
                for i in range(0, len(ids), 500):
                    ch = ids[i : i + 500]
                    ph = ",".join("?" * len(ch))
                    cursor.execute(f"SELECT id, updated_at FROM {table} WHERE id IN ({ph})", ch)
                    for row in cursor.fetchall():
                        out_ts[str(row[0])] = str(row[1] or "")
                return out_ts

            def _fetch_existing_raw(table: str, ids: list[str], extra_col: str = "") -> dict[str, tuple[str, int]]:
                out_raw: dict[str, tuple[str, int]] = {}
                cols = f"id, raw_json{', ' + extra_col if extra_col else ''}"
                for i in range(0, len(ids), 500):
                    ch = ids[i : i + 500]
                    ph = ",".join("?" * len(ch))
                    cursor.execute(f"SELECT {cols} FROM {table} WHERE id IN ({ph})", ch)
                    for row in cursor.fetchall():
                        ts = ""
                        if row[1]:
                            try:
                                ts = str((json.loads(row[1]) or {}).get("updated_at") or "")
                            except Exception:
                                ts = ""
                        extra_v = int(row[2] or 0) if extra_col else 0
                        out_raw[str(row[0])] = (ts, extra_v)
                return out_raw

            # 墓碑过滤前置（v0.5.8 全量体检 P2-3）：此前仅凭本包携带的墓碑过滤
            # banks/questions/attempts/mistakes，另一设备尚未 pull 删除时 push 的
            # 旧快照会把已删条目复活——持久化墓碑表全集一并拦截（六类资源统一）
            cursor.execute("SELECT object_id FROM sync_tombstones")
            _tomb_ids: set[str] = {
                str(t.get("object_id") or "")
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict) and t.get("object_id")
            } | {str(r[0]) for r in cursor.fetchall() if r[0]}

            # 1. Courses
            courses = [
                c for c in (payload.get("courses") or [])
                if str(c.get("id") or "") not in _tomb_ids
            ]
            _existing_course_ts = _fetch_existing_ts(
                "courses", [str(c["id"]) for c in courses if c.get("id")]
            )
            for c in courses:
                cid = c.get("id")
                if not cid:
                    continue
                incoming_c_ts = str(c.get("updated_at") or "")
                if _is_stale_incoming(_existing_course_ts.get(str(cid), ""), incoming_c_ts):
                    continue
                cursor.execute(
                    """
                    INSERT INTO courses (id, title, topic, level, outline, status, course_settings, scope, chapter_count, created_at, updated_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title = excluded.title,
                        topic = excluded.topic,
                        level = excluded.level,
                        outline = excluded.outline,
                        status = excluded.status,
                        course_settings = excluded.course_settings,
                        scope = excluded.scope,
                        chapter_count = excluded.chapter_count,
                        updated_at = excluded.updated_at,
                        raw_json = excluded.raw_json
                    """,
                    (
                        cid,
                        c.get("title", "未命名课程"),
                        c.get("topic", ""),
                        c.get("level"),
                        json.dumps(c.get("outline"), ensure_ascii=False) if isinstance(c.get("outline"), (list, dict)) else c.get("outline"),
                        c.get("status", "ready"),
                        json.dumps(c.get("course_settings", {}), ensure_ascii=False) if isinstance(c.get("course_settings"), dict) else str(c.get("course_settings", "{}")),
                        c.get("scope"),
                        c.get("chapter_count", 0),
                        c.get("created_at", now_str),
                        c.get("updated_at", now_str),
                        json.dumps(c, ensure_ascii=False),
                    ),
                )
                counts["courses"] += 1

            # 2. Documents（课程已墓碑的文档一并跳过，P1-3 同口径）
            documents = [
                d
                for d in (payload.get("documents") or [])
                if str(d.get("id") or "") not in _tomb_ids
                and str(d.get("course_id") or "") not in _tomb_ids
            ]
            _existing_doc_ts = _fetch_existing_ts(
                "documents", [str(d["id"]) for d in documents if d.get("id")]
            )
            for d in documents:
                did = d.get("id")
                cid = d.get("course_id")
                if not did or not cid:
                    continue
                incoming_d_ts = str(d.get("updated_at") or "")
                if _is_stale_incoming(_existing_doc_ts.get(str(did), ""), incoming_d_ts):
                    continue
                cursor.execute(
                    """
                    INSERT INTO documents (id, course_id, chapter_index, title, version, content, summary, status, source, created_at, updated_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        course_id = excluded.course_id,
                        chapter_index = excluded.chapter_index,
                        title = excluded.title,
                        version = excluded.version,
                        content = excluded.content,
                        summary = excluded.summary,
                        status = excluded.status,
                        source = excluded.source,
                        updated_at = excluded.updated_at,
                        raw_json = excluded.raw_json
                    """,
                    (
                        did,
                        cid,
                        d.get("chapter_index", 0),
                        d.get("title", "未命名章节"),
                        d.get("version", 1),
                        d.get("content") or d.get("content_md") or "",
                        d.get("summary", ""),
                        d.get("status", "done"),
                        d.get("source", "generated"),
                        d.get("created_at", now_str),
                        d.get("updated_at", now_str),
                        json.dumps(d, ensure_ascii=False),
                    ),
                )
                counts["documents"] += 1

            # 3. Question Banks
            banks = payload.get("banks") or payload.get("question_banks") or []
            # 墓碑先行过滤（v0.5.8 体检 P1；P2-3 起全集前置见函数开头）
            banks = [b for b in banks if str(b.get("id") or "") not in _tomb_ids]
            _existing_bank_ts = _fetch_existing_ts(
                "question_banks", [str(b["id"]) for b in banks if b.get("id")]
            )
            for b in banks:
                bid = b.get("id")
                if not bid:
                    continue
                incoming_b_ts = str(b.get("updated_at") or "")
                if _is_stale_incoming(_existing_bank_ts.get(str(bid), ""), incoming_b_ts):
                    continue
                cursor.execute(
                    """
                    INSERT INTO question_banks (id, name, source_file, question_count, ai_prompt, created_at, updated_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        source_file = excluded.source_file,
                        question_count = excluded.question_count,
                        ai_prompt = excluded.ai_prompt,
                        updated_at = excluded.updated_at,
                        raw_json = excluded.raw_json
                    """,
                    (
                        bid,
                        b.get("name", "未命名题库"),
                        b.get("source_file", ""),
                        b.get("question_count", 0),
                        b.get("ai_prompt", ""),
                        b.get("created_at", now_str),
                        b.get("updated_at", now_str),
                        json.dumps(b, ensure_ascii=False),
                    ),
                )
                counts["banks"] += 1

            # 4. Bank Questions
            questions = payload.get("bank_questions") or payload.get("questions") or []
            # A7（v0.5.10 体检）：补 bank_id 口径——与 attempts 对齐，旧设备快照里
            # 「已墓碑题库的题目」不再被反复插回云端成为孤儿行
            questions = [
                q
                for q in questions
                if str(q.get("id") or "") not in _tomb_ids
                and str(q.get("bank_id") or "") not in _tomb_ids
            ]
            _existing_q_raw = _fetch_existing_raw(
                "bank_questions", [str(q["id"]) for q in questions if q.get("id")]
            )
            for q in questions:
                qid = q.get("id")
                bid = q.get("bank_id")
                if not qid or not bid:
                    continue
                incoming_q_ts = str(q.get("updated_at") or "")
                existing_q_ts = _existing_q_raw.get(str(qid), ("", 0))[0]
                if _is_stale_incoming(existing_q_ts, incoming_q_ts):
                    continue
                opts = q.get("options", [])
                opts_str = json.dumps(opts, ensure_ascii=False) if isinstance(opts, (list, dict)) else str(opts)
                cursor.execute(
                    """
                    INSERT INTO bank_questions (id, bank_id, seq, qtype, title, options, answer, analysis, difficulty, images, knowledge_point_id, is_favorite, is_key, is_slain, created_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        bank_id = excluded.bank_id,
                        seq = excluded.seq,
                        qtype = excluded.qtype,
                        title = excluded.title,
                        options = excluded.options,
                        answer = excluded.answer,
                        analysis = excluded.analysis,
                        difficulty = excluded.difficulty,
                        images = excluded.images,
                        knowledge_point_id = excluded.knowledge_point_id,
                        is_favorite = excluded.is_favorite,
                        is_key = excluded.is_key,
                        is_slain = excluded.is_slain,
                        raw_json = excluded.raw_json
                    """,
                    (
                        qid,
                        bid,
                        q.get("seq", 0),
                        q.get("qtype", "single"),
                        q.get("title", ""),
                        opts_str,
                        q.get("answer", ""),
                        q.get("analysis", ""),
                        q.get("difficulty", ""),
                        _images_to_column(q.get("images")),
                        str(q.get("knowledge_point_id") or ""),
                        1 if q.get("is_favorite") else 0,
                        1 if q.get("is_key") else 0,
                        1 if q.get("is_slain") else 0,
                        q.get("created_at", now_str),
                        json.dumps(q, ensure_ascii=False),
                    ),
                )
                counts["bank_questions"] += 1

            # 5. Mistakes / Wrong Questions
            mistakes = payload.get("mistakes") or payload.get("wrong_questions") or []
            mistakes = [m for m in mistakes if str(m.get("question_id") or "") not in _tomb_ids]
            # 真删除 + 持久化墓碑（v0.5.8 体检 P1）：云端此前 upsert-only——桌面端
            # replace 修剪的题/整库删除的题库在云端永存并被 pull 复活、再经 push 送回，
            # 自我强化且 question_count 与实际行数永久分裂
            q_tombs = [
                str(t.get("object_id"))
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict) and t.get("kind") == "bank_question" and t.get("object_id")
            ]
            b_tombs = [
                str(t.get("object_id"))
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict) and t.get("kind") == "bank" and t.get("object_id")
            ]
            c_tombs = [
                str(t.get("object_id"))
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict) and t.get("kind") == "course" and t.get("object_id")
            ]
            d_tombs = [
                str(t.get("object_id"))
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict) and t.get("kind") == "document" and t.get("object_id")
            ]
            mm_tombs = [
                str(t.get("object_id"))
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict) and t.get("kind") == "mindmap" and t.get("object_id")
            ]
            ann_tombs = [
                str(t.get("object_id"))
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict) and t.get("kind") == "annotation" and t.get("object_id")
            ]

            def _tomb_chunks(ids: list[str]):
                for i in range(0, len(ids), 500):
                    yield ids[i : i + 500]

            for chunk in _tomb_chunks(q_tombs):
                ph = ",".join("?" * len(chunk))
                # 孤儿作答清理（v0.5.8 全量体检 P2-8）：只删题不清作答，孤儿流水会
                # 虚增云端 attempts/accuracy 统计并随 pull 持续下发给各端
                cursor.execute(f"DELETE FROM bank_attempts WHERE question_id IN ({ph})", chunk)
                cursor.execute(f"DELETE FROM bank_questions WHERE id IN ({ph})", chunk)
                cursor.execute(f"DELETE FROM mistakes WHERE question_id IN ({ph})", chunk)
            for chunk in _tomb_chunks(b_tombs):
                ph = ",".join("?" * len(chunk))
                cursor.execute(f"DELETE FROM bank_attempts WHERE bank_id IN ({ph})", chunk)
                cursor.execute(f"DELETE FROM bank_questions WHERE bank_id IN ({ph})", chunk)
                cursor.execute(f"DELETE FROM question_banks WHERE id IN ({ph})", chunk)
                cursor.execute(f"DELETE FROM mistakes WHERE bank_id IN ({ph})", chunk)
            # 课程/文档/导图/划线域真删（v0.5.8 全量体检 P1-3）：此前这些域只 upsert
            # 不删，删除语义传不到云端，云端 Web 视图与统计永久失真
            for chunk in _tomb_chunks(c_tombs):
                ph = ",".join("?" * len(chunk))
                cursor.execute(
                    f"DELETE FROM annotations WHERE document_id IN "
                    f"(SELECT id FROM documents WHERE course_id IN ({ph}))",
                    chunk,
                )
                cursor.execute(f"DELETE FROM documents WHERE course_id IN ({ph})", chunk)
                cursor.execute(f"DELETE FROM courses WHERE id IN ({ph})", chunk)
            for chunk in _tomb_chunks(d_tombs):
                ph = ",".join("?" * len(chunk))
                cursor.execute(f"DELETE FROM annotations WHERE document_id IN ({ph})", chunk)
                cursor.execute(f"DELETE FROM documents WHERE id IN ({ph})", chunk)
            for chunk in _tomb_chunks(mm_tombs):
                ph = ",".join("?" * len(chunk))
                cursor.execute(f"DELETE FROM mindmaps WHERE id IN ({ph})", chunk)
            for chunk in _tomb_chunks(ann_tombs):
                ph = ",".join("?" * len(chunk))
                cursor.execute(f"DELETE FROM annotations WHERE id IN ({ph})", chunk)
            for t in payload.get("tombstones") or []:
                oid = str(t.get("object_id") or "")
                if not oid:
                    continue
                cursor.execute(
                    "INSERT INTO sync_tombstones (object_id, kind, deleted_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(object_id) DO NOTHING",
                    (oid, str(t.get("kind") or ""), str(t.get("deleted_at") or _now_iso())),
                )
            _all_tombs = q_tombs + b_tombs + c_tombs + d_tombs + mm_tombs + ann_tombs
            if _all_tombs:
                counts["tombstones_applied"] = len(_all_tombs)
            for m in mistakes:
                mid = m.get("id") or f"{m.get('bank_id')}_{m.get('question_id')}"
                if not mid:
                    continue
                cursor.execute(
                    """
                    INSERT INTO mistakes (id, bank_id, question_id, wrong_count, last_attempt_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        wrong_count = excluded.wrong_count,
                        last_attempt_at = excluded.last_attempt_at,
                        raw_json = excluded.raw_json
                    """,
                    (
                        mid,
                        m.get("bank_id", ""),
                        m.get("question_id", ""),
                        m.get("wrong_count", 1),
                        m.get("last_attempt_at", now_str),
                        json.dumps(m, ensure_ascii=False),
                    ),
                )
                counts["mistakes"] += 1

            # 同根因「只增不减」修正（v0.5.8 体检 P1）：本地 mistakes 清单是按当前
            # 作答状态全量重算的权威快照——按 bank 分组做「本包权威替换」，删掉该库内
            # 不在本包中的历史行，云端 web 错题视图不再永久虚高
            _mistake_keep: dict[str, set[str]] = {}
            for m in mistakes:
                mid_m = str(m.get("id") or f"{m.get('bank_id')}_{m.get('question_id')}")
                if mid_m and m.get("bank_id"):
                    _mistake_keep.setdefault(str(m["bank_id"]), set()).add(mid_m)
            for mbank_id, keep_ids in _mistake_keep.items():
                cursor.execute("SELECT id FROM mistakes WHERE bank_id = ?", (mbank_id,))
                stale = [r[0] for r in cursor.fetchall() if r[0] not in keep_ids]
                for i in range(0, len(stale), 500):
                    chunk = stale[i : i + 500]
                    cursor.execute(
                        f"DELETE FROM mistakes WHERE id IN ({','.join('?' * len(chunk))})",
                        chunk,
                    )
                if stale:
                    counts["mistakes_removed"] = counts.get("mistakes_removed", 0) + len(stale)

            # 5b. Bank Attempts
            attempts = payload.get("bank_attempts") or payload.get("attempts") or []
            # 作答没有独立墓碑（delete_bank 级联物理删除且只记 bank/bank_question
            # 墓碑）——旧设备 push 的作答若 bank_id/question_id 已墓碑，同样必须拦截，
            # 否则已删库/已删题的孤儿流水经 upsert 复活并虚增云端统计（P2-8 对偶面）
            attempts = [
                a
                for a in attempts
                if str(a.get("id") or "") not in _tomb_ids
                and str(a.get("bank_id") or "") not in _tomb_ids
                and str(a.get("question_id") or "") not in _tomb_ids
            ]
            _existing_att_raw = _fetch_existing_raw(
                "bank_attempts", [str(a["id"]) for a in attempts if a.get("id")], extra_col="is_revoked"
            )
            for att in attempts:
                aid = att.get("id")
                bid = att.get("bank_id")
                qid = att.get("question_id")
                if not aid or not bid or not qid:
                    continue
                incoming_a_ts = str(att.get("updated_at") or "")
                existing_a_ts, existing_revoked = _existing_att_raw.get(str(aid), ("", 0))
                if _is_stale_incoming(existing_a_ts, incoming_a_ts):
                    continue
                incoming_revoked = bool(att.get("is_revoked", False))
                # 保护已撤回状态不被无 updated_at 的旧快照翻回 False
                if existing_revoked and not incoming_revoked and not incoming_a_ts:
                    incoming_revoked = True
                    att = {**att, "is_revoked": True}
                # 字段兼容（v0.5.1 体检 P1）：桌面端 BankAttempt 列名是 passed/content，
                # 此前只读 user_answer/is_correct → 本地键不存在时 is_correct 恒缺省 True，
                # 云端统计变成 100% 正确率。以 passed/content 为主，旧字段名兜底。
                user_ans = att.get("content", att.get("user_answer", ""))
                if isinstance(user_ans, list):
                    user_ans = ",".join(user_ans)
                passed_val = att.get("passed", att.get("is_correct", True))
                cursor.execute(
                    """
                    INSERT INTO bank_attempts (id, bank_id, question_id, user_answer, is_correct, is_doubtful, is_revoked, created_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        user_answer = excluded.user_answer,
                        is_correct = excluded.is_correct,
                        is_doubtful = excluded.is_doubtful,
                        is_revoked = excluded.is_revoked,
                        raw_json = excluded.raw_json
                    """,
                    (
                        aid,
                        bid,
                        qid,
                        str(user_ans),
                        1 if passed_val else 0,
                        1 if att.get("is_doubtful", False) else 0,
                        1 if incoming_revoked else 0,
                        att.get("created_at", now_str),
                        json.dumps(att, ensure_ascii=False),
                    ),
                )
                counts["bank_attempts"] += 1

            # 6. Mindmaps
            mindmaps = [
                mm for mm in (payload.get("mindmaps") or [])
                if str(mm.get("id") or "") not in _tomb_ids
            ]
            _existing_mm_ts = _fetch_existing_ts(
                "mindmaps", [str(mm["id"]) for mm in mindmaps if mm.get("id")]
            )
            for mm in mindmaps:
                mmid = mm.get("id")
                if not mmid:
                    continue
                incoming_m_ts = str(mm.get("updated_at") or "")
                if _is_stale_incoming(_existing_mm_ts.get(str(mmid), ""), incoming_m_ts):
                    continue
                nodes_val = mm.get("nodes", [])
                nodes_str = json.dumps(nodes_val, ensure_ascii=False) if isinstance(nodes_val, (list, dict)) else str(nodes_val)
                cursor.execute(
                    """
                    INSERT INTO mindmaps (id, title, topic, nodes, created_at, updated_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title = excluded.title,
                        topic = excluded.topic,
                        nodes = excluded.nodes,
                        updated_at = excluded.updated_at,
                        raw_json = excluded.raw_json
                    """,
                    (
                        mmid,
                        mm.get("title", "未命名导图"),
                        mm.get("topic", ""),
                        nodes_str,
                        mm.get("created_at", now_str),
                        mm.get("updated_at", now_str),
                        json.dumps(mm, ensure_ascii=False),
                    ),
                )
                counts["mindmaps"] += 1

            # 7. Annotations
            annotations = [
                a
                for a in (payload.get("annotations") or [])
                if str(a.get("id") or "") not in _tomb_ids
                and str(a.get("document_id") or "") not in _tomb_ids
            ]
            _existing_ann_ts = _fetch_existing_ts(
                "annotations", [str(a["id"]) for a in annotations if a.get("id")]
            )
            for a in annotations:
                aid = a.get("id")
                did = a.get("document_id")
                if not aid or not did:
                    continue
                incoming_ann_ts = str(a.get("updated_at") or "")
                if _is_stale_incoming(_existing_ann_ts.get(str(aid), ""), incoming_ann_ts):
                    continue
                anchor_val = a.get("anchor", {})
                anchor_str = json.dumps(anchor_val, ensure_ascii=False) if isinstance(anchor_val, dict) else str(anchor_val)
                cursor.execute(
                    """
                    INSERT INTO annotations (id, document_id, color, note, anchor, status, created_at, updated_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        color = excluded.color,
                        note = excluded.note,
                        anchor = excluded.anchor,
                        status = excluded.status,
                        updated_at = excluded.updated_at,
                        raw_json = excluded.raw_json
                    """,
                    (
                        aid,
                        did,
                        a.get("color", "yellow"),
                        a.get("note", ""),
                        anchor_str,
                        a.get("status", "active"),
                        a.get("created_at", now_str),
                        a.get("updated_at", now_str),
                        json.dumps(a, ensure_ascii=False),
                    ),
                )
                counts["annotations"] += 1

            # 8. Learner Profile
            profile = payload.get("learner_profile")
            if profile and isinstance(profile, dict):
                # 附带将 learner_misconceptions 一并存入 profile，保障纯 Web 端离线直读完整数据
                if not profile.get("misconceptions") and payload.get("learner_misconceptions"):
                    profile["misconceptions"] = payload.get("learner_misconceptions")
                # A8/C1（v0.5.10 体检）：画像整包写补 _profile_lock（对齐删除/更新路径）
                # + updated_at 新者胜——未同步重置的旧设备 push 旧 blob 不再把云端
                # 已重置画像整体回退（空 updated_at 视为最旧，仅在双方均有值时比较）
                incoming_updated = str(profile.get("updated_at") or "")
                with self._profile_lock:
                    cursor.execute("SELECT data FROM learner_profile WHERE id = 'local'")
                    _prof_row = cursor.fetchone()
                    _existing_updated = ""
                    if _prof_row and _prof_row[0]:
                        try:
                            _existing_updated = str(
                                (json.loads(_prof_row[0]) or {}).get("updated_at") or ""
                            )
                        except Exception:  # noqa: BLE001
                            _existing_updated = ""
                    if (
                        _existing_updated
                        and incoming_updated
                        and incoming_updated < _existing_updated
                    ):
                        counts["learner_profile_skipped_stale"] = 1
                    else:
                        cursor.execute(
                            """
                            INSERT INTO learner_profile (id, data, updated_at)
                            VALUES ('local', ?, ?)
                            ON CONFLICT(id) DO UPDATE SET
                                data = excluded.data,
                                updated_at = excluded.updated_at
                            """,
                            (json.dumps(profile, ensure_ascii=False), now_str),
                        )
                        counts["learner_profile"] = 1

            # 桌面端掌握阈值（1–5）：缺省/None 不覆盖云端已有值
            thr_raw = payload.get("bank_mastery_threshold")
            if thr_raw is not None and not isinstance(thr_raw, bool):
                try:
                    thr_val = max(1, min(5, int(thr_raw)))
                except (TypeError, ValueError):
                    thr_val = None
                if thr_val is not None:
                    cursor.execute(
                        "INSERT INTO server_meta (key, value, updated_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                        (self._BANK_MASTERY_THRESHOLD_KEY, str(thr_val), now_str),
                    )

            # 更新元信息
            cursor.execute(
                """
                INSERT INTO sync_metadata (key, value, updated_at)
                VALUES ('last_sync', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (now_str, now_str),
            )
            conn.commit()

        return {
            "ok": True,
            "synced_at": now_str,
            "counts": counts,
        }

    async def save_sync_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """异步批量保存同步数据。"""
        return await asyncio.to_thread(self.save_sync_payload_sync, payload)

    def get_sync_payload_sync(self) -> dict[str, Any]:
        """获取全量已存储的同步数据。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()

            # 一致性快照（v0.5.8 全量体检 P2-10）：autocommit 下十余条 SELECT 各自
            # 独立快照，并发 push 提交时可产出「新题缺旧作答」型撕裂 pull 包——
            # 显式 BEGIN 让全部读取共享同一 WAL 快照（with 退出时统一 commit）
            conn.execute("BEGIN")

            # courses
            cursor.execute("SELECT raw_json FROM courses ORDER BY created_at DESC")
            courses = [json.loads(row[0]) for row in cursor.fetchall() if row[0]]

            # documents
            cursor.execute("SELECT id, course_id, chapter_index, title, version, content, summary, status, source, created_at, updated_at, raw_json FROM documents ORDER BY chapter_index ASC")
            documents = []
            for r in cursor.fetchall():
                d_dict = json.loads(r["raw_json"]) if r["raw_json"] else dict(r)
                # 确保正文 content 与各关键字段完整
                d_dict["content"] = r["content"] or d_dict.get("content", "")
                d_dict["title"] = r["title"]
                d_dict["version"] = r["version"]
                d_dict["course_id"] = r["course_id"]
                documents.append(d_dict)

            # banks
            cursor.execute("SELECT raw_json FROM question_banks ORDER BY created_at DESC")
            banks = [json.loads(row[0]) for row in cursor.fetchall() if row[0]]

            # bank_questions
            cursor.execute("SELECT raw_json FROM bank_questions ORDER BY seq ASC")
            bank_questions = [json.loads(row[0]) for row in cursor.fetchall() if row[0]]

            # bank_attempts
            cursor.execute("SELECT raw_json FROM bank_attempts ORDER BY created_at ASC")
            bank_attempts = [json.loads(row[0]) for row in cursor.fetchall() if row[0]]

            # mistakes
            cursor.execute("SELECT raw_json FROM mistakes ORDER BY last_attempt_at DESC")
            mistakes = [json.loads(row[0]) for row in cursor.fetchall() if row[0]]

            # mindmaps
            cursor.execute("SELECT raw_json FROM mindmaps ORDER BY created_at DESC")
            mindmaps = [json.loads(row[0]) for row in cursor.fetchall() if row[0]]

            # annotations
            cursor.execute("SELECT raw_json FROM annotations ORDER BY created_at ASC")
            annotations = [json.loads(row[0]) for row in cursor.fetchall() if row[0]]

            # learner_profile
            cursor.execute("SELECT data FROM learner_profile WHERE id = 'local'")
            prof_row = cursor.fetchone()
            profile = json.loads(prof_row[0]) if prof_row and prof_row[0] else {}

            cursor.execute("SELECT value FROM sync_metadata WHERE key = 'last_sync'")
            meta_row = cursor.fetchone()
            last_sync = meta_row[0] if meta_row else None

            cursor.execute(
                "SELECT value FROM server_meta WHERE key = ?",
                (self._BANK_MASTERY_THRESHOLD_KEY,),
            )
            thr_row = cursor.fetchone()
            bank_mastery_threshold = self._coerce_mastery_threshold(thr_row[0] if thr_row else None)

            # 删除墓碑（v0.5.8 体检 P1）：pull 下发给桌面端，抑制 upsert 快照复活已删条目
            cursor.execute("SELECT object_id, kind, deleted_at FROM sync_tombstones")
            tombstones = [
                {"object_id": r[0], "kind": r[1], "deleted_at": r[2]}
                for r in cursor.fetchall()
            ]

        return {
            "synced_at": last_sync or _now_iso(),
            "courses": courses,
            "documents": documents,
            "banks": banks,
            "question_banks": banks,
            "bank_questions": bank_questions,
            "bank_attempts": bank_attempts,
            "mistakes": mistakes,
            "mindmaps": mindmaps,
            "annotations": annotations,
            "learner_profile": profile,
            "bank_mastery_threshold": bank_mastery_threshold,
            "tombstones": tombstones,
        }

    async def get_sync_payload(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_sync_payload_sync)

    # ==========================
    # 供前端直接查询的业务查询接口
    # ==========================

    def list_courses_sync(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, title, topic, level, status, scope, chapter_count, created_at, updated_at
                FROM courses ORDER BY created_at DESC
            """)
            rows = cursor.fetchall()
            result = []
            for r in rows:
                result.append({
                    "id": r["id"],
                    "title": r["title"],
                    "topic": r["topic"],
                    "level": r["level"],
                    "status": r["status"],
                    "scope": r["scope"],
                    "chapter_count": r["chapter_count"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                })
            return result

    async def list_courses(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_courses_sync)

    def get_course_sync(self, course_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM courses WHERE id = ?", (course_id,))
            c_row = cursor.fetchone()
            if not c_row:
                return None

            cursor.execute("""
                SELECT id, course_id, chapter_index, title, version, status, summary, created_at, updated_at
                FROM documents WHERE course_id = ? ORDER BY chapter_index ASC
            """, (course_id,))
            d_rows = cursor.fetchall()
            # 与桌面端 ChapterProgress 字段对齐：前端课程详情页读 document_id 渲染阅读链接
            documents = [
                {**dict(r), "document_id": r["id"]}
                for r in d_rows
            ]

            outline = None
            if c_row["outline"]:
                try:
                    outline = json.loads(c_row["outline"])
                except Exception:
                    outline = c_row["outline"]

            course_settings = {}
            if c_row["course_settings"]:
                try:
                    course_settings = json.loads(c_row["course_settings"])
                except Exception:
                    pass

            return {
                "id": c_row["id"],
                "title": c_row["title"],
                "topic": c_row["topic"],
                "level": c_row["level"],
                "outline": outline,
                "status": c_row["status"],
                "course_settings": course_settings,
                "scope": c_row["scope"],
                "chapter_count": c_row["chapter_count"],
                "created_at": c_row["created_at"],
                "updated_at": c_row["updated_at"],
                "documents": documents,
            }

    async def get_course(self, course_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_course_sync, course_id)

    def get_document_sync(self, doc_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM documents WHERE id = ?", (doc_id,))
            d = cursor.fetchone()
            if not d:
                return None
            return {
                "id": d["id"],
                "course_id": d["course_id"],
                "chapter_index": d["chapter_index"],
                "title": d["title"],
                "version": d["version"],
                "content": d["content"],
                "summary": d["summary"],
                "status": d["status"],
                "source": d["source"] if "source" in d.keys() else "generated",
                "created_at": d["created_at"],
                "updated_at": d["updated_at"],
            }

    async def get_document(self, doc_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_document_sync, doc_id)

    # 题库统计的"判断题"题型常量，与桌面端 QUESTION_JUDGE 保持一致（指纹去重口径需要）
    _JUDGE_QTYPE = "judge"

    def _compute_bank_stats_sync(self, bank_ids: list[str]) -> dict[str, dict[str, Any]]:
        """聚合题库统计，口径与桌面端 bulk_bank_stats 严格对齐。

        错题池口径 = 每题最近一次作答「未通过或存疑」；new_count = 指纹去重后从未作答的题数。
        纯 Web 题库页读取 stats.question_count / stats.new_count 等字段，
        云端直答若缺该结构会直接渲染崩溃（reading 'question_count' / 'new_count'）。
        """
        out: dict[str, dict[str, Any]] = {
            bid: {
                "question_count": 0,
                "answered": 0,
                "new_count": 0,
                "attempts": 0,
                "correct": 0,
                "accuracy": 0,
                "wrong_count": 0,
                "by_type": {},
                "mastered_count": 0,
                "key_count": 0,
                "favorite_count": 0,
                "slain_count": 0,
            }
            for bid in bank_ids
        }
        if not bank_ids:
            return out

        placeholders = ",".join("?" * len(bank_ids))

        def _dedup_key(qtype: str, title: str, options: Any, answer: str) -> tuple:
            """题目内容归一化指纹，与桌面端 _question_dedup_key 同规则（含 answer）。"""
            norm_title = " ".join((title or "").split())
            norm_opts: tuple = ()
            if qtype != self._JUDGE_QTYPE and options:
                try:
                    raw = json.loads(options) if isinstance(options, str) else options
                    if isinstance(raw, list):
                        norm_opts = tuple(" ".join(str(o).split()) for o in raw if str(o).strip())
                except Exception:
                    norm_opts = (" ".join(str(options).split()),)
            return (qtype, norm_title, norm_opts, " ".join((answer or "").split()))

        with self._get_connection() as conn:
            cursor = conn.cursor()

            # 1) 全量作答次数/正确次数（accuracy 用全量口径，排除已撤回）
            cursor.execute(
                f"SELECT bank_id, COUNT(*), COALESCE(SUM(is_correct), 0) FROM bank_attempts "
                f"WHERE bank_id IN ({placeholders}) AND is_revoked = 0 GROUP BY bank_id",
                bank_ids,
            )
            attempt_rows = cursor.fetchall()
            total_attempts = {r[0]: int(r[1] or 0) for r in attempt_rows}
            correct_attempts = {r[0]: int(r[2] or 0) for r in attempt_rows}

            # 2) 每题最近一次作答（窗口函数取 rn=1；平局随机与桌面端窗口排序一致；排除已撤回）
            cursor.execute(
                f"SELECT bank_id, question_id, is_correct, is_doubtful FROM ("
                f"  SELECT bank_id, question_id, is_correct, is_doubtful,"
                f"         ROW_NUMBER() OVER (PARTITION BY bank_id, question_id "
                f"                            ORDER BY created_at DESC) AS rn"
                f"  FROM bank_attempts WHERE bank_id IN ({placeholders}) AND is_revoked = 0"
                f") WHERE rn = 1",
                bank_ids,
            )
            latest: dict[str, dict[str, tuple[int, int]]] = {}
            for r in cursor.fetchall():
                latest.setdefault(r[0], {})[r[1]] = (int(r[2] or 0), int(r[3] or 0))

            # 3) 题目轻量列（统计分布 + 指纹去重 + 标记计数，不拉解析长文本）
            cursor.execute(
                f"SELECT bank_id, id, qtype, title, options, answer, is_favorite, is_key, is_slain "
                f"FROM bank_questions WHERE bank_id IN ({placeholders})",
                bank_ids,
            )
            questions: dict[str, list[tuple]] = {}
            for r in cursor.fetchall():
                questions.setdefault(r[0], []).append(r[1:])

            # 4) 作答列表（倒序）用于计算掌握度：最近连续阈值次未撤回答对且未标存疑
            cursor.execute(
                f"SELECT bank_id, question_id, is_correct, is_doubtful FROM bank_attempts "
                f"WHERE bank_id IN ({placeholders}) AND is_revoked = 0 "
                f"ORDER BY created_at DESC, id DESC",
                bank_ids,
            )
            attempt_rows_all: dict[str, list[tuple[str, int]]] = {}
            for r in cursor.fetchall():
                attempt_rows_all.setdefault(r[0], []).append(
                    (r[1], 1 if (int(r[2] or 0) and not int(r[3] or 0)) else 0)
                )

            # 掌握阈值来自桌面端同步（server_meta），缺省 2，范围 1–5
            cursor.execute(
                "SELECT value FROM server_meta WHERE key = ?",
                (self._BANK_MASTERY_THRESHOLD_KEY,),
            )
            _thr_row = cursor.fetchone()
            mastery_threshold = self._coerce_mastery_threshold(_thr_row[0] if _thr_row else None)

        for bid in bank_ids:
            qs = questions.get(bid, [])
            lat = latest.get(bid, {})
            question_count = len(qs)
            answered = len(lat)
            wrong_count = sum(1 for ok, doubtful in lat.values() if ok == 0 or doubtful == 1)
            correct_latest = sum(1 for ok, doubtful in lat.values() if ok == 1 and doubtful == 0)

            by_type: dict[str, dict[str, int]] = {}
            fp_by_id: dict[str, tuple] = {}
            key_count = favorite_count = slain_count = 0
            for qid, qtype, title, options, answer, is_fav, is_key, is_slain in qs:
                entry = by_type.setdefault(qtype, {"total": 0, "wrong": 0})
                entry["total"] += 1
                last = lat.get(qid)
                if last and (last[0] == 0 or last[1] == 1):
                    entry["wrong"] += 1
                fp_by_id[qid] = _dedup_key(qtype, title, options, answer)
                favorite_count += 1 if is_fav else 0
                key_count += 1 if is_key else 0
                slain_count += 1 if is_slain else 0

            # 掌握度（按用户同步阈值，默认 2）：最近连续未撤回答对且未标存疑
            mastered_ids: set[str] = set()
            streak: dict[str, int] = {}
            broken: set[str] = set()
            for qid_a, ok_a in attempt_rows_all.get(bid, []):
                if qid_a in mastered_ids or qid_a in broken:
                    continue
                if ok_a:
                    n = streak.get(qid_a, 0) + 1
                    streak[qid_a] = n
                    if n >= mastery_threshold:
                        mastered_ids.add(qid_a)
                else:
                    broken.add(qid_a)
            mastered_count = sum(1 for q in qs if q[0] in mastered_ids)

            # new_count：指纹去重后从未作答的题数（重复题算 1 道，与桌面端口径一致）
            new_count = question_count
            if question_count and answered:
                answered_fp = {fp_by_id[qid] for qid in lat if qid in fp_by_id}
                new_count = len({k for k in fp_by_id.values() if k not in answered_fp})

            ta = total_attempts.get(bid, 0)
            out[bid] = {
                "question_count": question_count,
                "answered": answered,
                "new_count": new_count,
                "attempts": ta,
                "correct": correct_latest,
                "accuracy": round(correct_attempts.get(bid, 0) / ta * 100, 1) if ta else 0,
                "wrong_count": wrong_count,
                "by_type": by_type,
                "mastered_count": mastered_count,
                "key_count": key_count,
                "favorite_count": favorite_count,
                "slain_count": slain_count,
            }
        return out

    def list_banks_sync(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, name, source_file, question_count, ai_prompt, created_at, updated_at
                FROM question_banks ORDER BY created_at DESC
            """)
            rows = [dict(r) for r in cursor.fetchall()]
        stats_map = self._compute_bank_stats_sync([r["id"] for r in rows])
        for r in rows:
            r["stats"] = stats_map.get(r["id"]) or {
                "question_count": 0,
                "answered": 0,
                "new_count": 0,
                "attempts": 0,
                "correct": 0,
                "accuracy": 0,
                "wrong_count": 0,
                "by_type": {},
                "mastered_count": 0,
                "key_count": 0,
                "favorite_count": 0,
                "slain_count": 0,
            }
        return rows

    async def list_banks(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_banks_sync)

    def get_bank_sync(self, bank_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM question_banks WHERE id = ?", (bank_id,))
            row = cursor.fetchone()
            if not row:
                return None
            d = dict(row)
        stats_map = self._compute_bank_stats_sync([bank_id])
        d["stats"] = stats_map.get(bank_id) or {
            "question_count": 0,
            "answered": 0,
            "new_count": 0,
            "attempts": 0,
            "correct": 0,
            "accuracy": 0,
            "wrong_count": 0,
            "by_type": {},
        }
        return d

    async def get_bank(self, bank_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_bank_sync, bank_id)

    def get_bank_stats_sync(self, bank_id: str) -> Optional[dict[str, Any]]:
        stats_map = self._compute_bank_stats_sync([bank_id])
        return stats_map.get(bank_id)

    async def get_bank_stats(self, bank_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_bank_stats_sync, bank_id)

    def get_bank_questions_sync(self, bank_id: str) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("""
                SELECT id, bank_id, seq, qtype, title, options, answer, analysis, difficulty,
                       images, knowledge_point_id, is_favorite, is_key, is_slain, created_at, raw_json
                FROM bank_questions WHERE bank_id = ? ORDER BY seq ASC
            """, (bank_id,))
            rows = cursor.fetchall()
            res = []
            for r in rows:
                d = dict(r)
                if d.get("raw_json"):
                    try:
                        raw_d = json.loads(d["raw_json"])
                        for k in ("answer_raw", "explanation", "ai_explanation"):
                            if k in raw_d and not d.get(k):
                                d[k] = raw_d[k]
                        # v0.6.0 题目标记与配图：raw_json 为准，列值兜底
                        for k in ("is_favorite", "is_key", "is_slain"):
                            if k in raw_d:
                                d[k] = bool(raw_d[k])
                            else:
                                d[k] = bool(d.get(k, False))
                        if "images" in raw_d:
                            d["images"] = raw_d["images"]
                        if "knowledge_point_id" in raw_d:
                            d["knowledge_point_id"] = str(raw_d.get("knowledge_point_id") or "")
                        elif not d.get("knowledge_point_id"):
                            d["knowledge_point_id"] = ""
                    except Exception:
                        pass
                else:
                    for k in ("is_favorite", "is_key", "is_slain"):
                        d[k] = bool(d.get(k, False))
                    if not d.get("knowledge_point_id"):
                        d["knowledge_point_id"] = ""
                d["knowledge_point_id"] = str(d.get("knowledge_point_id") or "")
                d["images"] = _images_to_list(d.get("images"))
                if not d.get("explanation") and d.get("analysis"):
                    d["explanation"] = d["analysis"]
                try:
                    d["options"] = json.loads(d["options"]) if isinstance(d["options"], str) else d["options"]
                except Exception:
                    d["options"] = []
                res.append(d)
            return res

    async def get_bank_questions(self, bank_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.get_bank_questions_sync, bank_id)

    def get_question_by_id_sync(self, question_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM bank_questions WHERE id = ?", (question_id,))
            row = cursor.fetchone()
            if not row:
                return None
            d = dict(row)
            if d.get("raw_json"):
                try:
                    raw_d = json.loads(d["raw_json"])
                    for k in ("answer_raw", "explanation", "ai_explanation"):
                        if k in raw_d and not d.get(k):
                            d[k] = raw_d[k]
                    for k in ("is_favorite", "is_key", "is_slain"):
                        if k in raw_d:
                            d[k] = bool(raw_d[k])
                        else:
                            d[k] = bool(d.get(k, False))
                    if "images" in raw_d:
                        d["images"] = raw_d["images"]
                    if "knowledge_point_id" in raw_d:
                        d["knowledge_point_id"] = str(raw_d.get("knowledge_point_id") or "")
                except Exception:
                    pass
            d["knowledge_point_id"] = str(d.get("knowledge_point_id") or "")
            d["images"] = _images_to_list(d.get("images"))
            if not d.get("explanation") and d.get("analysis"):
                d["explanation"] = d["analysis"]
            try:
                d["options"] = json.loads(d["options"]) if isinstance(d["options"], str) else d["options"]
            except Exception:
                d["options"] = []
            return d

    async def get_question_by_id(self, question_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_question_by_id_sync, question_id)

    def count_bank_wrong_questions_sync(self) -> int:
        """全部题库错题总数：与错题池同口径（每题最近一次作答未过或存疑）。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT COUNT(*) FROM (
                    SELECT question_id, is_correct, is_doubtful,
                           ROW_NUMBER() OVER (PARTITION BY question_id ORDER BY created_at DESC) AS rn
                    FROM bank_attempts
                    WHERE is_revoked = 0
                ) a
                JOIN bank_questions q ON q.id = a.question_id
                WHERE a.rn = 1 AND (a.is_correct = 0 OR a.is_doubtful = 1)
                """
            )
            row = cursor.fetchone()
            count = int(row[0]) if row else 0
            if count == 0:
                cursor.execute("SELECT COUNT(*) FROM mistakes")
                mrow = cursor.fetchone()
                if mrow and mrow[0]:
                    count = int(mrow[0])
            return count

    async def count_bank_wrong_questions(self) -> int:
        return await asyncio.to_thread(self.count_bank_wrong_questions_sync)

    def get_bank_wrong_questions_sync(self, bank_id: str) -> list[dict[str, Any]]:
        """云端错题池：与桌面端同口径——每题最近一次作答「未通过或存疑」才算错题（v0.5.1 体检 P1）。

        此前直接 JOIN 永不清理的 mistakes 表：历史失败行永存、exercise 来源塌缩为 None_None，
        且与 _compute_bank_stats_sync 的统计口径互相矛盾。改为从 bank_attempts 窗口函数现算。
        兼容回退：若该题库尚无 bank_attempts 作答流水，回退读取历史 mistakes 记录。
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT q.*, s.wrong_count, s.last_attempt_at
                FROM bank_questions q
                JOIN (
                    SELECT question_id,
                           SUM(CASE WHEN is_correct = 0 THEN 1 ELSE 0 END) AS wrong_count,
                           MAX(created_at) AS last_attempt_at
                    FROM bank_attempts
                    WHERE bank_id = ? AND is_revoked = 0
                    GROUP BY question_id
                ) s ON s.question_id = q.id
                JOIN (
                    SELECT question_id, is_correct, is_doubtful,
                           ROW_NUMBER() OVER (PARTITION BY question_id ORDER BY created_at DESC) AS rn
                    FROM bank_attempts
                    WHERE bank_id = ? AND is_revoked = 0
                ) a ON a.question_id = q.id AND a.rn = 1
                WHERE q.bank_id = ? AND (a.is_correct = 0 OR a.is_doubtful = 1)
                ORDER BY s.last_attempt_at DESC
                """,
                (bank_id, bank_id, bank_id),
            )
            rows = cursor.fetchall()
            if not rows:
                cursor.execute(
                    """
                    SELECT q.*, m.wrong_count, m.last_attempt_at
                    FROM mistakes m
                    JOIN bank_questions q ON m.question_id = q.id
                    WHERE m.bank_id = ?
                    ORDER BY m.last_attempt_at DESC
                    """,
                    (bank_id,),
                )
                rows = cursor.fetchall()

            res = []
            for r in rows:
                d = dict(r)
                if d.get("raw_json"):
                    try:
                        raw_d = json.loads(d["raw_json"])
                        for k in ("answer_raw", "explanation", "ai_explanation"):
                            if k in raw_d and not d.get(k):
                                d[k] = raw_d[k]
                        if "images" in raw_d:
                            d["images"] = raw_d["images"]
                        if "knowledge_point_id" in raw_d:
                            d["knowledge_point_id"] = str(raw_d.get("knowledge_point_id") or "")
                    except Exception:
                        pass
                d["knowledge_point_id"] = str(d.get("knowledge_point_id") or "")
                d["images"] = _images_to_list(d.get("images"))
                if not d.get("explanation") and d.get("analysis"):
                    d["explanation"] = d["analysis"]
                try:
                    d["options"] = json.loads(d["options"])
                except Exception:
                    pass
                res.append(d)
            return res

    async def get_bank_wrong_questions(self, bank_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.get_bank_wrong_questions_sync, bank_id)

    def list_mindmaps_sync(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, title, topic, created_at, updated_at FROM mindmaps ORDER BY created_at DESC")
            return [dict(r) for r in cursor.fetchall()]

    async def list_mindmaps(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_mindmaps_sync)

    def get_mindmap_sync(self, mindmap_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM mindmaps WHERE id = ?", (mindmap_id,))
            row = cursor.fetchone()
            if not row:
                return None
            d = dict(row)
            try:
                d["nodes"] = json.loads(d["nodes"])
            except Exception:
                pass
            return d

    async def get_mindmap(self, mindmap_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_mindmap_sync, mindmap_id)

    def get_learner_profile_sync(self) -> dict[str, Any]:
        """获取学习者认知画像与认知盲区（供云端 Web 离线或独立模式直接使用）。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT data, updated_at FROM learner_profile WHERE id = 'local'")
            row = cursor.fetchone()
            if row and row[0]:
                try:
                    data = json.loads(row[0])
                    if isinstance(data, dict):
                        data.setdefault("id", "local")
                        data.setdefault("background_summary", "")
                        data.setdefault("socratic_mode", True)
                        data.setdefault("misconceptions", [])
                        data.setdefault("updated_at", row[1] or _now_iso())
                        return data
                except Exception:
                    pass
            return {
                "id": "local",
                "background_summary": "",
                "socratic_mode": True,
                "misconceptions": [],
                "updated_at": _now_iso(),
            }

    async def get_learner_profile(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_learner_profile_sync)

    def update_learner_profile_sync(
        self,
        background_summary: Optional[str] = None,
        socratic_mode: Optional[bool] = None,
    ) -> dict[str, Any]:
        """更新学习者认知画像设置（背景描述与苏格拉底模式）。

        读改写收进进程内互斥锁（v0.5.2 体检 P2）：此前跨两个连接读-改-写，
        与并发 push/save_sync_payload 交错时互相整包覆盖（丢更新/复活已删盲区）。
        """
        with self._profile_lock:
            current = self.get_learner_profile_sync()
            if background_summary is not None:
                current["background_summary"] = str(background_summary).strip()
            if socratic_mode is not None:
                current["socratic_mode"] = bool(socratic_mode)
            now_str = _now_iso()
            current["updated_at"] = now_str

            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    """
                    INSERT INTO learner_profile (id, data, updated_at)
                    VALUES ('local', ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        data = excluded.data,
                        updated_at = excluded.updated_at
                    """,
                    (json.dumps(current, ensure_ascii=False), now_str),
                )
                conn.commit()
        return current

    async def update_learner_profile(
        self,
        background_summary: Optional[str] = None,
        socratic_mode: Optional[bool] = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.update_learner_profile_sync, background_summary, socratic_mode
        )

    def reset_learner_profile_sync(self) -> dict[str, Any]:
        """重置学习者画像并清空盲区。"""
        now_str = _now_iso()
        fresh = {
            "id": "local",
            "background_summary": "",
            "socratic_mode": True,
            "misconceptions": [],
            "updated_at": now_str,
        }
        with self._profile_lock:
            current = self.get_learner_profile_sync()
            old_m_ids = [
                str(m.get("id"))
                for m in (current.get("misconceptions") or [])
                if isinstance(m, dict) and m.get("id")
            ]
            with self._get_connection() as conn:
                cursor = conn.cursor()
                for mid in old_m_ids:
                    cursor.execute(
                        "INSERT INTO sync_tombstones (object_id, kind, deleted_at) VALUES (?, 'misconception', ?) "
                        "ON CONFLICT(object_id) DO NOTHING",
                        (mid, now_str),
                    )
                cursor.execute(
                    """
                    INSERT INTO learner_profile (id, data, updated_at)
                    VALUES ('local', ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        data = excluded.data,
                        updated_at = excluded.updated_at
                    """,
                    (json.dumps(fresh, ensure_ascii=False), now_str),
                )
                conn.commit()
        return fresh

    async def reset_learner_profile(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.reset_learner_profile_sync)

    def delete_misconception_sync(self, misconception_id: str) -> bool:
        """从学习者画像中移除单个认知盲区。"""
        # 全程持 _profile_lock（v0.5.8 全量体检 P3-6）：读-改-写画像与并发的
        # update_learner_profile_sync / save_sync_payload 画像整包写交错时，
        # 后写者基于旧快照整包覆盖，先删的盲区复活或另一请求的修改丢失
        with self._profile_lock:
            current = self.get_learner_profile_sync()
            misconceptions = current.get("misconceptions", [])
            new_misconceptions = [m for m in misconceptions if m.get("id") != misconception_id]
            current["misconceptions"] = new_misconceptions
            now_str = _now_iso()
            current["updated_at"] = now_str

            with self._get_connection() as conn:
                cursor = conn.cursor()
                if misconception_id:
                    cursor.execute(
                        "INSERT INTO sync_tombstones (object_id, kind, deleted_at) VALUES (?, 'misconception', ?) "
                        "ON CONFLICT(object_id) DO NOTHING",
                        (misconception_id, now_str),
                    )
                cursor.execute(
                    """
                    INSERT INTO learner_profile (id, data, updated_at)
                    VALUES ('local', ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        data = excluded.data,
                        updated_at = excluded.updated_at
                    """,
                    (json.dumps(current, ensure_ascii=False), now_str),
                )
                conn.commit()
        return True

    async def delete_misconception(self, misconception_id: str) -> bool:
        return await asyncio.to_thread(self.delete_misconception_sync, misconception_id)

    def get_db_stats_sync(self) -> dict[str, int]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            stats = {}
            for table in (
                "courses",
                "documents",
                "question_banks",
                "bank_questions",
                "mistakes",
                "mindmaps",
                "annotations",
                "learner_profile",
            ):
                cursor.execute(f"SELECT COUNT(*) FROM {table}")
                stats[table] = cursor.fetchone()[0]
            return stats

    async def get_db_stats(self) -> dict[str, int]:
        return await asyncio.to_thread(self.get_db_stats_sync)

    def draw_bank_round_sync(
        self, bank_id: str, mode: str, size: int
    ) -> tuple[list[dict[str, Any]], int, Optional[dict[str, Any]]]:
        """云端服务端独立抽题组轮（当本地 Worker 离线或纯 Web 模式直接运行）。"""
        bank = self.get_bank_sync(bank_id)
        if not bank:
            return [], 0, None

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT id, bank_id, seq, qtype, title, options, answer, analysis, difficulty, images, knowledge_point_id, created_at, raw_json
                FROM bank_questions WHERE bank_id = ? ORDER BY seq ASC
                """,
                (bank_id,),
            )
            raw_rows = cursor.fetchall()
            all_questions = []
            for r in raw_rows:
                d = dict(r)
                if d.get("raw_json"):
                    try:
                        raw_d = json.loads(d["raw_json"])
                        for k in ("answer_raw", "explanation", "ai_explanation"):
                            if k in raw_d and not d.get(k):
                                d[k] = raw_d[k]
                        if "images" in raw_d:
                            d["images"] = raw_d["images"]
                        if "knowledge_point_id" in raw_d:
                            d["knowledge_point_id"] = str(raw_d.get("knowledge_point_id") or "")
                    except Exception:
                        pass
                d["knowledge_point_id"] = str(d.get("knowledge_point_id") or "")
                d["images"] = _images_to_list(d.get("images"))
                if not d.get("explanation") and d.get("analysis"):
                    d["explanation"] = d["analysis"]
                try:
                    d["options"] = json.loads(d["options"]) if isinstance(d["options"], str) else (d["options"] or [])
                except Exception:
                    d["options"] = []
                all_questions.append(d)

            # 查询每题最近一次作答状态（rn = 1）
            cursor.execute(
                """
                SELECT question_id, is_correct, is_doubtful, created_at
                FROM (
                    SELECT question_id, is_correct, is_doubtful, created_at,
                           ROW_NUMBER() OVER (PARTITION BY question_id ORDER BY created_at DESC) AS rn
                    FROM bank_attempts WHERE bank_id = ? AND is_revoked = 0
                ) WHERE rn = 1
                """,
                (bank_id,),
            )
            latest = {r[0]: (int(r[1] or 0), int(r[2] or 0), r[3]) for r in cursor.fetchall()}

        def _dedup_key(q: dict) -> tuple:
            norm_title = " ".join((q.get("title") or "").split())
            norm_opts = ()
            if q.get("qtype") != "judge" and q.get("options"):
                norm_opts = tuple(" ".join(str(o).split()) for o in q["options"] if str(o).strip())
            return (q.get("qtype"), norm_title, norm_opts, " ".join((q.get("answer") or "").split()))

        if mode == "wrong":
            candidates = [
                q for q in all_questions
                if latest.get(q["id"]) and (latest[q["id"]][0] == 0 or latest[q["id"]][1] == 1)
            ]
        elif mode == "today_wrong":
            # 今日错题：最近一次未撤回作答发生在本地今天且失败 / 存疑（与桌面端口径一致）
            today_local = datetime.now().astimezone().date()
            candidates = []
            for q in all_questions:
                info = latest.get(q["id"])
                if not info or not (info[0] == 0 or info[1] == 1):
                    continue
                try:
                    ts = str(info[2] or "").replace("Z", "+00:00")
                    dt = datetime.fromisoformat(ts)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt.astimezone().date() == today_local:
                        candidates.append(q)
                except (TypeError, ValueError):
                    continue
        elif mode == "new":
            attempted_ids = set(latest.keys())
            attempted_keys = {_dedup_key(q) for q in all_questions if q["id"] in attempted_ids}
            candidates = [
                q for q in all_questions
                if q["id"] not in attempted_ids and _dedup_key(q) not in attempted_keys
            ]
        else:
            candidates = all_questions

        # 题目指纹去重（保证同一套题内无重复题）
        seen = set()
        unique_candidates = []
        for q in candidates:
            k = _dedup_key(q)
            if k not in seen:
                seen.add(k)
                unique_candidates.append(q)

        pool_size = len(unique_candidates)
        if not unique_candidates:
            return [], 0, bank

        if size and pool_size > size:
            picked = random.sample(unique_candidates, size)
        else:
            picked = list(unique_candidates)
            random.shuffle(picked)

        outs = []
        for q in picked:
            is_passed = bool(latest.get(q["id"]) and latest[q["id"]][0] == 1)
            ai_exp = q.get("ai_explanation") or "" if is_passed else ""
            outs.append({
                "id": q["id"],
                "seq": q.get("seq", 0),
                "qtype": q.get("qtype", "single"),
                "title": q.get("title", ""),
                "options": q.get("options", []),
                "difficulty": q.get("difficulty", ""),
                "images": q.get("images", []),
                "knowledge_point_id": q.get("knowledge_point_id", ""),
                "ai_explanation": ai_exp,
            })

        return outs, pool_size, bank

    async def draw_bank_round(
        self, bank_id: str, mode: str, size: int
    ) -> tuple[list[dict[str, Any]], int, Optional[dict[str, Any]]]:
        return await asyncio.to_thread(self.draw_bank_round_sync, bank_id, mode, size)

    def submit_bank_attempt_sync(
        self, question_id: str, content: list[str], is_doubtful: bool = False
    ) -> dict[str, Any]:
        """云端服务端独立判题与作答落库。"""
        # 先轻量定位 bank_id 以取锁（v0.5.8 体检 P2）：云端 bank 写路径此前无锁
        with self._get_connection() as conn:
            bid_row = conn.execute(
                "SELECT bank_id FROM bank_questions WHERE id = ?", (question_id,)
            ).fetchone()
        if not bid_row:
            raise LookupError("题目不存在或已被移除")
        with self._bank_write_lock(str(bid_row[0])):
            return self._submit_attempt_locked(question_id, content, is_doubtful)

    def _submit_attempt_locked(
        self, question_id: str, content: list[str], is_doubtful: bool = False
    ) -> dict[str, Any]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            # 读题放进与写同一事务（v0.5.8 体检 P2）：SELECT 在 autocommit 下
            # 与并发改题交错会读到半新状态。改 BEGIN IMMEDIATE（v0.5.8 全量体检
            # P2-7）：deferred 读事务在并发 push 大事务提交后升级写会抛
            # SQLITE_BUSY_SNAPSHOT（busy_timeout 不适用）→ 刷题提交间歇性 500；
            # 立即事务一开始就拿写锁，靠 busy_timeout 排队等待
            conn.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM bank_questions WHERE id = ?", (question_id,))
            row = cursor.fetchone()
            if not row:
                raise LookupError("题目不存在或已被移除")

            q = dict(row)
            if q.get("raw_json"):
                try:
                    raw_d = json.loads(q["raw_json"])
                    for k in ("answer_raw", "explanation", "ai_explanation"):
                        if k in raw_d and not q.get(k):
                            q[k] = raw_d[k]
                except Exception:
                    pass
            if not q.get("explanation") and q.get("analysis"):
                q["explanation"] = q["analysis"]

            answer = q.get("answer", "")
            qtype = q.get("qtype", "single")
            passed = judge_answer(qtype, answer, content)
            user_ans = ",".join(x.strip().upper() for x in content if x and x.strip())
            aid = f"att_{uuid.uuid4().hex[:12]}"
            now_str = _now_iso()

            attempt_dict = {
                "id": aid,
                "bank_id": q["bank_id"],
                "question_id": q["id"],
                "content": user_ans,
                "passed": passed,
                "is_doubtful": is_doubtful,
                "is_revoked": False,
                "created_at": now_str,
                "updated_at": now_str,
                "user_id": "local",
            }

            cursor.execute(
                """
                INSERT INTO bank_attempts (id, bank_id, question_id, user_answer, is_correct, is_doubtful, created_at, raw_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    aid,
                    q["bank_id"],
                    q["id"],
                    user_ans,
                    1 if passed else 0,
                    1 if is_doubtful else 0,
                    now_str,
                    json.dumps(attempt_dict, ensure_ascii=False),
                ),
            )
            conn.commit()

            return {
                "attempt_id": aid,
                "passed": passed,
                "is_doubtful": is_doubtful,
                "user_answer": user_ans,
                "answer": answer,
                "correct_answer": format_correct_answer(qtype, answer),
                "answer_raw": q.get("answer_raw") or answer,
                "explanation": q.get("explanation") or "",
                "ai_explanation": q.get("ai_explanation") or "",
            }

    async def submit_bank_attempt(
        self, question_id: str, content: list[str], is_doubtful: bool = False
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.submit_bank_attempt_sync, question_id, content, is_doubtful
        )

    def update_bank_question_sync(
        self, question_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        """云端服务端独立支持题目纠错改题与答案重判。"""
        # 先轻量定位 bank_id 以取锁（v0.5.8 体检 P2，对齐桌面端口径）
        with self._get_connection() as conn:
            bid_row = conn.execute(
                "SELECT bank_id FROM bank_questions WHERE id = ?", (question_id,)
            ).fetchone()
        if not bid_row:
            raise LookupError("题目不存在")
        with self._bank_write_lock(str(bid_row[0])):
            return self._update_question_locked(question_id, updates)

    def _update_question_locked(
        self, question_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            # BEGIN IMMEDIATE（P2-7 同口径）：deferred 读事务升级写撞 BUSY_SNAPSHOT
            conn.execute("BEGIN IMMEDIATE")
            cursor.execute("SELECT * FROM bank_questions WHERE id = ?", (question_id,))
            row = cursor.fetchone()
            if not row:
                raise LookupError("题目不存在")
            q = dict(row)
            raw_d = json.loads(q["raw_json"]) if q.get("raw_json") else {}
            raw_d.setdefault("updated_at", "")
            raw_d["updated_at"] = _now_iso()

            title = updates.get("title")
            options = updates.get("options")
            answer = updates.get("answer")
            explanation = updates.get("explanation")
            difficulty = updates.get("difficulty")

            if title is not None and str(title).strip():
                q["title"] = str(title).strip()
                raw_d["title"] = q["title"]

            content_changed = False
            if options is not None:
                opts_json = json.dumps(options, ensure_ascii=False) if isinstance(options, list) else str(options)
                if opts_json != q.get("options"):
                    content_changed = True
                q["options"] = opts_json
                raw_d["options"] = options

            if answer is not None and str(answer).strip():
                ans_str = str(answer).strip().upper()
                if ans_str != q.get("answer"):
                    content_changed = True
                q["answer"] = ans_str
                raw_d["answer"] = ans_str
                raw_d["answer_raw"] = ans_str.replace(",", "、")

            if explanation is not None:
                q["analysis"] = str(explanation).strip()
                q["explanation"] = str(explanation).strip()
                raw_d["explanation"] = q["explanation"]

            if difficulty is not None:
                q["difficulty"] = str(difficulty).strip()
                raw_d["difficulty"] = q["difficulty"]

            if updates.get("images") is not None:
                images_list = _sanitize_images_update(updates.get("images"))
                q["images"] = json.dumps(images_list, ensure_ascii=False)
                raw_d["images"] = images_list

            if content_changed:
                q["ai_explanation"] = ""
                raw_d["ai_explanation"] = ""

            raw_json_str = json.dumps(raw_d, ensure_ascii=False)
            q["raw_json"] = raw_json_str
            cursor.execute(
                """
                UPDATE bank_questions
                SET title = ?, options = ?, answer = ?, analysis = ?, difficulty = ?, images = ?, raw_json = ?
                WHERE id = ?
                """,
                (
                    q["title"],
                    q["options"],
                    q["answer"],
                    q.get("analysis", ""),
                    q.get("difficulty", ""),
                    _images_to_column(q.get("images")),
                    raw_json_str,
                    question_id,
                ),
            )

            recalibrated_attempt = None
            if content_changed:
                # 全量重判该题全部作答（v0.5.8 体检 P2）：只重判最新一条会让
                # 云端 accuracy（全量聚合）与题目当前答案口径脱钩（桌面端
                # v0.5.3 已改全量重判，云端独立刷题路径此刻对齐）
                cursor.execute(
                    """
                    SELECT id, user_answer, is_correct, is_doubtful, raw_json
                    FROM bank_attempts WHERE question_id = ?
                    ORDER BY created_at
                    """,
                    (question_id,),
                )
                att_rows = cursor.fetchall()
                att_row = None
                new_passed = None
                for att_row, new_passed in (
                    (r, judge_answer(q["qtype"], q["answer"], [x.strip() for x in (r[1] or "").split(",") if x.strip()]))
                    for r in att_rows
                ):
                    if bool(new_passed) != bool(att_row[2]):
                        try:
                            att_raw = json.loads(att_row[4]) if att_row[4] else {}
                        except Exception:
                            att_raw = {}
                        att_raw["passed"] = bool(new_passed)
                        att_raw["updated_at"] = raw_d["updated_at"]
                        cursor.execute(
                            "UPDATE bank_attempts SET is_correct = ?, raw_json = ? WHERE id = ?",
                            (1 if new_passed else 0, json.dumps(att_raw, ensure_ascii=False), att_row[0]),
                        )
                if att_row is not None:
                    att_id = att_row[0]
                    u_ans = att_row[1] or ""
                    recalibrated_attempt = {
                        "attempt_id": att_id,
                        "passed": bool(new_passed),
                        "is_doubtful": bool(att_row[3]),
                        "user_answer": u_ans,
                        "answer": q["answer"],
                        "correct_answer": format_correct_answer(q["qtype"], q["answer"]),
                        "answer_raw": raw_d.get("answer_raw") or q["answer"],
                        "explanation": q.get("explanation") or "",
                    }

            conn.commit()

            q_out = dict(q)
            if q_out.get("raw_json"):
                try:
                    raw_d = json.loads(q_out["raw_json"])
                    for k in ("answer_raw", "explanation", "ai_explanation"):
                        if k in raw_d and not q_out.get(k):
                            q_out[k] = raw_d[k]
                except Exception:
                    pass
            try:
                q_out["options"] = json.loads(q_out["options"]) if isinstance(q_out["options"], str) else q_out["options"]
            except Exception:
                pass
            if q_out.get("raw_json"):
                try:
                    raw_o = json.loads(q_out["raw_json"])
                    if "images" in raw_o:
                        q_out["images"] = raw_o["images"]
                except Exception:
                    pass
            q_out["images"] = _images_to_list(q_out.get("images"))
            return {
                "question": q_out,
                "recalibrated_result": recalibrated_attempt,
            }

    async def update_bank_question(
        self, question_id: str, updates: dict[str, Any]
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.update_bank_question_sync, question_id, updates)

    def save_question_ai_explanation_sync(self, question_id: str, ai_explanation: str) -> None:
        """持久化保存云端生成的错题 AI 解析。"""
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            cursor.execute("SELECT raw_json FROM bank_questions WHERE id = ?", (question_id,))
            row = cursor.fetchone()
            if not row:
                return
            raw_d = json.loads(row[0]) if row[0] else {}
            raw_d["ai_explanation"] = ai_explanation
            raw_d["updated_at"] = _now_iso()
            cursor.execute(
                "UPDATE bank_questions SET raw_json = ? WHERE id = ?",
                (json.dumps(raw_d, ensure_ascii=False), question_id),
            )
            conn.commit()

    async def save_question_ai_explanation(self, question_id: str, ai_explanation: str) -> None:
        await asyncio.to_thread(self.save_question_ai_explanation_sync, question_id, ai_explanation)

    def update_bank_prompt_sync(self, bank_id: str, ai_prompt: str) -> bool:
        """更新题库自定义 AI 提示词。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT raw_json FROM question_banks WHERE id = ?", (bank_id,))
            row = cursor.fetchone()
            if not row:
                return False
            raw_d = json.loads(row[0]) if row[0] else {}
            raw_d["ai_prompt"] = ai_prompt
            now_str = _now_iso()
            cursor.execute(
                "UPDATE question_banks SET ai_prompt = ?, raw_json = ?, updated_at = ? WHERE id = ?",
                (ai_prompt, json.dumps(raw_d, ensure_ascii=False), now_str, bank_id),
            )
            conn.commit()
            return True

    async def update_bank_prompt(self, bank_id: str, ai_prompt: str) -> bool:
        return await asyncio.to_thread(self.update_bank_prompt_sync, bank_id, ai_prompt)

    def record_study_ping_sync(self, seconds: int) -> None:
        """记录学习时长打点。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            now_str = _now_iso()
            cursor.execute(
                """
                INSERT INTO sync_metadata (key, value, updated_at)
                VALUES ('study_seconds', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = CAST(CAST(value AS INTEGER) + ? AS TEXT),
                    updated_at = excluded.updated_at
                """,
                (str(seconds), now_str, seconds),
            )
            conn.commit()

    async def record_study_ping(self, seconds: int) -> None:
        await asyncio.to_thread(self.record_study_ping_sync, seconds)

    # ==========================
    # 每用户私有设置与 AI 用量（位于租户库）
    # ==========================
    def get_user_settings_sync(self) -> dict[str, str]:
        with self._get_connection() as conn:
            rows = conn.execute("SELECT key, value FROM user_settings").fetchall()
            return {str(r[0]): str(r[1]) for r in rows}

    def set_user_settings_sync(self, updates: dict[str, str]) -> None:
        now_str = _now_iso()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for k, v in updates.items():
                conn.execute(
                    """
                    INSERT INTO user_settings (key, value, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                    """,
                    (str(k), str(v), now_str),
                )
            conn.commit()

    def record_ai_usage_sync(
        self,
        scene: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        date_str = datetime.now(timezone.utc).date().isoformat()
        now_str = _now_iso()
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO ai_usage (date, scene, model, prompt_tokens, completion_tokens, calls, created_at) "
                "VALUES (?, ?, ?, ?, ?, 1, ?)",
                (
                    date_str,
                    (scene or "")[:200],
                    (model or "")[:120],
                    int(prompt_tokens or 0),
                    int(completion_tokens or 0),
                    now_str,
                ),
            )
            conn.commit()

    async def record_ai_usage(
        self,
        scene: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
    ) -> None:
        await asyncio.to_thread(
            self.record_ai_usage_sync, scene, model, prompt_tokens, completion_tokens
        )

    def get_ai_usage_summary_sync(self, days: int = 30) -> dict[str, Any]:
        days = max(1, min(int(days or 30), 365))
        today = datetime.now(timezone.utc).date()
        day_list = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
        start_date = day_list[0]
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT date, model, SUM(calls) AS calls, "
                "SUM(prompt_tokens) AS prompt_tokens, SUM(completion_tokens) AS completion_tokens "
                "FROM ai_usage WHERE date >= ? GROUP BY date, model",
                (start_date,),
            ).fetchall()
            today_row = conn.execute(
                "SELECT COALESCE(SUM(calls),0) AS calls, "
                "COALESCE(SUM(prompt_tokens),0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens),0) AS completion_tokens "
                "FROM ai_usage WHERE date = ?",
                (today.isoformat(),),
            ).fetchone()
            all_row = conn.execute(
                "SELECT COALESCE(SUM(calls),0) AS calls, "
                "COALESCE(SUM(prompt_tokens),0) AS prompt_tokens, "
                "COALESCE(SUM(completion_tokens),0) AS completion_tokens FROM ai_usage"
            ).fetchone()

        by_day: dict[str, dict[str, int]] = {
            d: {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0} for d in day_list
        }
        by_model: dict[str, dict[str, Any]] = {}
        for r in rows:
            date_key = str(r["date"])
            bucket = by_day.setdefault(
                date_key, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
            )
            calls = int(r["calls"] or 0)
            pt = int(r["prompt_tokens"] or 0)
            ct = int(r["completion_tokens"] or 0)
            bucket["calls"] += calls
            bucket["prompt_tokens"] += pt
            bucket["completion_tokens"] += ct
            model_key = str(r["model"] or "未知模型")
            mb = by_model.setdefault(
                model_key, {"model": model_key, "calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
            )
            mb["calls"] += calls
            mb["prompt_tokens"] += pt
            mb["completion_tokens"] += ct

        for bucket in by_day.values():
            bucket["tokens"] = bucket["prompt_tokens"] + bucket["completion_tokens"]
        day_rows = [
            {"date": d, **by_day[d]} for d in sorted(by_day.keys())
        ]
        model_rows = []
        for m in sorted(by_model.values(), key=lambda x: x["calls"], reverse=True):
            m["tokens"] = m["prompt_tokens"] + m["completion_tokens"]
            model_rows.append(m)

        def _pack(row: Any) -> dict[str, int]:
            pt = int(row["prompt_tokens"] or 0) if row else 0
            ct = int(row["completion_tokens"] or 0) if row else 0
            return {
                "calls": int(row["calls"] or 0) if row else 0,
                "prompt_tokens": pt,
                "completion_tokens": ct,
                "tokens": pt + ct,
            }

        return {
            "days": day_rows,
            "by_model": model_rows,
            "today": _pack(today_row),
            "totals": _pack(all_row),
            "window_days": days,
            "note": "仅统计当前账号通过本服务端云端大模型产生的调用；本地节点与连接测试不计入。",
        }


class _ScopedRelayDatabase:
    """请求级代理：委托给当前 API 用户的租户库（无上下文时回退到旧 relay.db）。"""

    def __getattr__(self, name: str):
        from server.tenancy import get_current_db

        return getattr(get_current_db(), name)


_relay_db_instance = RelayDatabase()
relay_db = _ScopedRelayDatabase()
