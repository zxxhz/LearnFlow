"""云端 SQLite 数据持久化与查询引擎。

支持：
1. 本地客户端推送上来的结构化数据（课程、文档讲义、题库、错题、思维导图、批注等）的批量事务存储与增量 Upsert。
2. 当本地 Worker 离线时，云端服务直接根据 SQLite 中的数据提供查询服务，实现外网随时查看讲义与题库。
3. 纯 Python 标准库 sqlite3 实现，开启 WAL 模式保证高并发读性能与极致稳定性。
"""
import asyncio
from contextlib import contextmanager
import hashlib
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


class AttemptConflictError(ValueError):
    """attempt_id 冲突：主观题同 ID 已按相反自评结果落库，需新 ID 重新提交改评。"""


def _bump_iso_version(prev: str, now: str) -> str:
    """生成严格大于旧版本的更新时间，保证解绑/修复等云端改写能经 pull 回传。"""
    if not prev or now > prev:
        return now
    try:
        prev_dt = datetime.fromisoformat(prev.replace("Z", "+00:00"))
        return (prev_dt + timedelta(microseconds=1)).isoformat()
    except Exception:
        return prev + "~"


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


def _parse_json_obj(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not raw or not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _legacy_nodes_to_root(nodes: Any, title: str = "新建思维导图") -> dict[str, Any]:
    """旧版云端只存 nodes 列表时的兼容转换：nodes 作为根节点的子分支。"""
    if isinstance(nodes, dict):
        return nodes
    if not isinstance(nodes, list):
        nodes = []

    def _conv(item: Any) -> Optional[dict[str, Any]]:
        if not isinstance(item, dict):
            return None
        children = item.get("children")
        conv_children = []
        if isinstance(children, list):
            for c in children:
                cc = _conv(c)
                if cc is not None:
                    conv_children.append(cc)
        raw_title = item.get("title") or item.get("text") or ""
        return {
            "id": str(item.get("id") or uuid.uuid4().hex[:12]),
            "title": str(raw_title).strip() or "未命名概念",
            "summary": str(item.get("summary") or ""),
            "detail": str(item.get("detail") or ""),
            "children": conv_children,
            "collapsed": bool(item.get("collapsed", False)),
        }

    children = [c for c in (_conv(n) for n in nodes) if c is not None]
    return {
        "id": "root",
        "title": str(title or "").strip() or "新建思维导图",
        "summary": "",
        "detail": "",
        "children": children,
        "collapsed": False,
    }


def _count_mindmap_nodes(node: Any) -> int:
    if not isinstance(node, dict) or not node:
        return 0
    n = 1
    children = node.get("children")
    if isinstance(children, list):
        for c in children:
            n += _count_mindmap_nodes(c)
    return n


def _normalize_mindmap_detail(row: dict[str, Any]) -> dict[str, Any]:
    """把云端 minds 行（新旧快照）统一为 MindMapDetail 结构。

    优先从 raw_json 恢复桌面端上传的完整 root / settings（横向连线存于
    settings.cross_links）；旧版只有 nodes 列的行转换为 root 子分支。
    """
    raw = _parse_json_obj(row.get("raw_json"))
    title = str(row.get("title") or raw.get("title") or "新建思维导图")

    raw_root = raw.get("root")
    if not isinstance(raw_root, dict) or not raw_root:
        raw_nodes = raw.get("nodes")
        if isinstance(raw_nodes, dict) and raw_nodes:
            raw_root = raw_nodes
        elif isinstance(raw_nodes, list) and raw_nodes:
            raw_root = _legacy_nodes_to_root(raw_nodes, title)

    col_nodes: Any = row.get("nodes")
    if isinstance(col_nodes, str):
        try:
            col_nodes = json.loads(col_nodes)
        except Exception:
            col_nodes = []
    if not isinstance(col_nodes, (list, dict)):
        col_nodes = []

    if not isinstance(raw_root, dict) or not raw_root:
        if isinstance(col_nodes, list) and col_nodes:
            raw_root = _legacy_nodes_to_root(col_nodes, title)
        elif isinstance(col_nodes, dict) and col_nodes:
            raw_root = col_nodes
        else:
            raw_root = {
                "id": "root",
                "title": title,
                "summary": "",
                "detail": "",
                "children": [],
                "collapsed": False,
            }

    raw_settings = raw.get("settings")
    if isinstance(raw_settings, dict):
        settings = dict(raw_settings)
    elif isinstance(row.get("settings"), dict):
        settings = dict(row["settings"])
    else:
        settings = {}

    # nodes 保留旧字段兼容：旧行给旧列表，新行若没有 nodes 列则给 root 子分支
    if isinstance(col_nodes, list) and col_nodes:
        legacy_nodes = col_nodes
    elif isinstance(col_nodes, dict) and col_nodes:
        legacy_nodes = [col_nodes]
    else:
        ch = raw_root.get("children")
        legacy_nodes = ch if isinstance(ch, list) else []

    has_tree = bool(
        (isinstance(raw.get("root"), dict) and raw.get("root"))
        or (isinstance(raw.get("nodes"), (list, dict)) and raw.get("nodes"))
        or (isinstance(col_nodes, (list, dict)) and col_nodes)
    )

    return {
        "id": str(row.get("id") or ""),
        "title": title,
        "topic": str(row.get("topic") or raw.get("topic") or ""),
        "root": raw_root,
        "settings": settings,
        "source": str(raw.get("source") or "manual"),
        "course_id": raw.get("course_id") if raw.get("course_id") is not None else None,
        "node_count": _count_mindmap_nodes(raw_root),
        "nodes": legacy_nodes,
        "has_tree": has_tree,
        "created_at": row.get("created_at") or raw.get("created_at") or "",
        "updated_at": row.get("updated_at") or raw.get("updated_at") or "",
    }


def _normalize_options(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x) for x in raw]
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = None
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
        return [raw]
    return []


def question_content_digest(question: dict[str, Any]) -> str:
    """题目内容摘要（AI 解析回写前比对用）：不含 ai_explanation 与时间戳。"""
    content = {
        "qtype": str(question.get("qtype") or ""),
        "title": str(question.get("title") or ""),
        "options": _normalize_options(question.get("options")),
        "answer": str(question.get("answer") or ""),
        "analysis": str(question.get("analysis") or ""),
        "explanation": str(question.get("explanation") or ""),
        "difficulty": str(question.get("difficulty") or ""),
        "images": _images_to_list(question.get("images")),
    }
    blob = json.dumps(content, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


_UNSUPPORTED_SYNC_ENTITIES: dict[str, str] = {
    "exercises": "课程练习（exercises）仅本地保存，云端暂不存储/不参与双向同步",
    "exercise_attempts": "课程练习作答（exercise_attempts）仅本地保存，云端暂不存储/不参与双向同步",
    "learner_misconceptions": "认知盲区已随 learner_profile.misconceptions 同步，独立数组不再单独存储",
}


def _unsupported_sync_items(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """找出上传包里云端不支持/未同步的实体（issue 13 明确提示）。"""
    out: list[dict[str, Any]] = []
    for key, reason in _UNSUPPORTED_SYNC_ENTITIES.items():
        if key == "learner_misconceptions" and payload.get("learner_profile"):
            # 盲区已合并进画像同步，不算未同步
            continue
        val = payload.get(key)
        if val:
            count = len(val) if isinstance(val, (list, dict)) else 1
            out.append({"entity": key, "count": count, "reason": reason})
    return out


def _question_row_to_dict(row: Any) -> dict[str, Any]:
    """bank_questions 行（含 raw_json）→ 统一题目字典（前端/摘要口径一致）。"""
    d = dict(row)
    raw_d = _parse_json_obj(d.get("raw_json"))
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
    d["knowledge_point_id"] = str(d.get("knowledge_point_id") or "")
    d["images"] = _images_to_list(d.get("images"))
    if not d.get("explanation") and d.get("analysis"):
        d["explanation"] = d["analysis"]
    d["options"] = _normalize_options(d.get("options"))
    return d


def _mistake_source(m: dict[str, Any]) -> str:
    src = str(m.get("source") or "").strip().lower()
    if src in ("bank", "exercise"):
        return src
    if m.get("exercise_id") and not m.get("bank_id"):
        return "exercise"
    return "bank"


def _norm_mistake_id(m: dict[str, Any]) -> str:
    """错题主键按来源区分（issue 27）：
    - bank：沿用历史 `{bank_id}_{question_id}`（无显式 id 时）以兼容旧数据；
    - exercise：`exercise:{exercise_id}`（按练习题聚合，避免 None_None 互相覆盖）。
    """
    explicit = str(m.get("id") or "").strip()
    if explicit:
        return explicit
    if _mistake_source(m) == "exercise":
        eid = str(m.get("exercise_id") or "").strip()
        if eid:
            return f"exercise:{eid}"
        att_id = str(m.get("attempt_id") or "").strip()
        return f"exercise_attempt:{att_id}" if att_id else ""
    return f"{m.get('bank_id')}_{m.get('question_id')}"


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

    def close_sync(self) -> None:
        """issue 24：释放库句柄并尽量把 WAL 合并回主库（便于 Windows 下替换/删除文件）。"""
        if str(self.db_path) == ":memory:" or not self.db_path.exists():
            return
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=5.0)
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                conn.close()
        except sqlite3.Error:
            pass

    async def close(self) -> None:
        await asyncio.to_thread(self.close_sync)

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

            CREATE TABLE IF NOT EXISTS bank_courses (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                linked_course_id TEXT DEFAULT '',
                sort_order INTEGER DEFAULT 0,
                created_at TEXT,
                updated_at TEXT,
                raw_json TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_bank_courses_linked_course ON bank_courses(linked_course_id);

            CREATE TABLE IF NOT EXISTS question_banks (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                source_file TEXT DEFAULT '',
                question_count INTEGER DEFAULT 0,
                ai_prompt TEXT DEFAULT '',
                bank_course_id TEXT DEFAULT '',
                chapter_order INTEGER DEFAULT 0,
                sort_order INTEGER DEFAULT 0,
                document_id TEXT DEFAULT '',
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

            -- 每日学习时长（issue 13）：按本地日期聚合的累计秒数，两端往返合并
            CREATE TABLE IF NOT EXISTS study_days (
                day TEXT PRIMARY KEY,
                seconds INTEGER DEFAULT 0,
                updated_at TEXT
            );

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

            -- 云端离线模式下的轻量 AI 助教消息记录（按租户隔离）
            CREATE TABLE IF NOT EXISTS cloud_messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_cloud_msgs_conv ON cloud_messages(conversation_id, created_at);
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

            cursor.execute("PRAGMA table_info(bank_courses)")
            _bc_cols = {row[1] for row in cursor.fetchall()}
            if "sort_order" not in _bc_cols:
                cursor.execute(
                    "ALTER TABLE bank_courses ADD COLUMN sort_order INTEGER DEFAULT 0"
                )

            cursor.execute("PRAGMA table_info(question_banks)")
            _qb_cols = {row[1] for row in cursor.fetchall()}
            if "document_id" not in _qb_cols:
                cursor.execute(
                    "ALTER TABLE question_banks ADD COLUMN document_id TEXT DEFAULT ''"
                )
            if "bank_course_id" not in _qb_cols:
                cursor.execute(
                    "ALTER TABLE question_banks ADD COLUMN bank_course_id TEXT DEFAULT ''"
                )
            if "chapter_order" not in _qb_cols:
                cursor.execute(
                    "ALTER TABLE question_banks ADD COLUMN chapter_order INTEGER DEFAULT 0"
                )
            if "sort_order" not in _qb_cols:
                cursor.execute(
                    "ALTER TABLE question_banks ADD COLUMN sort_order INTEGER DEFAULT 0"
                )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_qbanks_course ON question_banks(bank_course_id)"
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
            "bank_courses": 0,
            "banks": 0,
            "bank_questions": 0,
            "bank_attempts": 0,
            "mistakes": 0,
            "mindmaps": 0,
            "annotations": 0,
            "study_days": 0,
        }
        now_str = _now_iso()

        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()

            def _is_stale_incoming(existing_ts: str, incoming_ts: str) -> bool:
                """新者胜比较：空串视为最旧，仅在 incoming < existing 时拒绝旧快照覆盖。"""
                return bool(existing_ts) and incoming_ts < existing_ts

            def _bump_version(prev: str, now: str) -> str:
                return _bump_iso_version(prev, now)

            def _unbind_banks_from_documents(doc_ids: list[str], now: str) -> None:
                """章节/课程删除后解除题库挂靠，并同步刷新 version 与 raw_json。"""
                if not doc_ids:
                    return
                for i in range(0, len(doc_ids), 500):
                    ch = doc_ids[i : i + 500]
                    ph = ",".join("?" * len(ch))
                    cursor.execute(
                        "SELECT id, name, source_file, question_count, ai_prompt, created_at, "
                        f"updated_at, raw_json FROM question_banks WHERE document_id IN ({ph})",
                        ch,
                    )
                    for row in cursor.fetchall():
                        raw_b = _parse_json_obj(row["raw_json"])
                        prev_ts = max(
                            str(row["updated_at"] or ""),
                            str(raw_b.get("updated_at") or ""),
                        )
                        new_ts = _bump_version(prev_ts, now)
                        if not raw_b:
                            # 历史行 raw_json 缺失时用列值兜底，避免 pull 产出残缺题库对象
                            raw_b = {
                                "id": row["id"],
                                "name": row["name"] or "未命名题库",
                                "source_file": row["source_file"] or "",
                                "question_count": int(row["question_count"] or 0),
                                "ai_prompt": row["ai_prompt"] or "",
                                "created_at": row["created_at"] or now,
                                "updated_at": new_ts,
                            }
                        raw_b["document_id"] = ""
                        raw_b["updated_at"] = new_ts
                        cursor.execute(
                            "UPDATE question_banks SET document_id = '', updated_at = ?, raw_json = ? WHERE id = ?",
                            (new_ts, json.dumps(raw_b, ensure_ascii=False), row["id"]),
                        )

            def _unbind_banks_from_bank_courses(bc_ids: list[str], now: str) -> None:
                """题库课程删除后解除下属题库归属，并同步刷新 version 与 raw_json。"""
                if not bc_ids:
                    return
                for i in range(0, len(bc_ids), 500):
                    ch = bc_ids[i : i + 500]
                    ph = ",".join("?" * len(ch))
                    cursor.execute(
                        "SELECT id, name, source_file, question_count, ai_prompt, document_id, created_at, "
                        f"updated_at, raw_json FROM question_banks WHERE bank_course_id IN ({ph})",
                        ch,
                    )
                    for row in cursor.fetchall():
                        raw_b = _parse_json_obj(row["raw_json"])
                        prev_ts = max(
                            str(row["updated_at"] or ""),
                            str(raw_b.get("updated_at") or ""),
                        )
                        new_ts = _bump_version(prev_ts, now)
                        if not raw_b:
                            raw_b = {
                                "id": row["id"],
                                "name": row["name"] or "未命名题库",
                                "source_file": row["source_file"] or "",
                                "question_count": int(row["question_count"] or 0),
                                "ai_prompt": row["ai_prompt"] or "",
                                "document_id": row["document_id"] or "",
                                "created_at": row["created_at"] or now,
                                "updated_at": new_ts,
                            }
                        raw_b["bank_course_id"] = ""
                        raw_b["chapter_order"] = 0
                        raw_b["sort_order"] = 0
                        raw_b["updated_at"] = new_ts
                        cursor.execute(
                            "UPDATE question_banks SET bank_course_id = '', chapter_order = 0, sort_order = 0, "
                            "updated_at = ?, raw_json = ? WHERE id = ?",
                            (new_ts, json.dumps(raw_b, ensure_ascii=False), row["id"]),
                        )

            def _unbind_bank_courses_from_courses(course_ids: list[str], now: str) -> None:
                """学习课程删除后解除题库课程的 linked_course_id，并刷新 version 与 raw_json。"""
                if not course_ids:
                    return
                for i in range(0, len(course_ids), 500):
                    ch = course_ids[i : i + 500]
                    ph = ",".join("?" * len(ch))
                    cursor.execute(
                        "SELECT id, name, description, created_at, updated_at, raw_json "
                        f"FROM bank_courses WHERE linked_course_id IN ({ph})",
                        ch,
                    )
                    for row in cursor.fetchall():
                        raw_bc = _parse_json_obj(row["raw_json"])
                        prev_ts = max(
                            str(row["updated_at"] or ""),
                            str(raw_bc.get("updated_at") or ""),
                        )
                        new_ts = _bump_version(prev_ts, now)
                        if not raw_bc:
                            raw_bc = {
                                "id": row["id"],
                                "name": row["name"] or "未命名题库课程",
                                "description": row["description"] or "",
                                "created_at": row["created_at"] or now,
                                "updated_at": new_ts,
                            }
                        raw_bc["linked_course_id"] = ""
                        raw_bc["updated_at"] = new_ts
                        cursor.execute(
                            "UPDATE bank_courses SET linked_course_id = '', updated_at = ?, raw_json = ? WHERE id = ?",
                            (new_ts, json.dumps(raw_bc, ensure_ascii=False), row["id"]),
                        )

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
            # 同一次 push 同时携带「课程删除墓碑」与新版本题库快照时，课程下属文档即将被删除，
            # 先把这些文档 id 视为已删除，防止题库重新挂靠到同包内将删的章节。
            _payload_course_tombs = [
                str(t.get("object_id"))
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict)
                and t.get("kind") == "course"
                and t.get("object_id")
            ]
            for _i in range(0, len(_payload_course_tombs), 500):
                _ch = _payload_course_tombs[_i : _i + 500]
                _ph = ",".join("?" * len(_ch))
                cursor.execute(
                    f"SELECT id FROM documents WHERE course_id IN ({_ph})", _ch
                )
                _tomb_ids |= {str(r[0]) for r in cursor.fetchall() if r[0]}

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
            # 同时记录被过滤章节 ID 并补记文档墓碑：防止同包/后续 push 题库仍挂到
            # 已删课程下的离线章节，云端元数据接口也能统一按删除记录拒绝。
            _filtered_doc_ids: set[str] = set()
            documents = []
            for d in payload.get("documents") or []:
                did = str(d.get("id") or "")
                cid = str(d.get("course_id") or "")
                if did in _tomb_ids or cid in _tomb_ids:
                    if did:
                        _filtered_doc_ids.add(did)
                    continue
                documents.append(d)
            if _filtered_doc_ids:
                for _did in _filtered_doc_ids:
                    cursor.execute(
                        "INSERT OR IGNORE INTO sync_tombstones (object_id, kind, deleted_at) "
                        "VALUES (?, 'document', ?)",
                        (_did, now_str),
                    )
                _tomb_ids |= _filtered_doc_ids
                # 已存云端题库若挂靠在被过滤的已删课程章节上，必须同事务解绑并推进版本，
                # 不能只写章节墓碑等后续更新；否则已有题库继续引用已删章节。
                _unbind_banks_from_documents(sorted(_filtered_doc_ids), now_str)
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

            # 2.5 Bank Courses
            bank_courses_in = payload.get("bank_courses") or []
            bank_courses_in = [
                bc for bc in bank_courses_in if str(bc.get("id") or "") not in _tomb_ids
            ]
            _existing_bc_raw = _fetch_existing_raw(
                "bank_courses", [str(bc["id"]) for bc in bank_courses_in if bc.get("id")]
            )
            for bc in bank_courses_in:
                bc_id = bc.get("id")
                if not bc_id:
                    continue
                incoming_bc_ts = str(bc.get("updated_at") or "")
                existing_bc_ts = _existing_bc_raw.get(str(bc_id), ("", 0))[0]
                if existing_bc_ts and (not incoming_bc_ts or incoming_bc_ts < existing_bc_ts):
                    counts["bank_courses_skipped_stale"] = (
                        counts.get("bank_courses_skipped_stale", 0) + 1
                    )
                    continue
                effective_bc_ts = incoming_bc_ts or now_str
                bc_existing_row = None
                if str(bc_id) in _existing_bc_raw:
                    bc_existing_row = cursor.execute(
                        "SELECT linked_course_id, sort_order FROM bank_courses WHERE id = ?",
                        (str(bc_id),),
                    ).fetchone()
                if "linked_course_id" in bc and bc.get("linked_course_id") is not None:
                    eff_linked_id = str(bc.get("linked_course_id") or "")[:32]
                elif bc_existing_row is not None:
                    eff_linked_id = str(bc_existing_row[0] or "")[:32]
                else:
                    eff_linked_id = ""
                if eff_linked_id and eff_linked_id in _tomb_ids:
                    eff_linked_id = ""
                if "sort_order" in bc and bc.get("sort_order") is not None:
                    try:
                        eff_bc_sort = max(0, int(bc.get("sort_order") or 0))
                    except (TypeError, ValueError):
                        eff_bc_sort = 0
                elif bc_existing_row is not None:
                    eff_bc_sort = int(bc_existing_row[1] or 0)
                else:
                    eff_bc_sort = 0
                raw_bc = dict(bc)
                raw_bc["updated_at"] = effective_bc_ts
                raw_bc["linked_course_id"] = eff_linked_id
                raw_bc["sort_order"] = eff_bc_sort
                cursor.execute(
                    """
                    INSERT INTO bank_courses (id, name, description, linked_course_id, sort_order, created_at, updated_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        description = excluded.description,
                        linked_course_id = excluded.linked_course_id,
                        sort_order = excluded.sort_order,
                        updated_at = excluded.updated_at,
                        raw_json = excluded.raw_json
                    """,
                    (
                        bc_id,
                        bc.get("name", "未命名题库课程"),
                        bc.get("description", ""),
                        eff_linked_id,
                        eff_bc_sort,
                        bc.get("created_at", now_str),
                        effective_bc_ts,
                        json.dumps(raw_bc, ensure_ascii=False),
                    ),
                )
                counts["bank_courses"] += 1

            # 3. Question Banks
            banks = payload.get("banks") or payload.get("question_banks") or []
            # 墓碑先行过滤（v0.5.8 体检 P1；P2-3 起全集前置见函数开头）
            banks = [b for b in banks if str(b.get("id") or "") not in _tomb_ids]
            _existing_bank_raw = _fetch_existing_raw(
                "question_banks", [str(b["id"]) for b in banks if b.get("id")]
            )
            for b in banks:
                bid = b.get("id")
                if not bid:
                    continue
                incoming_b_ts = str(b.get("updated_at") or "")
                existing_b_ts = _existing_bank_raw.get(str(bid), ("", 0))[0]
                # 新者胜（issue 20/21 统一版本规则）：空时间戳视为最旧，仅当云端已有
                # 版本且 incoming 更旧（或缺失）时跳过；等版本幂等重放可覆盖。
                if existing_b_ts and (not incoming_b_ts or incoming_b_ts < existing_b_ts):
                    counts["banks_skipped_stale"] = counts.get("banks_skipped_stale", 0) + 1
                    continue
                effective_b_ts = incoming_b_ts or now_str
                # 旧客户端同版本推送可能缺少 bank_course_id / chapter_order / document_id 字段：
                # 缺字段/None 保留云端现有值，仅显式提供（含空串）才覆盖。
                existing_cols = None
                if str(bid) in _existing_bank_raw:
                    existing_cols = cursor.execute(
                        "SELECT document_id, bank_course_id, chapter_order, sort_order FROM question_banks WHERE id = ?",
                        (str(bid),),
                    ).fetchone()
                if "document_id" in b and b.get("document_id") is not None:
                    effective_doc_id = str(b.get("document_id") or "")[:32]
                else:
                    effective_doc_id = str(existing_cols[0] or "")[:32] if existing_cols else ""
                if "bank_course_id" in b and b.get("bank_course_id") is not None:
                    effective_bc_id = str(b.get("bank_course_id") or "")[:32]
                else:
                    effective_bc_id = str(existing_cols[1] or "")[:32] if existing_cols else ""
                if "chapter_order" in b and b.get("chapter_order") is not None:
                    try:
                        effective_order = max(0, int(b.get("chapter_order") or 0))
                    except (TypeError, ValueError):
                        effective_order = 0
                else:
                    effective_order = int(existing_cols[2] or 0) if existing_cols else 0
                if "sort_order" in b and b.get("sort_order") is not None:
                    try:
                        effective_sort_order = max(0, int(b.get("sort_order") or 0))
                    except (TypeError, ValueError):
                        effective_sort_order = 0
                else:
                    effective_sort_order = int(existing_cols[3] or 0) if existing_cols else 0
                if effective_bc_id and effective_bc_id in _tomb_ids:
                    effective_bc_id = ""
                if not effective_bc_id:
                    effective_order = 0
                # 离线旧设备可能携带已删除章节的 document_id 且版本较新、未带墓碑：
                # 写入前核对已有章节/课程删除记录（墓碑），命中则强制解绑，避免重新挂靠已删章节。
                # 仅当存在删除记录才解绑：章节尚未上传云端的正常挂靠不应被误清。
                if effective_doc_id:
                    if str(effective_doc_id) in _tomb_ids:
                        effective_doc_id = ""
                    else:
                        course_row = cursor.execute(
                            "SELECT course_id FROM documents WHERE id = ?", (effective_doc_id,)
                        ).fetchone()
                        if course_row and str(course_row[0] or "") in _tomb_ids:
                            effective_doc_id = ""
                raw_b = dict(b)
                raw_b["updated_at"] = effective_b_ts
                raw_b["document_id"] = effective_doc_id
                raw_b["bank_course_id"] = effective_bc_id
                raw_b["chapter_order"] = effective_order
                raw_b["sort_order"] = effective_sort_order
                cursor.execute(
                    """
                    INSERT INTO question_banks (id, name, source_file, question_count, ai_prompt, bank_course_id, chapter_order, sort_order, document_id, created_at, updated_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name = excluded.name,
                        source_file = excluded.source_file,
                        question_count = excluded.question_count,
                        ai_prompt = excluded.ai_prompt,
                        bank_course_id = excluded.bank_course_id,
                        chapter_order = excluded.chapter_order,
                        sort_order = excluded.sort_order,
                        document_id = excluded.document_id,
                        updated_at = excluded.updated_at,
                        raw_json = excluded.raw_json
                    """,
                    (
                        bid,
                        b.get("name", "未命名题库"),
                        b.get("source_file", ""),
                        b.get("question_count", 0),
                        b.get("ai_prompt", ""),
                        effective_bc_id,
                        effective_order,
                        effective_sort_order,
                        effective_doc_id,
                        b.get("created_at", now_str),
                        effective_b_ts,
                        json.dumps(raw_b, ensure_ascii=False),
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
            # issue 27：练习错题没有 question_id（exercise_id/attempt_id），不能按 question_id 墓碑过滤
            mistakes = [
                m
                for m in mistakes
                if not (
                    _mistake_source(m) == "bank"
                    and str(m.get("question_id") or "") in _tomb_ids
                )
            ]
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
            bc_tombs = [
                str(t.get("object_id"))
                for t in (payload.get("tombstones") or [])
                if isinstance(t, dict) and t.get("kind") == "bank_course" and t.get("object_id")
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
            for chunk in _tomb_chunks(bc_tombs):
                ph = ",".join("?" * len(chunk))
                _unbind_banks_from_bank_courses([str(x) for x in chunk], now_str)
                cursor.execute(f"DELETE FROM bank_courses WHERE id IN ({ph})", chunk)
            # 课程/文档/导图/划线域真删（v0.5.8 全量体检 P1-3）：此前这些域只 upsert
            # 不删，删除语义传不到云端，云端 Web 视图与统计永久失真
            for chunk in _tomb_chunks(c_tombs):
                ph = ",".join("?" * len(chunk))
                course_doc_ids = [
                    str(r[0])
                    for r in cursor.execute(
                        f"SELECT id FROM documents WHERE course_id IN ({ph})", chunk
                    ).fetchall()
                ]
                cursor.execute(
                    f"DELETE FROM annotations WHERE document_id IN "
                    f"(SELECT id FROM documents WHERE course_id IN ({ph}))",
                    chunk,
                )
                # 章节删除（含课程整删）后解除题库挂靠：同步刷新 raw_json 与版本号，
                # 否则拉取仍从旧 raw_json 读到 document_id，列表与同步结果不一致
                _unbind_banks_from_documents(course_doc_ids, now_str)
                # 学习课程删除后解除题库课程的 linked_course_id
                _unbind_bank_courses_from_courses([str(x) for x in chunk], now_str)
                # 课程删除同时为下属文档补记墓碑：后续离线设备带旧 document_id 推送时
                # 能识别该章节已删除，不会重新挂靠
                for _di in range(0, len(course_doc_ids), 500):
                    _dch = course_doc_ids[_di : _di + 500]
                    _dph = ",".join("?" * len(_dch))
                    cursor.execute(
                        f"INSERT OR IGNORE INTO sync_tombstones (object_id, kind, deleted_at) "
                        f"SELECT id, 'document', ? FROM documents WHERE id IN ({_dph})",
                        [now_str] + _dch,
                    )
                cursor.execute(f"DELETE FROM documents WHERE course_id IN ({ph})", chunk)
                cursor.execute(f"DELETE FROM courses WHERE id IN ({ph})", chunk)
            for chunk in _tomb_chunks(d_tombs):
                ph = ",".join("?" * len(chunk))
                cursor.execute(f"DELETE FROM annotations WHERE document_id IN ({ph})", chunk)
                _unbind_banks_from_documents([str(x) for x in chunk], now_str)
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
                # issue 27：主键按来源区分；练习错题不应共享 None_None
                mid = _norm_mistake_id(m)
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
                        str(m.get("bank_id") or ""),
                        str(m.get("question_id") or ""),
                        m.get("wrong_count", 1),
                        m.get("last_attempt_at") or m.get("created_at") or now_str,
                        json.dumps({**m, "id": mid, "source": _mistake_source(m)}, ensure_ascii=False),
                    ),
                )
                counts["mistakes"] += 1

            # 同根因「只增不减」修正（v0.5.8 体检 P1）：本地 mistakes 清单是按当前
            # 作答状态全量重算的权威快照——按 bank 分组做「本包权威替换」，删掉该库内
            # 不在本包中的历史行，云端 web 错题视图不再永久虚高。
            # issue 27：按来源分桶（bank_id 或 exercise 来源），练习错题不参与题库替换。
            _mistake_keep: dict[str, set[str]] = {}
            for m in mistakes:
                mid_m = _norm_mistake_id(m)
                if not mid_m:
                    continue
                src_m = _mistake_source(m)
                if src_m == "bank" and m.get("bank_id"):
                    group_key = f"bank:{m['bank_id']}"
                elif src_m == "exercise":
                    group_key = "__exercise__"
                else:
                    continue
                _mistake_keep.setdefault(group_key, set()).add(mid_m)
            for group_key, keep_ids in _mistake_keep.items():
                if group_key.startswith("bank:"):
                    mbank_id = group_key[len("bank:"):]
                    cursor.execute("SELECT id FROM mistakes WHERE bank_id = ?", (mbank_id,))
                else:
                    cursor.execute(
                        "SELECT id FROM mistakes WHERE bank_id = '' OR bank_id IS NULL"
                    )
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

            # 8. Daily study time（issue 13 补齐往返）
            study_days = payload.get("study_days") or []
            for sd in study_days:
                if not isinstance(sd, dict):
                    continue
                day = str(sd.get("day") or "").strip()
                if not day:
                    continue
                try:
                    sec = max(0, int(sd.get("seconds") or 0))
                except (TypeError, ValueError):
                    continue
                incoming_sd_ts = str(sd.get("updated_at") or "")
                cursor.execute(
                    "SELECT seconds, updated_at FROM study_days WHERE day = ?", (day,)
                )
                srow = cursor.fetchone()
                if srow is not None:
                    existing_sd_ts = str(srow[1] or "")
                    if existing_sd_ts and (not incoming_sd_ts or incoming_sd_ts < existing_sd_ts):
                        counts["study_days_skipped_stale"] = (
                            counts.get("study_days_skipped_stale", 0) + 1
                        )
                        continue
                cursor.execute(
                    """
                    INSERT INTO study_days (day, seconds, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(day) DO UPDATE SET
                        seconds = excluded.seconds,
                        updated_at = excluded.updated_at
                    """,
                    (day, sec, incoming_sd_ts or now_str),
                )
                counts["study_days"] += 1

            # 8b. Learner Profile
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
            "unsupported_sync": _unsupported_sync_items(payload),
        }

    async def save_sync_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """异步批量保存同步数据。"""
        return await asyncio.to_thread(self.save_sync_payload_sync, payload)

    def _repair_bank_document_bindings_sync(self) -> None:
        """独立写事务修复历史 question_banks：以 document_id 列为权威同步 raw_json 并推进版本。

        必须在 pull 只读快照之前完成，禁止在读事务中升级写（WAL 下并发提交会抛
        SQLITE_BUSY_SNAPSHOT，busy_timeout 不适用）。
        """
        pull_now = _now_iso()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, name, source_file, question_count, ai_prompt, document_id, "
                "created_at, updated_at, raw_json FROM question_banks"
            )
            for r in cursor.fetchall():
                col_doc = str(r["document_id"] or "")
                b_dict = _parse_json_obj(r["raw_json"])
                if not b_dict:
                    b_dict = {
                        "id": r["id"],
                        "name": r["name"] or "未命名题库",
                        "source_file": r["source_file"] or "",
                        "question_count": int(r["question_count"] or 0),
                        "ai_prompt": r["ai_prompt"] or "",
                        "created_at": r["created_at"] or pull_now,
                    }
                prev_ts = max(
                    str(r["updated_at"] or ""),
                    str(b_dict.get("updated_at") or ""),
                )
                if b_dict.get("document_id") != col_doc:
                    new_ts = _bump_iso_version(prev_ts, pull_now)
                    b_dict["document_id"] = col_doc
                    b_dict["updated_at"] = new_ts
                    cursor.execute(
                        "UPDATE question_banks SET updated_at = ?, raw_json = ? WHERE id = ?",
                        (new_ts, json.dumps(b_dict, ensure_ascii=False), r["id"]),
                    )
                elif not b_dict.get("updated_at") and r["updated_at"]:
                    b_dict["updated_at"] = r["updated_at"]

    def get_sync_payload_sync(self) -> dict[str, Any]:
        """获取全量已存储的同步数据。"""
        # 历史挂靠修复放到独立写事务，避免在 pull 只读快照中升级写触发 BUSY_SNAPSHOT
        self._repair_bank_document_bindings_sync()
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

            # bank_courses
            cursor.execute(
                "SELECT id, name, description, linked_course_id, sort_order, created_at, updated_at, raw_json "
                "FROM bank_courses ORDER BY sort_order ASC, created_at DESC"
            )
            bank_courses_out = []
            pull_now = _now_iso()
            for r in cursor.fetchall():
                col_linked = str(r["linked_course_id"] or "")
                col_bc_sort = int(r["sort_order"] or 0)
                bc_dict = _parse_json_obj(r["raw_json"])
                if not bc_dict:
                    bc_dict = {
                        "id": r["id"],
                        "name": r["name"] or "未命名题库课程",
                        "description": r["description"] or "",
                        "created_at": r["created_at"] or pull_now,
                    }
                prev_bc_ts = max(
                    str(r["updated_at"] or ""),
                    str(bc_dict.get("updated_at") or ""),
                )
                bc_changed = False
                if bc_dict.get("linked_course_id") != col_linked:
                    bc_dict["linked_course_id"] = col_linked
                    bc_changed = True
                if int(bc_dict.get("sort_order") or 0) != col_bc_sort:
                    bc_dict["sort_order"] = col_bc_sort
                    bc_changed = True
                if bc_changed:
                    bc_dict["updated_at"] = _bump_iso_version(prev_bc_ts, pull_now)
                elif not bc_dict.get("updated_at") and r["updated_at"]:
                    bc_dict["updated_at"] = r["updated_at"]
                bank_courses_out.append(bc_dict)

            # banks（issue 20：回传云端版本号；raw_json 可能缺少 updated_at 列值）
            cursor.execute("SELECT id, name, source_file, question_count, ai_prompt, bank_course_id, chapter_order, sort_order, document_id, created_at, updated_at, raw_json FROM question_banks ORDER BY created_at DESC")
            banks = []
            for r in cursor.fetchall():
                col_doc = str(r["document_id"] or "")
                col_bc = str(r["bank_course_id"] or "")
                col_order = int(r["chapter_order"] or 0)
                col_sort = int(r["sort_order"] or 0)
                if r["raw_json"]:
                    try:
                        b_dict = json.loads(r["raw_json"])
                    except Exception:
                        b_dict = {}
                    if not isinstance(b_dict, dict):
                        b_dict = {}
                else:
                    b_dict = {}
                if not b_dict:
                    b_dict = {
                        "id": r["id"],
                        "name": r["name"] or "未命名题库",
                        "source_file": r["source_file"] or "",
                        "question_count": int(r["question_count"] or 0),
                        "ai_prompt": r["ai_prompt"] or "",
                        "created_at": r["created_at"] or pull_now,
                    }
                prev_ts = max(
                    str(r["updated_at"] or ""),
                    str(b_dict.get("updated_at") or ""),
                )
                changed_col = False
                if b_dict.get("document_id") != col_doc:
                    b_dict["document_id"] = col_doc
                    changed_col = True
                if b_dict.get("bank_course_id") != col_bc:
                    b_dict["bank_course_id"] = col_bc
                    changed_col = True
                if int(b_dict.get("chapter_order") or 0) != col_order:
                    b_dict["chapter_order"] = col_order
                    changed_col = True
                if int(b_dict.get("sort_order") or 0) != col_sort:
                    b_dict["sort_order"] = col_sort
                    changed_col = True
                if changed_col:
                    b_dict["updated_at"] = _bump_iso_version(prev_ts, pull_now)
                elif not b_dict.get("updated_at") and r["updated_at"]:
                    b_dict["updated_at"] = r["updated_at"]
                banks.append(b_dict)

            # bank_questions
            cursor.execute("SELECT id, bank_id, seq, qtype, title, options, answer, analysis, difficulty, images, knowledge_point_id, is_favorite, is_key, is_slain, created_at, raw_json FROM bank_questions ORDER BY seq ASC")
            bank_questions = []
            for r in cursor.fetchall():
                if r["raw_json"]:
                    q_dict = json.loads(r["raw_json"])
                else:
                    q_dict = _question_row_to_dict(r)
                bank_questions.append(q_dict)

            # bank_attempts（issue 7：回传附加 is_doubtful/updated_at 列值缺失时补全）
            cursor.execute("SELECT id, bank_id, question_id, user_answer, is_correct, is_doubtful, is_revoked, created_at, raw_json FROM bank_attempts ORDER BY created_at ASC")
            bank_attempts = []
            for r in cursor.fetchall():
                if r["raw_json"]:
                    a_dict = json.loads(r["raw_json"])
                else:
                    a_dict = {
                        "id": r["id"],
                        "bank_id": r["bank_id"],
                        "question_id": r["question_id"],
                        "content": r["user_answer"] or "",
                        "passed": bool(r["is_correct"]),
                        "is_doubtful": bool(r["is_doubtful"]),
                        "is_revoked": bool(r["is_revoked"]),
                        "created_at": r["created_at"] or "",
                    }
                if "is_revoked" not in a_dict:
                    a_dict["is_revoked"] = bool(r["is_revoked"])
                if a_dict.get("is_revoked") != bool(r["is_revoked"]):
                    a_dict["is_revoked"] = bool(r["is_revoked"])
                bank_attempts.append(a_dict)

            # mistakes
            cursor.execute("SELECT id, bank_id, question_id, wrong_count, last_attempt_at, raw_json FROM mistakes ORDER BY last_attempt_at DESC")
            mistakes = []
            for r in cursor.fetchall():
                if r["raw_json"]:
                    m_dict = json.loads(r["raw_json"])
                else:
                    m_dict = {
                        "id": r["id"],
                        "bank_id": r["bank_id"] or "",
                        "question_id": r["question_id"] or "",
                        "wrong_count": r["wrong_count"],
                        "last_attempt_at": r["last_attempt_at"] or "",
                    }
                if not m_dict.get("id"):
                    m_dict["id"] = r["id"]
                mistakes.append(m_dict)

            # mindmaps
            cursor.execute("SELECT id, title, topic, nodes, created_at, updated_at, raw_json FROM mindmaps ORDER BY created_at DESC")
            mindmaps = [_normalize_mindmap_detail(dict(r)) for r in cursor.fetchall()]

            # annotations（issue 12：回传桌面端完整批注字段；旧行 raw_json 缺失时按列补全）
            cursor.execute("SELECT id, document_id, color, note, anchor, status, created_at, updated_at, raw_json FROM annotations ORDER BY created_at ASC")
            annotations = []
            for r in cursor.fetchall():
                if r["raw_json"]:
                    ann_dict = json.loads(r["raw_json"])
                else:
                    anchor_obj = _parse_json_obj(r["anchor"])
                    ann_dict = {
                        "id": r["id"],
                        "document_id": r["document_id"],
                        "section_id": str(anchor_obj.get("section_id") or ""),
                        "exact": str(anchor_obj.get("exact") or ""),
                        "prefix": str(anchor_obj.get("prefix") or ""),
                        "suffix": str(anchor_obj.get("suffix") or ""),
                        "start_offset": int(anchor_obj.get("start_offset") or 0),
                        "end_offset": int(anchor_obj.get("end_offset") or 0),
                        "color": r["color"] or "yellow",
                        "note": r["note"] if r["note"] is not None else None,
                        "status": r["status"] or "active",
                        "created_at": r["created_at"] or "",
                        "updated_at": r["updated_at"] or "",
                    }
                if not ann_dict.get("updated_at"):
                    ann_dict["updated_at"] = r["updated_at"] or ""
                annotations.append(ann_dict)

            # study_days（issue 13）
            cursor.execute("SELECT day, seconds, updated_at FROM study_days ORDER BY day ASC")
            study_days = [
                {"day": r["day"], "seconds": int(r["seconds"] or 0), "updated_at": r["updated_at"] or ""}
                for r in cursor.fetchall()
            ]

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
            "bank_courses": bank_courses_out,
            "banks": banks,
            "question_banks": banks,
            "bank_questions": bank_questions,
            "bank_attempts": bank_attempts,
            "mistakes": mistakes,
            "mindmaps": mindmaps,
            "annotations": annotations,
            "study_days": study_days,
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

    def _chapter_info_map(self, conn: sqlite3.Connection, document_ids: list[str]) -> dict[str, dict[str, Any]]:
        """挂靠章节的展示信息：{document_id: {document_title, course_title, chapter_label}}。"""
        ids = [str(x) for x in document_ids if x]
        if not ids:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            ph = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT d.id AS document_id, d.title AS document_title, d.chapter_index AS chapter_index, "
                f"c.title AS course_title FROM documents d JOIN courses c ON d.course_id = c.id "
                f"WHERE d.id IN ({ph})",
                chunk,
            ).fetchall()
            for r in rows:
                out[str(r["document_id"])] = {
                    "document_title": r["document_title"] or "",
                    "course_title": r["course_title"] or "",
                    "chapter_label": f"第 {int(r['chapter_index'] or 0)} 章 · {r['document_title'] or ''}",
                }
        return out

    def list_chapter_options_sync(self) -> list[dict[str, Any]]:
        """可挂靠章节（Document → Course 联表，跳过 archived 课程），与桌面端同序。"""
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT d.id AS document_id, d.title AS document_title, d.chapter_index AS chapter_index,
                       c.id AS course_id, c.title AS course_title
                FROM documents d JOIN courses c ON d.course_id = c.id
                WHERE COALESCE(c.status, '') != 'archived'
                ORDER BY c.title, c.id, d.chapter_index, d.id
                """
            ).fetchall()
            return [
                {
                    "document_id": r["document_id"],
                    "document_title": r["document_title"] or "",
                    "chapter_index": int(r["chapter_index"] or 0),
                    "course_id": r["course_id"],
                    "course_title": r["course_title"] or "",
                }
                for r in rows
            ]

    async def list_chapter_options(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_chapter_options_sync)

    def _bank_course_name_map(
        self, conn: sqlite3.Connection, bc_ids: list[str]
    ) -> dict[str, str]:
        ids = list({str(x) for x in bc_ids if x})
        if not ids:
            return {}
        out: dict[str, str] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            ph = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT id, name FROM bank_courses WHERE id IN ({ph})", chunk
            ).fetchall():
                out[str(r["id"])] = r["name"] or ""
        return out

    def _linked_course_title_map(
        self, conn: sqlite3.Connection, course_ids: list[str]
    ) -> dict[str, str]:
        ids = list({str(x) for x in course_ids if x})
        if not ids:
            return {}
        out: dict[str, str] = {}
        for i in range(0, len(ids), 500):
            chunk = ids[i : i + 500]
            ph = ",".join("?" * len(chunk))
            for r in conn.execute(
                f"SELECT id, title FROM courses WHERE id IN ({ph})", chunk
            ).fetchall():
                out[str(r["id"])] = r["title"] or ""
        return out

    @staticmethod
    def _empty_bank_stats() -> dict[str, Any]:
        return {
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

    def list_linked_course_options_sync(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT id, title, status FROM courses "
                "WHERE COALESCE(status, '') != 'archived' ORDER BY title, id"
            ).fetchall()
            return [
                {
                    "course_id": str(r["id"]),
                    "course_title": r["title"] or "",
                    "status": r["status"] or "",
                }
                for r in rows
            ]

    async def list_linked_course_options(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_linked_course_options_sync)

    def _compute_multi_bank_stats_sync(self, bank_ids: list[str]) -> dict[str, Any]:
        ids = list({str(x) for x in bank_ids if x})
        if not ids:
            return self._empty_bank_stats()
        placeholders = ",".join("?" * len(ids))

        def _dedup_key(qtype: str, title: str, options: Any, answer: str) -> tuple:
            norm_title = " ".join((title or "").split())
            norm_opts: tuple = ()
            if qtype not in ("judge", "essay") and options:
                try:
                    raw_opts = json.loads(options) if isinstance(options, str) else options
                    if isinstance(raw_opts, list):
                        norm_opts = tuple(" ".join(str(o).split()) for o in raw_opts if str(o).strip())
                except Exception:
                    norm_opts = (" ".join(str(options).split()),)
            return (qtype, norm_title, norm_opts, " ".join((answer or "").split()))

        with self._get_connection() as conn:
            cur = conn.cursor()
            cur.execute(
                f"SELECT COUNT(*), COALESCE(SUM(is_correct), 0) FROM bank_attempts "
                f"WHERE bank_id IN ({placeholders}) AND is_revoked = 0",
                ids,
            )
            t_row = cur.fetchone()
            total_attempts = int((t_row[0] if t_row else 0) or 0)
            correct_attempts = int((t_row[1] if t_row else 0) or 0)

            cur.execute(
                f"SELECT question_id, is_correct, is_doubtful FROM ("
                f"  SELECT question_id, is_correct, is_doubtful,"
                f"         ROW_NUMBER() OVER (PARTITION BY question_id ORDER BY created_at DESC) AS rn"
                f"  FROM bank_attempts WHERE bank_id IN ({placeholders}) AND is_revoked = 0"
                f") WHERE rn = 1",
                ids,
            )
            latest = {str(r[0]): (int(r[1] or 0), int(r[2] or 0)) for r in cur.fetchall()}

            cur.execute(
                f"SELECT id, qtype, title, options, answer, is_favorite, is_key, is_slain "
                f"FROM bank_questions WHERE bank_id IN ({placeholders})",
                ids,
            )
            qs = cur.fetchall()

            cur.execute(
                f"SELECT question_id, is_correct, is_doubtful FROM bank_attempts "
                f"WHERE bank_id IN ({placeholders}) AND is_revoked = 0 "
                f"ORDER BY created_at DESC, id DESC",
                ids,
            )
            attempt_rows = [
                (str(r[0]), 1 if (int(r[1] or 0) and not int(r[2] or 0)) else 0)
                for r in cur.fetchall()
            ]
            thr_row = cur.execute(
                "SELECT value FROM server_meta WHERE key = ?",
                (self._BANK_MASTERY_THRESHOLD_KEY,),
            ).fetchone()
            threshold = self._coerce_mastery_threshold(thr_row[0] if thr_row else None)

        mastered_ids: set[str] = set()
        streak: dict[str, int] = {}
        broken: set[str] = set()
        for qid_a, ok_a in attempt_rows:
            if qid_a in mastered_ids or qid_a in broken:
                continue
            if ok_a:
                n = streak.get(qid_a, 0) + 1
                streak[qid_a] = n
                if n >= threshold:
                    mastered_ids.add(qid_a)
            else:
                broken.add(qid_a)

        by_type: dict[str, dict[str, int]] = {}
        fp_by_id: dict[str, tuple] = {}
        key_count = favorite_count = slain_count = 0
        wrong_count = correct_latest = 0
        for qid, qtype, title, options, answer, is_fav, is_key, is_slain in qs:
            sqid = str(qid)
            entry = by_type.setdefault(qtype, {"total": 0, "wrong": 0})
            entry["total"] += 1
            last = latest.get(sqid)
            if last:
                if last[0] == 0 or last[1] == 1:
                    wrong_count += 1
                    entry["wrong"] += 1
                else:
                    correct_latest += 1
            fp_by_id[sqid] = _dedup_key(qtype, title, options, answer)
            favorite_count += 1 if is_fav else 0
            key_count += 1 if is_key else 0
            slain_count += 1 if is_slain else 0

        question_count = len(qs)
        answered = len(latest)
        new_count = question_count
        if question_count and answered:
            answered_fp = {fp_by_id[qid] for qid in latest if qid in fp_by_id}
            new_count = len({k for k in fp_by_id.values() if k not in answered_fp})

        return {
            "question_count": question_count,
            "answered": answered,
            "new_count": new_count,
            "attempts": total_attempts,
            "correct": correct_latest,
            "accuracy": round(correct_attempts / total_attempts * 100, 1)
            if total_attempts
            else 0,
            "wrong_count": wrong_count,
            "by_type": by_type,
            "mastered_count": sum(1 for q in qs if str(q[0]) in mastered_ids),
            "key_count": key_count,
            "favorite_count": favorite_count,
            "slain_count": slain_count,
        }

    def list_banks_sync(
        self,
        document_id: Optional[str] = None,
        bank_course_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        doc_filter = (document_id or "").strip() if document_id is not None else None
        bc_filter = (bank_course_id or "").strip() if bank_course_id is not None else None
        with self._get_connection() as conn:
            cursor = conn.cursor()
            clauses: list[str] = []
            params: list[Any] = []
            if doc_filter is not None and doc_filter != "":
                clauses.append("document_id = ?")
                params.append(doc_filter)
            if bc_filter is not None:
                clauses.append("bank_course_id = ?")
                params.append(bc_filter)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cursor.execute(
                f"""
                SELECT id, name, source_file, question_count, ai_prompt, bank_course_id, chapter_order, sort_order, document_id, created_at, updated_at
                FROM question_banks {where_sql}
                ORDER BY chapter_order ASC, sort_order ASC, created_at DESC
                """,
                params,
            )
            rows = [dict(r) for r in cursor.fetchall()]
            chapter_map = self._chapter_info_map(conn, [r.get("document_id") or "" for r in rows])
            bc_name_map = self._bank_course_name_map(
                conn, [r.get("bank_course_id") or "" for r in rows]
            )
        for r in rows:
            r["document_id"] = str(r.get("document_id") or "")
            r["bank_course_id"] = str(r.get("bank_course_id") or "")
            r["bank_course_name"] = bc_name_map.get(r["bank_course_id"], "")
            r["chapter_order"] = int(r.get("chapter_order") or 0)
            r["sort_order"] = int(r.get("sort_order") or 0)
            info = chapter_map.get(r["document_id"], {})
            r["document_title"] = info.get("document_title", "")
            r["course_title"] = info.get("course_title", "")
            r["chapter_label"] = info.get("chapter_label", "")
        stats_map = self._compute_bank_stats_sync([r["id"] for r in rows])
        for r in rows:
            r["stats"] = stats_map.get(r["id"]) or self._empty_bank_stats()
        return rows

    async def list_banks(
        self,
        document_id: Optional[str] = None,
        bank_course_id: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_banks_sync, document_id, bank_course_id)

    def get_bank_sync(self, bank_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM question_banks WHERE id = ?", (bank_id,))
            row = cursor.fetchone()
            if not row:
                return None
            d = dict(row)
            d["document_id"] = str(d.get("document_id") or "")
            d["bank_course_id"] = str(d.get("bank_course_id") or "")
            d["chapter_order"] = int(d.get("chapter_order") or 0)
            d["sort_order"] = int(d.get("sort_order") or 0)
            d["bank_course_name"] = self._bank_course_name_map(
                conn, [d["bank_course_id"]]
            ).get(d["bank_course_id"], "")
            info = self._chapter_info_map(conn, [d["document_id"]]).get(d["document_id"], {})
            d["document_title"] = info.get("document_title", "")
            d["course_title"] = info.get("course_title", "")
            d["chapter_label"] = info.get("chapter_label", "")
        stats_map = self._compute_bank_stats_sync([bank_id])
        d["stats"] = stats_map.get(bank_id) or self._empty_bank_stats()
        return d

    def _hydrate_bank_course_sync(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> dict[str, Any]:
        cid = str(row["id"])
        linked_id = str(row["linked_course_id"] or "")
        linked_title = self._linked_course_title_map(conn, [linked_id]).get(linked_id, "")
        ch_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, name, source_file, question_count, ai_prompt, bank_course_id, "
                "chapter_order, sort_order, document_id, created_at, updated_at "
                "FROM question_banks WHERE bank_course_id = ? "
                "ORDER BY chapter_order ASC, created_at ASC",
                (cid,),
            ).fetchall()
        ]
        ch_ids = [r["id"] for r in ch_rows]
        ch_stats = self._compute_bank_stats_sync(ch_ids)
        doc_map = self._chapter_info_map(conn, [r.get("document_id") or "" for r in ch_rows])
        chapters = []
        for r in ch_rows:
            doc_id = str(r.get("document_id") or "")
            info = doc_map.get(doc_id, {})
            chapters.append(
                {
                    "id": r["id"],
                    "name": r["name"] or "",
                    "source_file": r["source_file"] or "",
                    "question_count": int(r["question_count"] or 0),
                    "ai_prompt": r["ai_prompt"] or "",
                    "created_at": r["created_at"] or "",
                    "bank_course_id": cid,
                    "bank_course_name": row["name"] or "",
                    "chapter_order": int(r["chapter_order"] or 0),
                    "sort_order": int(r["sort_order"] or 0),
                    "document_id": doc_id,
                    "document_title": info.get("document_title", ""),
                    "course_title": info.get("course_title", ""),
                    "chapter_label": info.get("chapter_label", ""),
                    "stats": ch_stats.get(r["id"]) or self._empty_bank_stats(),
                }
            )
        return {
            "id": cid,
            "name": row["name"] or "",
            "description": row["description"] or "",
            "linked_course_id": linked_id,
            "linked_course_title": linked_title,
            "sort_order": int(row["sort_order"] or 0),
            "chapter_count": len(chapters),
            "created_at": row["created_at"] or "",
            "updated_at": row["updated_at"] or "",
            "stats": self._compute_multi_bank_stats_sync(ch_ids),
            "chapters": chapters,
        }

    def list_bank_courses_sync(
        self, linked_course_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            if linked_course_id is not None:
                rows = conn.execute(
                    "SELECT * FROM bank_courses WHERE linked_course_id = ? ORDER BY sort_order ASC, created_at DESC",
                    (linked_course_id.strip(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM bank_courses ORDER BY sort_order ASC, created_at DESC"
                ).fetchall()
            return [self._hydrate_bank_course_sync(conn, r) for r in rows]

    async def list_bank_courses(
        self, linked_course_id: Optional[str] = None
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_bank_courses_sync, linked_course_id)

    def get_bank_course_sync(self, course_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT * FROM bank_courses WHERE id = ?", (course_id,)
            ).fetchone()
            if not row:
                return None
            return self._hydrate_bank_course_sync(conn, row)

    async def get_bank_course(self, course_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_bank_course_sync, course_id)

    def create_bank_course_sync(
        self,
        name: str,
        description: str = "",
        linked_course_id: str = "",
        course_id: Optional[str] = None,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()[:200]
        if not clean_name:
            raise ValueError("题库课程名称不能为空")
        cid = (course_id or uuid.uuid4().hex).strip()[:32]
        clean_desc = (description or "").strip()[:1000]
        clean_linked = (linked_course_id or "").strip()[:32]
        now_str = _now_iso()
        with self._get_connection() as conn:
            if clean_linked:
                if conn.execute(
                    "SELECT 1 FROM sync_tombstones WHERE object_id = ? AND kind = 'course'",
                    (clean_linked,),
                ).fetchone():
                    raise ValueError("关联的学习课程已删除")
            raw_bc = {
                "id": cid,
                "name": clean_name,
                "description": clean_desc,
                "linked_course_id": clean_linked,
                "sort_order": 0,
                "created_at": now_str,
                "updated_at": now_str,
            }
            conn.execute(
                "INSERT INTO bank_courses (id, name, description, linked_course_id, created_at, updated_at, raw_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (cid, clean_name, clean_desc, clean_linked, now_str, now_str, json.dumps(raw_bc, ensure_ascii=False)),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM bank_courses WHERE id = ?", (cid,)).fetchone()
            return self._hydrate_bank_course_sync(conn, row)

    async def create_bank_course(
        self,
        name: str,
        description: str = "",
        linked_course_id: str = "",
        course_id: Optional[str] = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.create_bank_course_sync, name, description, linked_course_id, course_id
        )

    def update_bank_course_sync(
        self,
        course_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        linked_course_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM bank_courses WHERE id = ?", (course_id,)
            ).fetchone()
            if not row:
                conn.rollback()
                return None
            raw_bc = _parse_json_obj(row["raw_json"])
            prev_ts = str(row["updated_at"] or raw_bc.get("updated_at") or "")
            new_ts = _bump_iso_version(prev_ts, _now_iso())
            new_name = row["name"]
            new_desc = row["description"] or ""
            new_linked = row["linked_course_id"] or ""
            if name is not None:
                cand = str(name).strip()[:200]
                if not cand:
                    conn.rollback()
                    raise ValueError("题库课程名称不能为空")
                new_name = cand
            if description is not None:
                new_desc = str(description).strip()[:1000]
            if linked_course_id is not None:
                cand_linked = str(linked_course_id).strip()[:32]
                if cand_linked and conn.execute(
                    "SELECT 1 FROM sync_tombstones WHERE object_id = ? AND kind = 'course'",
                    (cand_linked,),
                ).fetchone():
                    conn.rollback()
                    raise ValueError("关联的学习课程已删除")
                new_linked = cand_linked
            raw_bc.update(
                {
                    "id": course_id,
                    "name": new_name,
                    "description": new_desc,
                    "linked_course_id": new_linked,
                    "updated_at": new_ts,
                }
            )
            conn.execute(
                "UPDATE bank_courses SET name = ?, description = ?, linked_course_id = ?, updated_at = ?, raw_json = ? WHERE id = ?",
                (new_name, new_desc, new_linked, new_ts, json.dumps(raw_bc, ensure_ascii=False), course_id),
            )
            conn.commit()
            updated = conn.execute("SELECT * FROM bank_courses WHERE id = ?", (course_id,)).fetchone()
            return self._hydrate_bank_course_sync(conn, updated)

    async def update_bank_course(
        self,
        course_id: str,
        name: Optional[str] = None,
        description: Optional[str] = None,
        linked_course_id: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(
            self.update_bank_course_sync, course_id, name, description, linked_course_id
        )

    def delete_bank_course_sync(self, course_id: str, delete_banks: bool = False) -> bool:
        now_str = _now_iso()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT id FROM bank_courses WHERE id = ?", (course_id,)
            ).fetchone()
            if not row:
                conn.rollback()
                return False
            child_rows = conn.execute(
                "SELECT * FROM question_banks WHERE bank_course_id = ?", (course_id,)
            ).fetchall()
            if delete_banks:
                child_ids = [str(r["id"]) for r in child_rows]
                for i in range(0, len(child_ids), 500):
                    ch = child_ids[i : i + 500]
                    ph = ",".join("?" * len(ch))
                    qids = [
                        str(q[0])
                        for q in conn.execute(
                            f"SELECT id FROM bank_questions WHERE bank_id IN ({ph})", ch
                        ).fetchall()
                    ]
                    for j in range(0, len(qids), 500):
                        qch = qids[j : j + 500]
                        conn.executemany(
                            "INSERT INTO sync_tombstones (object_id, kind, deleted_at) VALUES (?, 'bank_question', ?) "
                            "ON CONFLICT(object_id) DO NOTHING",
                            [(qid, now_str) for qid in qch],
                        )
                    conn.executemany(
                        "INSERT INTO sync_tombstones (object_id, kind, deleted_at) VALUES (?, 'bank', ?) "
                        "ON CONFLICT(object_id) DO NOTHING",
                        [(bid, now_str) for bid in ch],
                    )
                    conn.execute(f"DELETE FROM bank_attempts WHERE bank_id IN ({ph})", ch)
                    conn.execute(f"DELETE FROM bank_questions WHERE bank_id IN ({ph})", ch)
                    conn.execute(f"DELETE FROM mistakes WHERE bank_id IN ({ph})", ch)
                    conn.execute(f"DELETE FROM question_banks WHERE id IN ({ph})", ch)
            else:
                for crow in child_rows:
                    raw_b = _parse_json_obj(crow["raw_json"])
                    new_ts = _bump_iso_version(
                        max(str(crow["updated_at"] or ""), str(raw_b.get("updated_at") or "")),
                        now_str,
                    )
                    raw_b["bank_course_id"] = ""
                    raw_b["chapter_order"] = 0
                    raw_b["sort_order"] = 0
                    raw_b["updated_at"] = new_ts
                    conn.execute(
                        "UPDATE question_banks SET bank_course_id = '', chapter_order = 0, sort_order = 0, updated_at = ?, raw_json = ? WHERE id = ?",
                        (new_ts, json.dumps(raw_b, ensure_ascii=False), crow["id"]),
                    )
            conn.execute(
                "INSERT INTO sync_tombstones (object_id, kind, deleted_at) VALUES (?, 'bank_course', ?) "
                "ON CONFLICT(object_id) DO NOTHING",
                (course_id, now_str),
            )
            conn.execute("DELETE FROM bank_courses WHERE id = ?", (course_id,))
            conn.commit()
            return True

    async def delete_bank_course(self, course_id: str, delete_banks: bool = False) -> bool:
        return await asyncio.to_thread(self.delete_bank_course_sync, course_id, delete_banks)

    def reorder_bank_course_chapters_sync(
        self, course_id: str, bank_ids: list[str]
    ) -> Optional[dict[str, Any]]:
        now_str = _now_iso()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            c_row = conn.execute(
                "SELECT * FROM bank_courses WHERE id = ?", (course_id,)
            ).fetchone()
            if not c_row:
                conn.rollback()
                return None
            rows = conn.execute(
                "SELECT * FROM question_banks WHERE bank_course_id = ? "
                "ORDER BY chapter_order ASC, created_at ASC",
                (course_id,),
            ).fetchall()
            by_id = {str(r["id"]): r for r in rows}
            seen: set[str] = set()
            ordered = []
            for bid in bank_ids:
                s = str(bid or "").strip()
                if s in by_id and s not in seen:
                    seen.add(s)
                    ordered.append(by_id[s])
            for r in rows:
                if str(r["id"]) not in seen:
                    ordered.append(r)
            for idx, r in enumerate(ordered, start=1):
                if int(r["chapter_order"] or 0) == idx:
                    continue
                raw_b = _parse_json_obj(r["raw_json"])
                new_ts = _bump_iso_version(
                    max(str(r["updated_at"] or ""), str(raw_b.get("updated_at") or "")),
                    now_str,
                )
                raw_b["chapter_order"] = idx
                raw_b["updated_at"] = new_ts
                conn.execute(
                    "UPDATE question_banks SET chapter_order = ?, updated_at = ?, raw_json = ? WHERE id = ?",
                    (idx, new_ts, json.dumps(raw_b, ensure_ascii=False), r["id"]),
                )
            conn.commit()
            return self._hydrate_bank_course_sync(conn, c_row)

    async def reorder_bank_course_chapters(
        self, course_id: str, bank_ids: list[str]
    ) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(
            self.reorder_bank_course_chapters_sync, course_id, bank_ids
        )

    def reorder_bank_list_sync(
        self,
        items: list[dict[str, Any]],
        course_chapters: Optional[dict[str, list[str]]] = None,
    ) -> dict[str, Any]:
        """批量重排顶层题库列表（课程与未归入课程的题库混排）及课内章节顺序。"""
        now_str = _now_iso()
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            course_rows = conn.execute("SELECT * FROM bank_courses").fetchall()
            bank_rows = conn.execute("SELECT * FROM question_banks").fetchall()
            course_by_id = {str(r["id"]): r for r in course_rows}
            standalone_rows = [
                r
                for r in bank_rows
                if not str(r["bank_course_id"] or "")
                or str(r["bank_course_id"] or "") not in course_by_id
            ]

            if items:
                top_map: dict[tuple[str, str], tuple[str, sqlite3.Row]] = {
                    ("course", str(r["id"])): ("bank_courses", r) for r in course_rows
                }
                for r in standalone_rows:
                    top_map[("bank", str(r["id"]))] = ("question_banks", r)

                seen_top: set[tuple[str, str]] = set()
                ordered_top: list[tuple[str, sqlite3.Row]] = []
                for it in items:
                    kind = str(it.get("kind") or "").strip()
                    oid = str(it.get("id") or "").strip()
                    key = (kind, oid)
                    if key in top_map and key not in seen_top:
                        seen_top.add(key)
                        ordered_top.append(top_map[key])

                remaining = [v for k, v in top_map.items() if k not in seen_top]
                remaining.sort(key=lambda pair: str(pair[1]["created_at"] or ""), reverse=True)
                remaining.sort(key=lambda pair: int(pair[1]["sort_order"] or 0))
                ordered_top.extend(remaining)

                for idx, (tbl, r) in enumerate(ordered_top, start=1):
                    if int(r["sort_order"] or 0) == idx:
                        continue
                    raw_d = _parse_json_obj(r["raw_json"])
                    new_ts = _bump_iso_version(
                        max(str(r["updated_at"] or ""), str(raw_d.get("updated_at") or "")),
                        now_str,
                    )
                    raw_d["sort_order"] = idx
                    raw_d["updated_at"] = new_ts
                    conn.execute(
                        f"UPDATE {tbl} SET sort_order = ?, updated_at = ?, raw_json = ? WHERE id = ?",
                        (idx, new_ts, json.dumps(raw_d, ensure_ascii=False), r["id"]),
                    )

            if course_chapters:
                for cid, bank_ids in course_chapters.items():
                    if cid not in course_by_id or not isinstance(bank_ids, list):
                        continue
                    ch_rows = [
                        r for r in bank_rows if str(r["bank_course_id"] or "") == cid
                    ]
                    ch_rows.sort(
                        key=lambda r: (int(r["chapter_order"] or 0), str(r["created_at"] or ""))
                    )
                    by_id = {str(r["id"]): r for r in ch_rows}
                    seen_ch: set[str] = set()
                    ordered_ch = []
                    for bid in bank_ids:
                        s = str(bid or "").strip()
                        if s in by_id and s not in seen_ch:
                            seen_ch.add(s)
                            ordered_ch.append(by_id[s])
                    for r in ch_rows:
                        if str(r["id"]) not in seen_ch:
                            ordered_ch.append(r)
                    for idx, r in enumerate(ordered_ch, start=1):
                        if int(r["chapter_order"] or 0) == idx:
                            continue
                        raw_b = _parse_json_obj(r["raw_json"])
                        new_ts = _bump_iso_version(
                            max(str(r["updated_at"] or ""), str(raw_b.get("updated_at") or "")),
                            now_str,
                        )
                        raw_b["chapter_order"] = idx
                        raw_b["updated_at"] = new_ts
                        conn.execute(
                            "UPDATE question_banks SET chapter_order = ?, updated_at = ?, raw_json = ? WHERE id = ?",
                            (idx, new_ts, json.dumps(raw_b, ensure_ascii=False), r["id"]),
                        )

            conn.commit()
            return {"ok": True}

    async def reorder_bank_list(
        self,
        items: list[dict[str, Any]],
        course_chapters: Optional[dict[str, list[str]]] = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.reorder_bank_list_sync, items, course_chapters
        )

    def get_bank_course_stats_sync(self, course_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            if not conn.execute(
                "SELECT 1 FROM bank_courses WHERE id = ?", (course_id,)
            ).fetchone():
                return None
            ids = [
                str(r[0])
                for r in conn.execute(
                    "SELECT id FROM question_banks WHERE bank_course_id = ?", (course_id,)
                ).fetchall()
            ]
        return self._compute_multi_bank_stats_sync(ids)

    async def get_bank_course_stats(self, course_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_bank_course_stats_sync, course_id)

    def get_bank_course_images_sync(
        self, course_id: str, question_ids: list[str]
    ) -> dict[str, list[str]]:
        if not question_ids:
            return {}
        with self._get_connection() as conn:
            b_ids = [
                str(r[0])
                for r in conn.execute(
                    "SELECT id FROM question_banks WHERE bank_course_id = ?", (course_id,)
                ).fetchall()
            ]
            if not b_ids:
                return {}
            b_ph = ",".join("?" * len(b_ids))
            q_ph = ",".join("?" * len(question_ids))
            rows = conn.execute(
                f"SELECT id, images FROM bank_questions WHERE bank_id IN ({b_ph}) AND id IN ({q_ph})",
                [*b_ids, *question_ids],
            )
            return {qid: _sanitize_images_update(_images_to_list(raw)) for qid, raw in rows}

    async def get_bank_course_images(
        self, course_id: str, question_ids: list[str]
    ) -> dict[str, list[str]]:
        return await asyncio.to_thread(
            self.get_bank_course_images_sync, course_id, question_ids
        )

    def draw_bank_course_round_sync(
        self,
        course_id: str,
        mode: str,
        size: int,
        bank_ids: Optional[list[str]] = None,
    ) -> tuple[list[dict[str, Any]], int, Optional[dict[str, Any]]]:
        with self._get_connection() as conn:
            c_row = conn.execute(
                "SELECT * FROM bank_courses WHERE id = ?", (course_id,)
            ).fetchone()
            if not c_row:
                return [], 0, None
            ch_rows = conn.execute(
                "SELECT id, name FROM question_banks WHERE bank_course_id = ? "
                "ORDER BY chapter_order ASC, created_at ASC",
                (course_id,),
            ).fetchall()
            course_meta = {"id": course_id, "name": c_row["name"] or ""}
            if not ch_rows:
                return [], 0, course_meta
            name_map = {str(r["id"]): (r["name"] or "") for r in ch_rows}
            all_ids = [str(r["id"]) for r in ch_rows]
            if bank_ids:
                allowed = set(all_ids)
                want = set(str(x) for x in bank_ids if x)
                selected_ids = [bid for bid in all_ids if bid in want and bid in allowed]
                if not selected_ids:
                    return [], 0, course_meta
            else:
                selected_ids = all_ids
            order_map = {bid: i for i, bid in enumerate(selected_ids)}
            ph = ",".join("?" * len(selected_ids))
            raw_rows = conn.execute(
                f"SELECT id, bank_id, seq, qtype, title, options, answer, analysis, difficulty, "
                f"images, knowledge_point_id, is_favorite, is_key, is_slain, created_at, raw_json "
                f"FROM bank_questions WHERE bank_id IN ({ph}) ORDER BY seq ASC",
                selected_ids,
            ).fetchall()
            all_questions = []
            for r in raw_rows:
                d = dict(r)
                if d.get("raw_json"):
                    try:
                        raw_d = json.loads(d["raw_json"])
                        for k in ("answer_raw", "explanation", "ai_explanation"):
                            if k in raw_d and not d.get(k):
                                d[k] = raw_d[k]
                        for k in ("is_favorite", "is_key", "is_slain"):
                            if k in raw_d:
                                d[k] = bool(raw_d[k])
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
            all_questions.sort(key=lambda q: (order_map.get(str(q["bank_id"]), 999999), int(q.get("seq") or 0)))

            cur = conn.cursor()
            cur.execute(
                f"SELECT question_id, is_correct, is_doubtful, created_at FROM ("
                f"  SELECT question_id, is_correct, is_doubtful, created_at,"
                f"         ROW_NUMBER() OVER (PARTITION BY question_id ORDER BY created_at DESC) AS rn"
                f"  FROM bank_attempts WHERE bank_id IN ({ph}) AND is_revoked = 0"
                f") WHERE rn = 1",
                selected_ids,
            )
            latest = {str(r[0]): (int(r[1] or 0), int(r[2] or 0), r[3]) for r in cur.fetchall()}

        def _dedup_key(q: dict) -> tuple:
            norm_title = " ".join((q.get("title") or "").split())
            norm_opts = ()
            if q.get("qtype") not in ("judge", "essay") and q.get("options"):
                norm_opts = tuple(" ".join(str(o).split()) for o in q["options"] if str(o).strip())
            return (q.get("qtype"), norm_title, norm_opts, " ".join((q.get("answer") or "").split()))

        if mode == "wrong":
            candidates = [
                q for q in all_questions
                if latest.get(q["id"]) and (latest[q["id"]][0] == 0 or latest[q["id"]][1] == 1)
            ]
        elif mode == "essay":
            candidates = [q for q in all_questions if q.get("qtype") == "essay"]
        elif mode == "today_wrong":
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

        seen = set()
        unique_candidates = []
        for q in candidates:
            k = _dedup_key(q)
            if k not in seen:
                seen.add(k)
                unique_candidates.append(q)

        pool_size = len(unique_candidates)
        if not unique_candidates:
            return [], 0, course_meta
        if size and pool_size > size:
            picked = random.sample(unique_candidates, size)
        else:
            picked = list(unique_candidates)
            random.shuffle(picked)

        is_recite = mode == "recite"
        outs = []
        for q in picked:
            is_passed = bool(latest.get(q["id"]) and latest[q["id"]][0] == 1)
            item = {
                "id": q["id"],
                "seq": q.get("seq", 0),
                "qtype": q.get("qtype", "single"),
                "title": q.get("title", ""),
                "options": q.get("options", []),
                "difficulty": q.get("difficulty", ""),
                "images": q.get("images", []),
                "knowledge_point_id": q.get("knowledge_point_id", ""),
                "is_favorite": bool(q.get("is_favorite", False)),
                "is_key": bool(q.get("is_key", False)),
                "is_slain": bool(q.get("is_slain", False)),
                "ai_explanation": (q.get("ai_explanation") or "") if is_passed else "",
                "bank_id": str(q.get("bank_id") or ""),
                "bank_name": name_map.get(str(q.get("bank_id") or ""), ""),
            }
            if is_recite:
                item["answer"] = q.get("answer") or ""
                item["answer_raw"] = q.get("answer_raw") or ""
                item["explanation"] = q.get("explanation") or ""
            outs.append(item)
        return outs, pool_size, course_meta

    async def draw_bank_course_round(
        self,
        course_id: str,
        mode: str,
        size: int,
        bank_ids: Optional[list[str]] = None,
    ) -> tuple[list[dict[str, Any]], int, Optional[dict[str, Any]]]:
        return await asyncio.to_thread(
            self.draw_bank_course_round_sync, course_id, mode, size, bank_ids
        )

    def get_bank_course_wrong_questions_sync(
        self, course_id: str, group: Optional[str] = None
    ) -> list[dict[str, Any]]:
        norm_group = (group or "unmastered").strip().lower()
        with self._get_connection() as conn:
            ch_rows = conn.execute(
                "SELECT id, name FROM question_banks WHERE bank_course_id = ? "
                "ORDER BY chapter_order ASC, created_at ASC",
                (course_id,),
            ).fetchall()
            if not ch_rows:
                return []
            bank_ids = [str(r["id"]) for r in ch_rows]
            name_map = {str(r["id"]): (r["name"] or "") for r in ch_rows}
        out: list[dict[str, Any]] = []
        for bid in bank_ids:
            items = self.get_bank_wrong_questions_sync(bid, group=norm_group)
            for it in items:
                it["bank_id"] = bid
                it["bank_name"] = name_map.get(bid, "")
                out.append(it)
        return out

    async def get_bank_course_wrong_questions(
        self, course_id: str, group: Optional[str] = None
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self.get_bank_course_wrong_questions_sync, course_id, group
        )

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
            return _question_row_to_dict(row)

    async def get_question_by_id(self, question_id: str) -> Optional[dict[str, Any]]:
        return await asyncio.to_thread(self.get_question_by_id_sync, question_id)

    def count_bank_wrong_questions_sync(self) -> int:
        """全部题库错题总数：与错题池同口径（每题最近一次作答未过或存疑）。

        issue 22：只有「该题库确实没有任何未作废作答流水」时才兼容旧 mistakes 表；
        最新作答已答对（错题清零）后仍以 bank_attempts 为准，绝不回退历史 mistakes。
        """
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
            # 仅统计「完全没有作答流水（含已撤回）」的题库的旧 mistakes 行（题库有流水则不用旧表）
            cursor.execute(
                """
                SELECT COUNT(*) FROM mistakes m
                JOIN bank_questions q ON q.id = m.question_id
                WHERE m.question_id != ''
                  AND NOT EXISTS (
                      SELECT 1 FROM bank_attempts a
                      WHERE a.bank_id = q.bank_id
                  )
                """
            )
            legacy_row = cursor.fetchone()
            if legacy_row and legacy_row[0]:
                count += int(legacy_row[0])
            return count

    async def count_bank_wrong_questions(self) -> int:
        return await asyncio.to_thread(self.count_bank_wrong_questions_sync)

    def get_bank_wrong_questions_sync(self, bank_id: str, group: Optional[str] = None) -> list[dict[str, Any]]:
        """云端错题池：与桌面端同口径——每题最近一次作答「未通过或存疑」才算错题（v0.5.1 体检 P1）。

        支持按 group 过滤：all / unmastered / mastered / key / favorite / slain。
        兼容回退：若该题库尚无 bank_attempts 作答流水，回退读取历史 mistakes 记录。
        """
        norm_group = (group or "").strip().lower()
        mastered_ids: set[str] = set()
        if norm_group in ("mastered", "unmastered"):
            with self._get_connection() as conn:
                cur = conn.cursor()
                cur.execute(
                    "SELECT value FROM server_meta WHERE key = ?",
                    (self._BANK_MASTERY_THRESHOLD_KEY,),
                )
                thr_row = cur.fetchone()
                threshold = self._coerce_mastery_threshold(thr_row[0] if thr_row else None)
                cur.execute(
                    "SELECT question_id, is_correct, is_doubtful FROM bank_attempts "
                    "WHERE bank_id = ? AND is_revoked = 0 ORDER BY created_at DESC, id DESC",
                    (bank_id,),
                )
                streak: dict[str, int] = {}
                broken: set[str] = set()
                for qid_a, ok_a, doubtful_a in cur.fetchall():
                    if qid_a in mastered_ids or qid_a in broken:
                        continue
                    if int(ok_a or 0) and not int(doubtful_a or 0):
                        n = streak.get(qid_a, 0) + 1
                        streak[qid_a] = n
                        if n >= threshold:
                            mastered_ids.add(qid_a)
                    else:
                        broken.add(qid_a)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            if norm_group in ("key", "favorite", "slain", "mastered"):
                # 标记/已掌握分组从全题库读取（可能含已答对的收藏/重点题）
                cursor.execute(
                    """
                    SELECT q.*,
                           COALESCE(s.wrong_count, 0) AS wrong_count,
                           COALESCE(s.last_attempt_at, q.created_at) AS last_attempt_at
                    FROM bank_questions q
                    LEFT JOIN (
                        SELECT question_id,
                               SUM(CASE WHEN is_correct = 0 THEN 1 ELSE 0 END) AS wrong_count,
                               MAX(created_at) AS last_attempt_at
                        FROM bank_attempts
                        WHERE bank_id = ? AND is_revoked = 0
                        GROUP BY question_id
                    ) s ON s.question_id = q.id
                    WHERE q.bank_id = ?
                    ORDER BY last_attempt_at DESC
                    """,
                    (bank_id, bank_id),
                )
                rows = cursor.fetchall()
            else:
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
                    # issue 22 兼容回退：仅当该题库在 bank_attempts 中没有任何行（含已撤回）
                    # 时才读旧表；有流水但全被撤回时按 bank_attempts 口径结果（空/清零）。
                    cursor.execute(
                        "SELECT 1 FROM bank_attempts WHERE bank_id = ? LIMIT 1",
                        (bank_id,),
                    )
                    has_attempts = cursor.fetchone() is not None
                    if not has_attempts:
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
                else:
                    for k in ("is_favorite", "is_key", "is_slain"):
                        d[k] = bool(d.get(k, False))
                d["knowledge_point_id"] = str(d.get("knowledge_point_id") or "")
                d["images"] = _images_to_list(d.get("images"))
                if not d.get("explanation") and d.get("analysis"):
                    d["explanation"] = d["analysis"]
                try:
                    d["options"] = json.loads(d["options"])
                except Exception:
                    pass
                qid = str(d.get("id") or "")
                if norm_group == "key" and not d.get("is_key"):
                    continue
                if norm_group == "favorite" and not d.get("is_favorite"):
                    continue
                if norm_group == "slain" and not d.get("is_slain"):
                    continue
                if norm_group == "mastered" and qid not in mastered_ids:
                    continue
                if norm_group == "unmastered" and qid in mastered_ids:
                    continue
                res.append(d)
            return res

    async def get_bank_wrong_questions(self, bank_id: str, group: Optional[str] = None) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.get_bank_wrong_questions_sync, bank_id, group)

    def list_mindmaps_sync(self) -> list[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, title, topic, nodes, created_at, updated_at, raw_json FROM mindmaps ORDER BY created_at DESC")
            out = []
            for r in cursor.fetchall():
                row = dict(r)
                detail = _normalize_mindmap_detail(row)
                out.append({
                    "id": detail["id"],
                    "title": detail["title"],
                    "topic": detail["topic"],
                    "node_count": detail["node_count"],
                    "source": detail["source"],
                    "course_id": detail["course_id"],
                    "created_at": detail["created_at"],
                    "updated_at": detail["updated_at"],
                })
            return out

    async def list_mindmaps(self) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_mindmaps_sync)

    def get_mindmap_sync(self, mindmap_id: str) -> Optional[dict[str, Any]]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM mindmaps WHERE id = ?", (mindmap_id,))
            row = cursor.fetchone()
            if not row:
                return None
            # issue 08：统一为 MindMapDetail（root/settings 优先 raw_json，兼容旧 nodes）
            return _normalize_mindmap_detail(dict(row))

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
            if q.get("qtype") not in ("judge", "essay") and q.get("options"):
                norm_opts = tuple(" ".join(str(o).split()) for o in q["options"] if str(o).strip())
            return (q.get("qtype"), norm_title, norm_opts, " ".join((q.get("answer") or "").split()))

        if mode == "wrong":
            candidates = [
                q for q in all_questions
                if latest.get(q["id"]) and (latest[q["id"]][0] == 0 or latest[q["id"]][1] == 1)
            ]
        elif mode == "essay":
            candidates = [q for q in all_questions if q.get("qtype") == "essay"]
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

    def get_bank_images_sync(self, bank_id: str, question_ids: list[str]) -> dict[str, list[str]]:
        if not question_ids:
            return {}
        placeholders = ",".join("?" * len(question_ids))
        with self._get_connection() as conn:
            rows = conn.execute(
                f"SELECT id, images FROM bank_questions WHERE bank_id = ? AND id IN ({placeholders})",
                [bank_id, *question_ids],
            )
            return {qid: _sanitize_images_update(_images_to_list(raw)) for qid, raw in rows}

    async def get_bank_images(self, bank_id: str, question_ids: list[str]) -> dict[str, list[str]]:
        return await asyncio.to_thread(self.get_bank_images_sync, bank_id, question_ids)

    async def draw_bank_round(
        self, bank_id: str, mode: str, size: int
    ) -> tuple[list[dict[str, Any]], int, Optional[dict[str, Any]]]:
        return await asyncio.to_thread(self.draw_bank_round_sync, bank_id, mode, size)

    def submit_bank_attempt_sync(
        self,
        question_id: str,
        content: list[str],
        is_doubtful: bool = False,
        attempt_id: Optional[str] = None,
        passed: Optional[bool] = None,
        created_at: Optional[str] = None,
        force_local_result: bool = False,
        self_passed: Optional[bool] = None,
    ) -> dict[str, Any]:
        """云端服务端独立判题与作答落库（issue 07：可携带统一 attempt_id / 本地权威结果）。"""
        # 先轻量定位 bank_id 以取锁（v0.5.8 体检 P2）：云端 bank 写路径此前无锁
        with self._get_connection() as conn:
            bid_row = conn.execute(
                "SELECT bank_id FROM bank_questions WHERE id = ?", (question_id,)
            ).fetchone()
        if not bid_row:
            raise LookupError("题目不存在或已被移除")
        with self._bank_write_lock(str(bid_row[0])):
            return self._submit_attempt_locked(
                question_id,
                content,
                is_doubtful,
                attempt_id=attempt_id,
                passed=passed,
                created_at=created_at,
                force_local_result=force_local_result,
                self_passed=self_passed,
            )

    def _submit_attempt_locked(
        self,
        question_id: str,
        content: list[str],
        is_doubtful: bool = False,
        attempt_id: Optional[str] = None,
        passed: Optional[bool] = None,
        created_at: Optional[str] = None,
        force_local_result: bool = False,
        self_passed: Optional[bool] = None,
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
            # issue 07：网页请求自带 attempt_id（同一 ID 贯穿请求/备份/重试）且幂等；
            # 重试时返回已有记录，不生成第二条 ID。云端备份传 force_local_result 时
            # 以本地权威 passed 为准，不重新判分。
            aid = (attempt_id or "").strip() or f"att_{uuid.uuid4().hex[:12]}"
            if attempt_id:
                existing = cursor.execute(
                    "SELECT * FROM bank_attempts WHERE id = ?", (aid,)
                ).fetchone()
                if existing is not None:
                    existing_d = dict(existing)
                    if str(existing_d.get("question_id") or "") != q["id"]:
                        conn.rollback()
                        raise LookupError("attempt_id 已用于其他题目")
                    # 主观题同 ID 已落库后不允许用同 ID 改选相反自评，需以新 attempt_id 改评
                    if (
                        qtype == "essay"
                        and self_passed is not None
                        and bool(existing_d.get("is_correct")) != bool(self_passed)
                    ):
                        conn.rollback()
                        raise AttemptConflictError("该作答已按原自评结果落库，如需改评请重新提交")
                    conn.rollback()
                    return {
                        "attempt_id": aid,
                        "passed": bool(existing_d.get("is_correct")),
                        "is_doubtful": bool(existing_d.get("is_doubtful")),
                        "user_answer": existing_d.get("user_answer") or "",
                        "answer": answer,
                        "correct_answer": format_correct_answer(qtype, answer),
                        "answer_raw": q.get("answer_raw") or answer,
                        "explanation": q.get("explanation") or "",
                        "ai_explanation": q.get("ai_explanation") or "",
                        "created_at": existing_d.get("created_at") or "",
                        "deduplicated": True,
                    }

            if qtype == "essay":
                # 主观题：学员先看参考答案核对，再自评 pass/fail。
                # self_passed（或云端备份的 force_local_result/passed）为 None 时仅返回参考答案不落库。
                user_text = "\n".join(str(x) for x in content if x is not None).strip()
                if not user_text:
                    conn.rollback()
                    raise ValueError("请填写你的作答后再提交")
                if self_passed is None and not (force_local_result and passed is not None):
                    conn.rollback()
                    return {
                        "attempt_id": (attempt_id or "").strip(),
                        "passed": False,
                        "is_doubtful": is_doubtful,
                        "user_answer": user_text,
                        "answer": answer,
                        "correct_answer": format_correct_answer(qtype, answer),
                        "answer_raw": q.get("answer_raw") or answer,
                        "explanation": q.get("explanation") or "",
                        "ai_explanation": q.get("ai_explanation") or "",
                        "created_at": "",
                        "grade_pending": True,
                    }
                if force_local_result and passed is not None:
                    judged_passed = bool(passed)
                else:
                    judged_passed = bool(self_passed)
                now_str = _now_iso()
                created_ts = created_at or now_str
                attempt_dict = {
                    "id": aid,
                    "bank_id": q["bank_id"],
                    "question_id": q["id"],
                    "content": user_text,
                    "passed": judged_passed,
                    "is_doubtful": is_doubtful,
                    "is_revoked": False,
                    "created_at": created_ts,
                    "updated_at": now_str,
                    "user_id": "local",
                }
                cursor.execute(
                    """
                    INSERT INTO bank_attempts (id, bank_id, question_id, user_answer, is_correct, is_doubtful, is_revoked, created_at, raw_json)
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                    """,
                    (
                        aid,
                        q["bank_id"],
                        q["id"],
                        user_text,
                        1 if judged_passed else 0,
                        1 if is_doubtful else 0,
                        created_ts,
                        json.dumps(attempt_dict, ensure_ascii=False),
                    ),
                )
                conn.commit()
                return {
                    "attempt_id": aid,
                    "passed": judged_passed,
                    "is_doubtful": is_doubtful,
                    "user_answer": user_text,
                    "answer": answer,
                    "correct_answer": format_correct_answer(qtype, answer),
                    "answer_raw": q.get("answer_raw") or answer,
                    "explanation": q.get("explanation") or "",
                    "ai_explanation": q.get("ai_explanation") or "",
                    "created_at": created_ts,
                }
            if force_local_result and passed is not None:
                judged_passed = bool(passed)
            else:
                judged_passed = judge_answer(qtype, answer, content)
            user_ans = ",".join(x.strip().upper() for x in content if x and x.strip())
            now_str = _now_iso()
            created_ts = created_at or now_str

            attempt_dict = {
                "id": aid,
                "bank_id": q["bank_id"],
                "question_id": q["id"],
                "content": user_ans,
                "passed": judged_passed,
                "is_doubtful": is_doubtful,
                "is_revoked": False,
                "created_at": created_ts,
                "updated_at": now_str,
                "user_id": "local",
            }

            cursor.execute(
                """
                INSERT INTO bank_attempts (id, bank_id, question_id, user_answer, is_correct, is_doubtful, is_revoked, created_at, raw_json)
                VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    aid,
                    q["bank_id"],
                    q["id"],
                    user_ans,
                    1 if judged_passed else 0,
                    1 if is_doubtful else 0,
                    created_ts,
                    json.dumps(attempt_dict, ensure_ascii=False),
                ),
            )
            conn.commit()

            return {
                "attempt_id": aid,
                "passed": judged_passed,
                "is_doubtful": is_doubtful,
                "user_answer": user_ans,
                "answer": answer,
                "correct_answer": format_correct_answer(qtype, answer),
                "answer_raw": q.get("answer_raw") or answer,
                "explanation": q.get("explanation") or "",
                "ai_explanation": q.get("ai_explanation") or "",
                "created_at": created_ts,
            }

    async def submit_bank_attempt(
        self,
        question_id: str,
        content: list[str],
        is_doubtful: bool = False,
        attempt_id: Optional[str] = None,
        passed: Optional[bool] = None,
        created_at: Optional[str] = None,
        force_local_result: bool = False,
        self_passed: Optional[bool] = None,
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self.submit_bank_attempt_sync,
            question_id,
            content,
            is_doubtful,
            attempt_id,
            passed,
            created_at,
            force_local_result,
            self_passed,
        )

    def get_bank_attempt_sync(
        self, attempt_id: str, question_id: Optional[str] = None
    ) -> dict[str, Any]:
        """按 attempt_id 查询已落库作答（供客户端改评前确认原结果）。"""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM bank_attempts WHERE id = ?", (attempt_id,))
            row = cursor.fetchone()
            if not row:
                raise LookupError("作答记录不存在")
            d = dict(row)
            if question_id and str(d.get("question_id") or "") != str(question_id):
                raise AttemptConflictError("attempt_id 已用于其他题目")
            cursor.execute("SELECT * FROM bank_questions WHERE id = ?", (d.get("question_id") or "",))
            qrow = cursor.fetchone()
            if not qrow:
                raise LookupError("题目不存在或已被移除")
        q = dict(qrow)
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
        return {
            "attempt_id": attempt_id,
            "passed": bool(d.get("is_correct")),
            "is_doubtful": bool(d.get("is_doubtful")),
            "user_answer": d.get("user_answer") or "",
            "answer": answer,
            "correct_answer": format_correct_answer(qtype, answer),
            "answer_raw": q.get("answer_raw") or answer,
            "explanation": q.get("explanation") or "",
            "ai_explanation": q.get("ai_explanation") or "",
            "created_at": d.get("created_at") or "",
        }

    async def get_bank_attempt(
        self, attempt_id: str, question_id: Optional[str] = None
    ) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_bank_attempt_sync, attempt_id, question_id)

    def revoke_bank_attempt_sync(self, attempt_id: str) -> dict[str, Any]:
        """issue 07：云端撤回作答（与桌面端/Web 共用同一 attempt_id 与撤回口径）。

        仅允许撤回该题当前最近一次未撤回作答；置 is_revoked=1、刷新 updated_at
        并同步 raw_json，拉取合并后双端统计口径一致（撤回后均不计入）。
        """
        with self._get_connection() as conn:
            bid_row = conn.execute(
                "SELECT bank_id FROM bank_attempts WHERE id = ?", (attempt_id,)
            ).fetchone()
        if not bid_row:
            raise LookupError("作答记录不存在")
        with self._bank_write_lock(str(bid_row[0])):
            with self._get_connection() as conn:
                cursor = conn.cursor()
                conn.execute("BEGIN IMMEDIATE")
                cursor.execute("SELECT * FROM bank_attempts WHERE id = ?", (attempt_id,))
                row = cursor.fetchone()
                if not row:
                    conn.rollback()
                    raise LookupError("作答记录不存在")
                d = dict(row)
                if int(d.get("is_revoked") or 0):
                    conn.rollback()
                    raise LookupError("作答记录不存在或已撤回")
                cursor.execute(
                    """
                    SELECT id FROM bank_attempts
                    WHERE question_id = ? AND is_revoked = 0
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (d["question_id"],),
                )
                latest_row = cursor.fetchone()
                if not latest_row or str(latest_row[0]) != attempt_id:
                    conn.rollback()
                    raise ValueError("只能撤回本题最近一次作答")
                now_str = _now_iso()
                try:
                    raw_d = json.loads(d["raw_json"]) if d.get("raw_json") else {}
                except Exception:
                    raw_d = {}
                if not isinstance(raw_d, dict):
                    raw_d = {}
                raw_d["is_revoked"] = True
                raw_d["updated_at"] = now_str
                cursor.execute(
                    "UPDATE bank_attempts SET is_revoked = 1, raw_json = ? WHERE id = ?",
                    (json.dumps(raw_d, ensure_ascii=False), attempt_id),
                )
                conn.commit()
            return {"ok": True, "question_id": d["question_id"]}

    async def revoke_bank_attempt(self, attempt_id: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.revoke_bank_attempt_sync, attempt_id)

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
            if content_changed and q.get("qtype") != "essay":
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

    def save_question_ai_explanation_sync(
        self, question_id: str, ai_explanation: str, expected_digest: Optional[str] = None
    ) -> bool:
        """持久化保存云端生成的错题 AI 解析。

        issue 23：回写前比对题目内容摘要（题干/选项/答案/解析/配图）；生成期间
        题目被修改导致摘要不一致时丢弃旧结果，不写回也不刷新 updated_at。
        返回是否实际写入。
        """
        with self._get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM bank_questions WHERE id = ?", (question_id,))
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return False
            current_q = _question_row_to_dict(row)
            if expected_digest is not None and question_content_digest(current_q) != expected_digest:
                conn.rollback()
                logger.info("题目内容在 AI 解析生成期间已变化，丢弃旧解析: %s", question_id)
                return False
            raw_d = _parse_json_obj(row["raw_json"])
            raw_d["ai_explanation"] = ai_explanation
            raw_d["updated_at"] = _now_iso()
            cursor.execute(
                "UPDATE bank_questions SET raw_json = ? WHERE id = ?",
                (json.dumps(raw_d, ensure_ascii=False), question_id),
            )
            conn.commit()
            return True

    async def save_question_ai_explanation(
        self, question_id: str, ai_explanation: str, expected_digest: Optional[str] = None
    ) -> bool:
        return await asyncio.to_thread(
            self.save_question_ai_explanation_sync, question_id, ai_explanation, expected_digest
        )

    async def bank_document_binding_error(self, document_id: str) -> Optional[str]:
        """校验题库挂靠章节是否已删除；已删除返回错误文案，否则 None。"""
        doc_id = str(document_id or "").strip()[:32]
        if not doc_id:
            return None
        with self._get_connection() as conn:
            tomb_row = conn.execute(
                "SELECT 1 FROM sync_tombstones WHERE object_id = ?",
                (doc_id,),
            ).fetchone()
            if tomb_row is not None:
                return "章节已删除，无法挂靠该章节"
            doc_row = conn.execute(
                "SELECT course_id FROM documents WHERE id = ?", (doc_id,)
            ).fetchone()
            if doc_row is not None:
                course_tomb = conn.execute(
                    "SELECT 1 FROM sync_tombstones WHERE object_id = ? AND kind = 'course'",
                    (str(doc_row[0] or ""),),
                ).fetchone()
                if course_tomb is not None:
                    return "章节已删除，无法挂靠该章节"
        return None

    def update_bank_metadata_sync(
        self,
        bank_id: str,
        name: Optional[str] = None,
        ai_prompt: Optional[str] = None,
        question_count: Optional[int] = None,
        document_id: Optional[str] = None,
        bank_course_id: Optional[str] = None,
        chapter_order: Optional[int] = None,
        sort_order: Optional[int] = None,
    ) -> bool:
        """更新题库名称/提示词/题量/所属课程/顺序等元数据并刷新版本号（issue 20）。

        版本号（updated_at）单调严格递增，保证网页端修改后能经 pull 回传桌面端，
        且旧快照不能覆盖新值。
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            conn.execute("BEGIN IMMEDIATE")
            cursor.execute(
                "SELECT * FROM question_banks WHERE id = ?", (bank_id,)
            )
            row = cursor.fetchone()
            if not row:
                conn.rollback()
                return False
            raw_d = _parse_json_obj(row["raw_json"])
            now_str = _now_iso()
            prev_ts = str(row["updated_at"] or raw_d.get("updated_at") or "")
            if prev_ts and now_str <= prev_ts:
                # 同一微秒/时钟回拨时确保严格大于旧版本
                try:
                    from datetime import datetime as _dt

                    prev_dt = _dt.fromisoformat(prev_ts.replace("Z", "+00:00"))
                    now_str = (prev_dt + timedelta(microseconds=1)).isoformat()
                except Exception:
                    now_str = prev_ts + "~"
            changes: dict[str, Any] = {}
            if name is not None:
                new_name = str(name).strip()[:200]
                if new_name:
                    changes["name"] = new_name
            if ai_prompt is not None:
                changes["ai_prompt"] = str(ai_prompt)
            if question_count is not None:
                changes["question_count"] = int(question_count)
            if bank_course_id is not None:
                new_bc_id = str(bank_course_id).strip()[:32]
                if new_bc_id:
                    tomb_bc = cursor.execute(
                        "SELECT 1 FROM sync_tombstones WHERE object_id = ? AND kind = 'bank_course'",
                        (new_bc_id,),
                    ).fetchone()
                    if tomb_bc is not None:
                        conn.rollback()
                        raise ValueError("题库课程已删除，无法移入")
                changes["bank_course_id"] = new_bc_id
                if not new_bc_id:
                    changes["chapter_order"] = 0
                    if sort_order is None and new_bc_id != str(row["bank_course_id"] or ""):
                        changes["sort_order"] = 0
                elif new_bc_id != str(row["bank_course_id"] or ""):
                    if chapter_order is None:
                        mx = cursor.execute(
                            "SELECT COALESCE(MAX(chapter_order), 0) FROM question_banks WHERE bank_course_id = ?",
                            (new_bc_id,),
                        ).fetchone()
                        changes["chapter_order"] = int((mx[0] if mx else 0) or 0) + 1
                    if sort_order is None:
                        changes["sort_order"] = 0
            if chapter_order is not None:
                eff_bc = changes.get("bank_course_id", str(row["bank_course_id"] or ""))
                changes["chapter_order"] = max(0, int(chapter_order)) if eff_bc else 0
            if sort_order is not None:
                changes["sort_order"] = max(0, int(sort_order))
            if document_id is not None:
                new_doc_id = str(document_id).strip()[:32]
                if new_doc_id:
                    tomb_row = cursor.execute(
                        "SELECT kind FROM sync_tombstones WHERE object_id = ?",
                        (new_doc_id,),
                    ).fetchone()
                    if tomb_row is not None:
                        conn.rollback()
                        raise ValueError("章节已删除，无法挂靠该章节")
                    doc_row = cursor.execute(
                        "SELECT course_id FROM documents WHERE id = ?", (new_doc_id,)
                    ).fetchone()
                    if doc_row is not None:
                        course_tomb = cursor.execute(
                            "SELECT 1 FROM sync_tombstones WHERE object_id = ? AND kind = 'course'",
                            (str(doc_row[0] or ""),),
                        ).fetchone()
                        if course_tomb is not None:
                            conn.rollback()
                            raise ValueError("章节已删除，无法挂靠该章节")
                changes["document_id"] = new_doc_id
            raw_d.update(changes)
            raw_d["updated_at"] = now_str
            new_name_val = changes.get("name", row["name"])
            new_prompt_val = changes.get("ai_prompt", row["ai_prompt"] or "")
            new_count_val = changes.get("question_count", row["question_count"] or 0)
            new_bc_val = changes.get("bank_course_id", row["bank_course_id"] or "")
            new_order_val = changes.get("chapter_order", int(row["chapter_order"] or 0))
            new_sort_val = changes.get("sort_order", int(row["sort_order"] or 0))
            new_doc_val = changes.get("document_id", row["document_id"] or "")
            cursor.execute(
                "UPDATE question_banks SET name = ?, ai_prompt = ?, question_count = ?, bank_course_id = ?, chapter_order = ?, sort_order = ?, document_id = ?, raw_json = ?, updated_at = ? WHERE id = ?",
                (
                    new_name_val,
                    new_prompt_val,
                    new_count_val,
                    new_bc_val,
                    new_order_val,
                    new_sort_val,
                    new_doc_val,
                    json.dumps(raw_d, ensure_ascii=False),
                    now_str,
                    bank_id,
                ),
            )
            conn.commit()
            return True

    async def update_bank_metadata(
        self,
        bank_id: str,
        name: Optional[str] = None,
        ai_prompt: Optional[str] = None,
        question_count: Optional[int] = None,
        document_id: Optional[str] = None,
        bank_course_id: Optional[str] = None,
        chapter_order: Optional[int] = None,
        sort_order: Optional[int] = None,
    ) -> bool:
        return await asyncio.to_thread(
            self.update_bank_metadata_sync,
            bank_id,
            name,
            ai_prompt,
            question_count,
            document_id,
            bank_course_id,
            chapter_order,
            sort_order,
        )

    def update_bank_prompt_sync(self, bank_id: str, ai_prompt: str) -> bool:
        """更新题库自定义 AI 提示词（兼容旧调用，刷新版本号）。"""
        return self.update_bank_metadata_sync(bank_id, ai_prompt=ai_prompt)

    async def update_bank_prompt(self, bank_id: str, ai_prompt: str) -> bool:
        return await self.update_bank_metadata(bank_id, ai_prompt=ai_prompt)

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

    # ---------------- 云端离线模式：助教消息 / 标注 / 搜索 / 仪表盘 ----------------
    def list_cloud_messages_sync(self, conversation_id: str, limit: int = 50) -> list[dict[str, Any]]:
        cid = str(conversation_id or "").strip()
        if not cid:
            return []
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT id, conversation_id, role, content, created_at "
                "FROM cloud_messages WHERE conversation_id = ? "
                "ORDER BY created_at ASC LIMIT ?",
                (cid, max(1, min(int(limit or 50), 200))),
            ).fetchall()
        return [dict(r) for r in rows]

    async def list_cloud_messages(self, conversation_id: str, limit: int = 50) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_cloud_messages_sync, conversation_id, limit)

    def add_cloud_message_sync(self, conversation_id: str, role: str, content: str) -> dict[str, Any]:
        cid = str(conversation_id or "").strip()
        mid = f"cm_{uuid.uuid4().hex[:16]}"
        ts = _now_iso()
        with self._get_connection() as conn:
            conn.execute(
                "INSERT INTO cloud_messages (id, conversation_id, role, content, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (mid, cid, str(role), str(content), ts),
            )
        return {
            "id": mid,
            "conversation_id": cid,
            "role": str(role),
            "content": str(content),
            "created_at": ts,
        }

    async def add_cloud_message(self, conversation_id: str, role: str, content: str) -> dict[str, Any]:
        return await asyncio.to_thread(self.add_cloud_message_sync, conversation_id, role, content)

    def clear_cloud_messages_sync(self, conversation_id: str) -> int:
        cid = str(conversation_id or "").strip()
        if not cid:
            return 0
        with self._get_connection() as conn:
            cur = conn.execute(
                "DELETE FROM cloud_messages WHERE conversation_id = ?",
                (cid,),
            )
            return int(cur.rowcount or 0)

    async def clear_cloud_messages(self, conversation_id: str) -> int:
        return await asyncio.to_thread(self.clear_cloud_messages_sync, conversation_id)

    def is_bank_question_passed_sync(self, question_id: str) -> tuple[bool, str]:
        qid = str(question_id or "").strip()
        if not qid:
            return False, ""
        with self._get_connection() as conn:
            row = conn.execute(
                "SELECT is_correct, user_answer FROM bank_attempts "
                "WHERE question_id = ? AND is_revoked = 0 "
                "ORDER BY created_at DESC LIMIT 1",
                (qid,),
            ).fetchone()
        if not row:
            return False, ""
        return bool(row["is_correct"]), str(row["user_answer"] or "")

    async def is_bank_question_passed(self, question_id: str) -> tuple[bool, str]:
        return await asyncio.to_thread(self.is_bank_question_passed_sync, question_id)

    def list_annotations_for_doc_sync(self, document_id: str) -> list[dict[str, Any]]:
        doc_id = str(document_id or "").strip()
        if not doc_id:
            return []
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT id, document_id, color, note, anchor, status, created_at, updated_at, raw_json "
                "FROM annotations WHERE document_id = ? ORDER BY created_at ASC",
                (doc_id,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            raw = _parse_json_obj(r["raw_json"])
            anchor = _parse_json_obj(r["anchor"])
            if not anchor and isinstance(raw.get("anchor"), dict):
                anchor = raw["anchor"]
            section_id = str(raw.get("section_id") or anchor.get("section_id") or "")
            quote = str(raw.get("quote") or anchor.get("quote") or "")
            prefix = str(raw.get("prefix") or anchor.get("prefix") or "")
            suffix = str(raw.get("suffix") or anchor.get("suffix") or "")
            start_offset = int(raw.get("start_offset") if raw.get("start_offset") is not None else anchor.get("start_offset") or 0)
            end_offset = int(raw.get("end_offset") if raw.get("end_offset") is not None else anchor.get("end_offset") or 0)
            out.append({
                "id": str(r["id"]),
                "document_id": str(r["document_id"]),
                "version": int(raw.get("version") or 1),
                "color": str(r["color"] or raw.get("color") or "yellow"),
                "note": r["note"] if r["note"] is not None else raw.get("note"),
                "status": str(r["status"] or raw.get("status") or "active"),
                "section_id": section_id,
                "quote": quote,
                "prefix": prefix,
                "suffix": suffix,
                "start_offset": start_offset,
                "end_offset": end_offset,
                "created_at": str(r["created_at"] or raw.get("created_at") or ""),
                "updated_at": str(r["updated_at"] or raw.get("updated_at") or ""),
            })
        return out

    async def list_annotations_for_doc(self, document_id: str) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.list_annotations_for_doc_sync, document_id)

    def search_documents_sync(self, query: str, limit: int = 30) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        q_lower = q.lower()
        like = f"%{q}%"
        with self._get_connection() as conn:
            rows = conn.execute(
                """
                SELECT d.id AS document_id, d.course_id, d.title AS document_title,
                       d.content, c.title AS course_title
                FROM documents d
                JOIN courses c ON d.course_id = c.id
                WHERE d.title LIKE ? COLLATE NOCASE OR d.content LIKE ? COLLATE NOCASE
                ORDER BY d.updated_at DESC
                LIMIT ?
                """,
                (like, like, max(1, min(int(limit or 30), 100))),
            ).fetchall()
        hits: list[dict[str, Any]] = []
        for r in rows:
            content = str(r["content"] or "")
            idx = content.lower().find(q_lower)
            if idx >= 0:
                start = max(0, idx - 45)
                end = min(len(content), idx + len(q) + 65)
                before = content[start:idx].replace("\n", " ")
                match = content[idx : idx + len(q)].replace("\n", " ")
                after = content[idx + len(q) : end].replace("\n", " ")
                snippet = f"{'…' if start > 0 else ''}{before}<mark>{match}</mark>{after}{'…' if end < len(content) else ''}"
            else:
                title_text = str(r["document_title"] or "")
                snippet = f"<mark>{q}</mark> · {title_text}"
            hits.append({
                "course_id": str(r["course_id"]),
                "course_title": str(r["course_title"] or ""),
                "document_id": str(r["document_id"]),
                "document_title": str(r["document_title"] or ""),
                "section_id": "",
                "heading": str(r["document_title"] or ""),
                "snippet": snippet,
            })
        return hits

    async def search_documents(self, query: str, limit: int = 30) -> list[dict[str, Any]]:
        return await asyncio.to_thread(self.search_documents_sync, query, limit)

    def get_dashboard_summary_sync(self) -> dict[str, Any]:
        today = datetime.now(timezone.utc).date()
        courses_raw = self.list_courses_sync()
        courses_out = []
        for c in courses_raw:
            docs = c.get("documents") or []
            total = int(c.get("chapter_count") or len(docs) or 0)
            done = sum(1 for d in docs if str(d.get("status") or "") in ("done", "ready"))
            courses_out.append({
                "id": str(c.get("id") or ""),
                "title": str(c.get("title") or ""),
                "status": str(c.get("status") or "draft"),
                "done_chapters": done,
                "total_chapters": total,
                "updated_at": str(c.get("updated_at") or ""),
            })

        heat_start = (today - timedelta(days=83)).isoformat()
        study_start = (today - timedelta(days=29)).isoformat()
        heat_counts: dict[str, int] = {}
        study_seconds: dict[str, int] = {}
        llm_summary: Optional[dict[str, Any]] = None

        with self._get_connection() as conn:
            for r in conn.execute(
                "SELECT substr(created_at, 1, 10) AS d, COUNT(*) AS cnt "
                "FROM bank_attempts WHERE is_revoked = 0 AND substr(created_at, 1, 10) >= ? "
                "GROUP BY d",
                (heat_start,),
            ).fetchall():
                if r["d"]:
                    heat_counts[str(r["d"])] = heat_counts.get(str(r["d"]), 0) + int(r["cnt"] or 0)

            for r in conn.execute(
                "SELECT day, seconds FROM study_days WHERE day >= ?",
                (heat_start,),
            ).fetchall():
                day_str = str(r["day"] or "")
                sec = int(r["seconds"] or 0)
                if day_str:
                    study_seconds[day_str] = sec
                    if sec > 0:
                        heat_counts[day_str] = heat_counts.get(day_str, 0) + max(1, sec // 300)

            usage_rows = conn.execute(
                "SELECT scene, SUM(calls) AS calls, SUM(prompt_tokens) AS pt, SUM(completion_tokens) AS ct "
                "FROM ai_usage WHERE date >= ? GROUP BY scene",
                (study_start,),
            ).fetchall()
            if usage_rows:
                total_calls = sum(int(r["calls"] or 0) for r in usage_rows)
                total_pt = sum(int(r["pt"] or 0) for r in usage_rows)
                total_ct = sum(int(r["ct"] or 0) for r in usage_rows)
                by_scene_map: dict[str, dict[str, Any]] = {}
                for r in usage_rows:
                    sc = "chat" if any(k in str(r["scene"] or "") for k in ("explain", "messages", "ask", "chat", "solve")) else "generation"
                    b = by_scene_map.setdefault(sc, {"scene": sc, "calls": 0, "tokens": 0})
                    b["calls"] += int(r["calls"] or 0)
                    b["tokens"] += int(r["pt"] or 0) + int(r["ct"] or 0)
                if total_calls > 0:
                    llm_summary = {
                        "calls": total_calls,
                        "prompt_tokens": total_pt,
                        "completion_tokens": total_ct,
                        "by_scene": list(by_scene_map.values()),
                    }

        heatmap = [
            {"date": (today - timedelta(days=i)).isoformat(), "count": heat_counts.get((today - timedelta(days=i)).isoformat(), 0)}
            for i in range(83, -1, -1)
        ]
        study_days = [
            {"date": (today - timedelta(days=i)).isoformat(), "minutes": round(study_seconds.get((today - timedelta(days=i)).isoformat(), 0) / 60)}
            for i in range(29, -1, -1)
        ]
        study_minutes_7d = sum(d["minutes"] for d in study_days[-7:])
        return {
            "courses": courses_out,
            "weak_points": [],
            "heatmap": heatmap,
            "study_days": study_days,
            "study_minutes_7d": study_minutes_7d,
            "llm_usage": llm_summary,
        }

    async def get_dashboard_summary(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_dashboard_summary_sync)

    def get_bank_heatmap_sync(self, weeks: int = 32) -> dict[str, Any]:
        w = max(1, min(int(weeks or 32), 52))
        total_days = w * 7
        today = datetime.now(timezone.utc).date()
        today_str = today.isoformat()
        start_str = (today - timedelta(days=total_days - 1)).isoformat()
        by_day: dict[str, dict[str, int]] = {}
        today_wrong_banks: list[dict[str, Any]] = []
        today_wrong_count = 0

        with self._get_connection() as conn:
            for r in conn.execute(
                "SELECT substr(created_at, 1, 10) AS d, "
                "COUNT(*) AS total, "
                "SUM(CASE WHEN is_correct = 1 AND is_doubtful = 0 THEN 1 ELSE 0 END) AS correct, "
                "SUM(CASE WHEN is_correct = 0 OR is_doubtful = 1 THEN 1 ELSE 0 END) AS wrong "
                "FROM bank_attempts WHERE is_revoked = 0 AND substr(created_at, 1, 10) >= ? "
                "GROUP BY d",
                (start_str,),
            ).fetchall():
                if r["d"]:
                    by_day[str(r["d"])] = {
                        "total": int(r["total"] or 0),
                        "correct": int(r["correct"] or 0),
                        "wrong": int(r["wrong"] or 0),
                    }

            for r in conn.execute(
                """
                SELECT a.bank_id, COALESCE(b.name, '') AS bank_name, COUNT(*) AS cnt
                FROM (
                    SELECT bank_id, question_id, is_correct, is_doubtful, created_at,
                           ROW_NUMBER() OVER (PARTITION BY question_id ORDER BY created_at DESC) AS rn
                    FROM bank_attempts
                    WHERE is_revoked = 0
                ) a
                LEFT JOIN question_banks b ON b.id = a.bank_id
                WHERE a.rn = 1
                  AND (a.is_correct = 0 OR a.is_doubtful = 1)
                  AND substr(a.created_at, 1, 10) = ?
                GROUP BY a.bank_id
                ORDER BY cnt DESC
                """,
                (today_str,),
            ).fetchall():
                cnt = int(r["cnt"] or 0)
                today_wrong_count += cnt
                today_wrong_banks.append({
                    "bank_id": str(r["bank_id"]),
                    "bank_name": str(r["bank_name"] or "未命名题库"),
                    "count": cnt,
                })

        days = []
        for i in range(total_days - 1, -1, -1):
            ds = (today - timedelta(days=i)).isoformat()
            rec = by_day.get(ds) or {"total": 0, "correct": 0, "wrong": 0}
            days.append({"date": ds, **rec})

        return {
            "days": days,
            "today_wrong_count": today_wrong_count,
            "today_wrong_banks": today_wrong_banks,
        }

    async def get_bank_heatmap(self, weeks: int = 32) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_bank_heatmap_sync, weeks)

    def get_usage_daily_sync(self, days: int = 30) -> dict[str, Any]:
        n = max(1, min(int(days or 30), 90))
        today = datetime.now(timezone.utc).date()
        start_str = (today - timedelta(days=n - 1)).isoformat()
        by_day: dict[str, dict[str, Any]] = {}
        by_model: dict[str, dict[str, Any]] = {}

        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT date, model, SUM(calls) AS calls, SUM(prompt_tokens) AS pt, SUM(completion_tokens) AS ct "
                "FROM ai_usage WHERE date >= ? GROUP BY date, model ORDER BY date ASC",
                (start_str,),
            ).fetchall()

        for r in rows:
            ds = str(r["date"] or "")
            model = str(r["model"] or "未知模型")
            calls = int(r["calls"] or 0)
            pt = int(r["pt"] or 0)
            ct = int(r["ct"] or 0)
            if ds:
                db = by_day.setdefault(
                    ds,
                    {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0, "estimated_cost": 0.0},
                )
                db["calls"] += calls
                db["prompt_tokens"] += pt
                db["completion_tokens"] += ct
            mb = by_model.setdefault(
                model,
                {"model": model, "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0, "estimated_cost": 0.0},
            )
            mb["calls"] += calls
            mb["prompt_tokens"] += pt
            mb["completion_tokens"] += ct

        day_rows = []
        for i in range(n - 1, -1, -1):
            ds = (today - timedelta(days=i)).isoformat()
            rec = by_day.get(ds) or {
                "calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cache_hit_tokens": 0, "estimated_cost": 0.0
            }
            day_rows.append({"date": ds, **rec})

        return {
            "days": day_rows,
            "by_model": sorted(by_model.values(), key=lambda x: x["calls"], reverse=True),
            "cost_estimated": True,
            "note": "仅统计云端大模型调用（费用暂未按模型单价折算，仅供参考）。",
            "cache_hit_tokens": 0,
            "cache_hit_rate": 0,
        }

    async def get_usage_daily(self, days: int = 30) -> dict[str, Any]:
        return await asyncio.to_thread(self.get_usage_daily_sync, days)


class _ScopedRelayDatabase:
    """请求级代理：委托给当前 API 用户的租户库（无上下文时回退到旧 relay.db）。"""

    def __getattr__(self, name: str):
        from server.tenancy import get_current_db

        return getattr(get_current_db(), name)


_relay_db_instance = RelayDatabase()
relay_db = _ScopedRelayDatabase()
