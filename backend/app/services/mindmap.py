"""思维导图业务逻辑与伴学 Agent 服务：
支持 Markdown/JSON 大纲互转、LLM 纯净概念树生成、Agent 对话式增删改导图、节点深度剖析与学习画像因材施教。
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import uuid
from collections import deque
from typing import Any, AsyncIterator

from sqlalchemy import desc, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.base import utcnow_iso
from app.models.mindmap import MindMap
from app.schemas.mindmap import (
    MINDMAP_SOURCES,
    MindMapCreate,
    MindMapDetail,
    MindMapSummary,
    MindMapUpdate,
)
from app.services.bank import _record_tombstones
from app.services.llm import create_adapter_from_settings, extract_json
from app.services.prompt import render_prompt
from app.services.profile import discipline_for_course, discipline_for_course_id, format_profile_for_prompt

logger = logging.getLogger(__name__)


# ==============================================================================
# 1. 节点树辅助函数 (递归计算、查找、修改、去冒号格式化)
# ==============================================================================

def new_node_id() -> str:
    return f"node_{uuid.uuid4().hex[:10]}"


def clean_title(title: str) -> str:
    """清理节点标题：坚决杜绝 'xxx：xxxx' 或 'xxx: xxxx' 等键值对格式，提取精炼概念名。

    只剥除「列表序号」前缀（如 "1. " "1.1 " "1、" "1) " "- " "* "），
    不伤及 "0-1 背包" "2-3-4 树" "3D 渲染" "5G 通信" "8086 架构" "std::vector" 等合法术语。
    """
    t = title.strip()
    # 仅剥除带点号/顿号/括号的层级序号与列表符；裸数字+空格（如 "8086 架构"）不是序号
    t = re.sub(r"^(?:\d+(?:\.\d+)+\s*|\d+[.、)．]\s*|[-*+•]\s+)+", "", t)
    t = re.sub(r"^[.、\s]+", "", t).strip()
    # 中文冒号：仅当冒号前是通用引导语（如「核心机制：页面置换」「要点：xxx」）时剥离前缀，
    # 保留「分布式链路追踪：OpenTelemetry 采样策略」等有语义的完整概念标题
    if "：" in t:
        parts = t.split("：", 1)
        prefix = parts[0].strip()
        suffix = parts[1].strip()
        guide_prefixes = {
            "核心机制", "核心概念", "核心原理", "关键点", "要点", "定义", "说明",
            "简介", "概述", "总结", "特点", "特征", "注意", "提示", "示例", "例子",
            "概念", "原理", "机制", "标题", "主题", "分支", "步骤", "注",
        }
        if suffix and len(suffix) >= 2 and prefix in guide_prefixes:
            t = suffix
    else:
        # 英文冒号：跳过 C++ 命名空间（::）与 URL；单冒号且前段像引导语时取后段
        m = re.match(r"^([^:：]{2,14})\s*:\s+(.{2,})$", t)
        if m and "::" not in t and not t.startswith(("http", "https")):
            t = m.group(2).strip()
    return t or "未命名概念"


def count_nodes(node: dict[str, Any] | None) -> int:
    """递归计算思维导图节点总数。"""
    if not node or not isinstance(node, dict):
        return 0
    count = 1
    children = node.get("children") or []
    for c in children:
        count += count_nodes(c)
    return count


# 树深度上限：防御恶意/异常的超深嵌套导入与生成（递归炸栈/渲染卡死）
MAX_TREE_DEPTH = 30


def normalize_node(
    node: dict[str, Any], default_title: str = "中心主题", _depth: int = 0
) -> dict[str, Any]:
    """递归标准化节点字典，确保 id、title、children、collapsed 字段完整规范。

    超过 MAX_TREE_DEPTH 层抛 ValueError（导入/创建端转 422）。
    """
    if _depth > MAX_TREE_DEPTH:
        raise ValueError(f"思维导图层级超过上限（最多 {MAX_TREE_DEPTH} 层）")
    if not isinstance(node, dict):
        return {"id": new_node_id(), "title": default_title, "summary": "", "detail": "", "children": [], "collapsed": False}

    nid = str(node.get("id") or "").strip() or new_node_id()
    raw_title = str(node.get("title") or "").strip() or default_title
    title = clean_title(raw_title)
    summary = str(node.get("summary") or "").strip()
    detail = str(node.get("detail") or "").strip()
    collapsed = bool(node.get("collapsed", False))
    raw_mastery = node.get("mastery")
    mastery = raw_mastery if raw_mastery in ("unlearned", "learning", "mastered") else None

    raw_children = node.get("children")
    children: list[dict[str, Any]] = []
    if isinstance(raw_children, list):
        for c in raw_children:
            if isinstance(c, dict):
                children.append(normalize_node(c, "分支主题", _depth + 1))

    result: dict[str, Any] = {
        "id": nid,
        "title": title,
        "summary": summary,
        "detail": detail,
        "children": children,
        "collapsed": collapsed,
    }
    if mastery is not None:
        result["mastery"] = mastery
    return result


def find_node(root: dict[str, Any] | None, node_id: str) -> dict[str, Any] | None:
    """递归根据 ID 查找节点。"""
    if not root or not isinstance(root, dict):
        return None
    if root.get("id") == node_id:
        return root
    for c in root.get("children") or []:
        found = find_node(c, node_id)
        if found:
            return found
    return None


def get_node_path(root: dict[str, Any], target_id: str, path: list[str] | None = None) -> list[str] | None:
    """获取根节点到目标节点的面包屑路径列表。"""
    if path is None:
        path = []
    current_path = path + [root.get("title", "")]
    if root.get("id") == target_id:
        return current_path
    for c in root.get("children") or []:
        p = get_node_path(c, target_id, current_path)
        if p:
            return p
    return None


def delete_node_from_tree(root: dict[str, Any], target_id: str) -> bool:
    """从树中递归剔除指定 ID 的节点及其子分支（根节点不可删除）。"""
    if not root or root.get("id") == target_id:
        return False
    children = root.get("children") or []
    for i, c in enumerate(children):
        if c.get("id") == target_id:
            children.pop(i)
            return True
        if delete_node_from_tree(c, target_id):
            return True
    return False


def add_nodes_to_parent(root: dict[str, Any], parent_id: str, new_nodes: list[dict[str, Any]]) -> bool:
    """向指定父节点追加子节点列表。"""
    parent = find_node(root, parent_id)
    if not parent:
        return False
    if "children" not in parent or not isinstance(parent["children"], list):
        parent["children"] = []
    for n in new_nodes:
        normalized = normalize_node(n, "新分支")
        parent["children"].append(normalized)
    return True


def create_default_tree(title: str = "思维导图") -> dict[str, Any]:
    """生成一个结构精美的默认三层思维导图树。"""
    root_title = clean_title(title)
    return {
        "id": "node_root",
        "title": root_title,
        "summary": "核心知识全景概览",
        "detail": f"# {root_title}\n\n点击右上角「💡 AI Agent 深入生成/解析」即可结合学习画像生成本节点的深度阐述。",
        "collapsed": False,
        "children": [
            {
                "id": new_node_id(),
                "title": "核心概念与定义",
                "summary": "基础概念与核心基石",
                "detail": "",
                "collapsed": False,
                "children": [
                    {"id": new_node_id(), "title": "基本定义", "summary": "", "detail": "", "children": []},
                    {"id": new_node_id(), "title": "核心特征", "summary": "", "detail": "", "children": []},
                ],
            },
            {
                "id": new_node_id(),
                "title": "关键原理与机制",
                "summary": "底层运行机制与工作流",
                "detail": "",
                "collapsed": False,
                "children": [
                    {"id": new_node_id(), "title": "运行机制", "summary": "", "detail": "", "children": []},
                    {"id": new_node_id(), "title": "关键流程", "summary": "", "detail": "", "children": []},
                ],
            },
            {
                "id": new_node_id(),
                "title": "应用场景与实战",
                "summary": "典型业务落地与工程实践",
                "detail": "",
                "collapsed": False,
                "children": [
                    {"id": new_node_id(), "title": "典型场景", "summary": "", "detail": "", "children": []},
                    {"id": new_node_id(), "title": "最佳实践", "summary": "", "detail": "", "children": []},
                ],
            },
        ],
    }


# ==============================================================================
# 2. Markdown / JSON 大纲互转解析器
# ==============================================================================

def parse_markdown_to_tree(text: str, default_title: str = "") -> dict[str, Any]:
    """
    将 Markdown 标题层次（# ## ###）或列表缩进（- * +）解析为递归 MindMapNode 树。
    杜绝标题中的冒号键值对，保证节点概念精炼清晰。
    """
    lines = [line.rstrip() for line in text.strip().splitlines() if line.strip()]
    if not lines:
        return create_default_tree(default_title or "空白思维导图")

    # 构建层级项列表: [(level, title, summary)]
    items: list[tuple[int, str, str]] = []

    for line in lines:
        stripped = line.strip()
        # 跳过代码块标记与注释
        if stripped.startswith("```") or stripped.startswith("<!--"):
            continue

        level = 0
        title = ""
        summary = ""

        # 匹配 Markdown 标题：# 一级标题, ## 二级标题
        h_match = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if h_match:
            level = len(h_match.group(1))
            raw_content = h_match.group(2).strip()
        else:
            # 匹配缩进列表: - 或 * 或 + 或 1.
            # 计算缩进空格数（2 空格或 1 个 tab 算一级）
            leading_spaces = len(line) - len(line.lstrip(" "))
            indent_level = max(1, leading_spaces // 2 + 1)

            list_match = re.match(r"^[\-\*\+\d\.]+\s+(.*)$", stripped)
            if list_match:
                level = indent_level + 1
                raw_content = list_match.group(1).strip()
            else:
                level = indent_level + 1
                raw_content = stripped

        # 尝试分离标题与补充描述（例如包含括号注释）
        if "（" in raw_content and raw_content.endswith("）"):
            p1, p2 = raw_content[:-1].split("（", 1)
            title = clean_title(p1)
            summary = p2.strip()
        elif "(" in raw_content and raw_content.endswith(")"):
            p1, p2 = raw_content[:-1].split("(", 1)
            title = clean_title(p1)
            summary = p2.strip()
        else:
            title = clean_title(raw_content)

        if title:
            items.append((level, title, summary))

    if not items:
        return create_default_tree(default_title or "导入导图")

    # 规范化：首个元素作为根节点
    root_title = items[0][1] or default_title or "导入思维导图"
    root: dict[str, Any] = {
        "id": "node_root",
        "title": root_title,
        "summary": items[0][2],
        "detail": "",
        "children": [],
        "collapsed": False,
    }

    # 栈结构组装多级树：[(level, node_dict)]
    stack: list[tuple[int, dict[str, Any]]] = [(items[0][0], root)]

    for level, title, summary in items[1:]:
        new_node = {
            "id": new_node_id(),
            "title": title,
            "summary": summary,
            "detail": "",
            "children": [],
            "collapsed": False,
        }
        # 找到比当前 level 小的最近祖先
        while len(stack) > 1 and stack[-1][0] >= level:
            stack.pop()

        parent_node = stack[-1][1]
        parent_node["children"].append(new_node)
        stack.append((level, new_node))

    return normalize_node(root)


def export_tree_to_markdown(node: dict[str, Any], level: int = 0) -> str:
    """将思维导图树递归导出为层次鲜明的 Markdown 文本。"""
    indent = "  " * level
    title = node.get("title", "")
    summary = node.get("summary", "")
    line = f"{indent}- {title}"
    if summary:
        line += f" ({summary})"
    lines = [line]
    for child in node.get("children") or []:
        lines.append(export_tree_to_markdown(child, level + 1))
    return "\n".join(lines)


# ==============================================================================
# 3. 数据库 CRUD 服务
# ==============================================================================

async def list_mindmaps(db: AsyncSession) -> list[MindMapSummary]:
    """列表页只需要元数据：node_count 用 SQLite json_tree 直接在库内统计，不把整棵树拉进 Python。

    json_tree 对每一行统计 key='title' 的节点数（normalize_node 保证每个节点恰有一个 title）。
    不支持 json_tree 的老 SQLite 回退为整树加载后内存计数。
    """
    sql = text(
        "SELECT id, title, topic, created_at, updated_at, "
        "COALESCE(source, 'manual') AS source, course_id, "
        "(SELECT COUNT(*) FROM json_tree(mind_maps.root, '$') jt "
        " WHERE jt.key = 'title' AND jt.type = 'text') AS node_count "
        "FROM mind_maps ORDER BY updated_at DESC"
    )
    try:
        rows = (await db.execute(sql)).all()
    except Exception as e:
        # 老版本 SQLite 无 json1 扩展：记日志并回退为整树加载
        logger.warning("json_tree 快速计数不可用，回退整树加载: %s", e)
        # 老版本 SQLite 无 json_tree：回退为整树加载
        records = (await db.scalars(select(MindMap).order_by(desc(MindMap.updated_at)))).all()
        return [
            MindMapSummary(
                id=m.id,
                title=m.title,
                topic=m.topic,
                node_count=count_nodes(m.root),
                source=getattr(m, "source", None) or "manual",
                course_id=getattr(m, "course_id", None),
                created_at=m.created_at,
                updated_at=m.updated_at,
            )
            for m in records
        ]
    return [
        MindMapSummary(
            id=r.id,
            title=r.title,
            topic=r.topic,
            node_count=int(r.node_count or 0),
            source=r.source or "manual",
            course_id=r.course_id,
            created_at=r.created_at,
            updated_at=r.updated_at,
        )
        for r in rows
    ]


async def create_mindmap(db: AsyncSession, data: MindMapCreate) -> MindMap:
    initial_root = (
        normalize_node(data.root if isinstance(data.root, dict) else data.root.model_dump(), data.title)
        if data.root
        else create_default_tree(data.title)
    )
    mm = MindMap(
        title=data.title or "新建思维导图",
        topic=data.topic,
        root=initial_root,
        settings=sanitize_settings(
            data.settings or {"layout": "lr", "zoom": 1}, initial_root
        ),
        source=data.source if data.source in MINDMAP_SOURCES else "manual",
        course_id=(data.course_id or "").strip() or None,
    )
    db.add(mm)
    await db.commit()
    await db.refresh(mm)
    return mm


async def get_mindmap(db: AsyncSession, mindmap_id: str) -> MindMap | None:
    return await db.get(MindMap, mindmap_id)


# 按 mindmap id 的进程内写锁：覆盖「读取最新树 → 修改 → commit」全程，
# 防止并发保存（画布 PUT / Agent 持久化 / 节点详情回写）互相丢更新
_mm_locks: dict[str, asyncio.Lock] = {}


def _mm_lock(mindmap_id: str) -> asyncio.Lock:
    """获取指定导图的写锁（无则创建；导图删除后残留的锁开销可忽略）。"""
    lock = _mm_locks.get(mindmap_id)
    if lock is None:
        lock = asyncio.Lock()
        _mm_locks[mindmap_id] = lock
    return lock


def _collect_node_ids(node: dict[str, Any] | None) -> set[str]:
    """递归收集树中全部节点 id。"""
    ids: set[str] = set()
    if not isinstance(node, dict):
        return ids
    if node.get("id"):
        ids.add(str(node["id"]))
    for c in node.get("children") or []:
        ids |= _collect_node_ids(c)
    return ids


def sanitize_settings(settings: Any, root: dict[str, Any] | None) -> dict[str, Any]:
    """服务端校验 settings.cross_links（跨分支连线）：
    仅保留两端节点都存在于树中的连线、按 (source, target) 去重、禁自环、上限 200 条。
    其余 settings 字段原样保留。"""
    if not isinstance(settings, dict):
        return {}
    links = settings.get("cross_links")
    if not isinstance(links, list):
        return settings
    node_ids = _collect_node_ids(root)
    seen: set[tuple[str, str]] = set()
    clean: list[dict[str, Any]] = []
    for link in links:
        if not isinstance(link, dict) or len(clean) >= 200:
            continue
        # 前端实际字段为 sourceId/targetId；兼容 source/target 别名
        src = str(link.get("sourceId") or link.get("source") or "").strip()
        tgt = str(link.get("targetId") or link.get("target") or "").strip()
        if not src or not tgt or src == tgt:
            continue  # 自环与空端点丢弃
        if node_ids and (src not in node_ids or tgt not in node_ids):
            continue  # 指向不存在节点的悬空连线丢弃
        key = (src, tgt)
        if key in seen:
            continue
        seen.add(key)
        clean.append(link)
    return {**settings, "cross_links": clean}


async def update_mindmap(db: AsyncSession, mindmap_id: str, data: MindMapUpdate) -> MindMap | None:
    async with _mm_lock(mindmap_id):
        mm = await db.get(MindMap, mindmap_id)
        if not mm:
            return None
        if data.title is not None:
            mm.title = data.title.strip() or mm.title
        if data.topic is not None:
            mm.topic = data.topic.strip()
        if data.root is not None:
            mm.root = normalize_node(
                data.root if isinstance(data.root, dict) else data.root.model_dump(),
                mm.title
            )
        if data.settings is not None:
            merged = {**(mm.settings or {}), **data.settings}
            mm.settings = sanitize_settings(merged, mm.root)
        # 编辑时间戳（v0.5.8 全量体检 P1-5）：pull 合并的「新者胜」护栏依赖本地
        # 写路径可靠刷新 updated_at，漏刷会让本地编辑被云端旧快照回退
        mm.updated_at = utcnow_iso()
        await db.commit()
        await db.refresh(mm)
        return mm


async def delete_mindmap(db: AsyncSession, mindmap_id: str) -> bool:
    # 纳入 _mm_lock（v0.5.1 体检 P2）：这是唯一不持锁的导图写路径，
    # 与持锁的「fresh 读树→修改→commit」并发时会插出 UPDATE 0 行 → StaleDataError
    async with _mm_lock(mindmap_id):
        mm = await db.get(MindMap, mindmap_id)
        if not mm:
            return False
        # 删除墓碑（v0.5.8 全量体检 P1-3）：否则云端 upsert-only 快照在下次 pull
        # 把整幅导图原样复活
        await _record_tombstones(db, "mindmap", [mindmap_id])
        await db.delete(mm)
        await db.commit()
        return True


# ==============================================================================
# 4. LLM Agent 一键生成思维导图树 (严格去冒号化，多分支深层展开，接入用户画像)
# ==============================================================================




async def generate_mindmap_tree(
    prompt: str,
    depth: int,
    import_content: str,
    db: AsyncSession,
    content_max_chars: int = 4000,
    discipline: str = "general",
) -> dict[str, Any]:
    """结合用户画像与深度要求，生成多层级纯净思维导图。

    content_max_chars：参考材料截断上限（通用主题 4000；课程链路传更大值）。
    discipline：当前生成所属学科域，盲区注入按学科过滤防串味。
    """
    adapter = await create_adapter_from_settings(db, scene="generation")
    profile_snippet = await format_profile_for_prompt(db, scope=discipline or None)
    system_prompt = render_prompt("mindmap_gen", LEARNER_PROFILE=profile_snippet)

    user_content = f"请围绕以下主题与材料，构建层级深度为 {depth} 层的思维导图：\n\n【核心主题】\n{prompt.strip()}"
    if import_content.strip():
        user_content += f"\n\n【参考材料与长文背景】\n{import_content.strip()[:content_max_chars]}"

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]

    raw = await adapter.chat(messages, stream=False, json_mode=True)
    try:
        parsed = extract_json(raw)
    except Exception as e:  # noqa: BLE001
        # LLM 偶发输出纯文本时回落到默认树，而不是让 500 打断生成流程
        logger.warning("mindmap LLM 输出无法解析为 JSON（%s），使用默认树", e)
        parsed = None

    title = prompt.strip()[:50]
    if isinstance(parsed, dict):
        if parsed.get("title"):
            title = str(parsed["title"]).strip()
        root_data = parsed.get("root") if isinstance(parsed.get("root"), dict) else parsed
        root = normalize_node(root_data, title)
    else:
        root = create_default_tree(title)

    return {"title": title, "root": root}


# 课程材料组装上限：远超通用 import 的 4000 字符，同时防止超长课程撑爆上下文
_COURSE_MATERIAL_MAX_CHARS = 16_000
_CHAPTER_SUMMARY_MAX = 300
_KP_SUMMARY_MAX = 120


def _assemble_course_material(
    outline: list[dict[str, Any]],
    chapters: list[dict[str, str]],
    kps_by_chapter: dict[int, list[dict[str, str]]],
    include_details: bool,
) -> str:
    """把课程大纲、章节摘要与知识点组装为结构化文本材料。

    outline: [{index, title, points}]; chapters: [{index, title, summary, done}]
    kps_by_chapter: {chapter_index: [{title, summary}]}
    """
    lines: list[str] = ["【课程大纲】"]

    for item in outline:
        idx = item.get("index")
        title = str(item.get("title") or "").strip()
        lines.append(f"第{idx}章 {title}" if idx is not None else title)
        for p in item.get("points") or []:
            p = str(p).strip()
            if p:
                lines.append(f"  - {p}")

    if include_details:
        summary_lines: list[str] = []
        for ch in chapters:
            if not ch.get("done"):
                continue
            summary = (ch.get("summary") or "").strip()
            if summary:
                summary_lines.append(
                    f"第{ch['index']}章 {ch['title']}：{summary[:_CHAPTER_SUMMARY_MAX]}"
                )
        if summary_lines:
            lines.append("")
            lines.append("【各章内容摘要】")
            lines.extend(summary_lines)

        kp_lines: list[str] = []
        for idx in sorted(kps_by_chapter):
            items = kps_by_chapter[idx]
            if not items:
                continue
            kp_lines.append(f"第{idx}章知识点：")
            for kp in items:
                line = f"  • {kp['title']}"
                if kp.get("summary"):
                    line += f" —— {kp['summary'][:_KP_SUMMARY_MAX]}"
                kp_lines.append(line)
        if kp_lines:
            lines.append("")
            lines.append("【核心知识点】")
            lines.extend(kp_lines)

    material = "\n".join(lines)
    if len(material) > _COURSE_MATERIAL_MAX_CHARS:
        material = material[:_COURSE_MATERIAL_MAX_CHARS] + "\n…（材料过长已截断）"
    return material


async def generate_mindmap_from_course(
    db: AsyncSession,
    course_id: str,
    depth: int,
    include_details: bool = True,
) -> dict[str, Any]:
    """根据课程大纲 + 已生成章节摘要与知识点，一键生成关联该课程的结构化思维导图。

    返回 {"title", "root", "course"}；课程不存在时抛 LookupError。
    """
    from app.models.course import Course
    from app.models.document import Document
    from app.models.knowledge_point import KnowledgePoint

    course = await db.get(Course, course_id)
    if course is None:
        raise LookupError("课程不存在")

    outline: list[dict[str, Any]] = []
    if course.outline:
        try:
            parsed_outline = json.loads(course.outline)
            if isinstance(parsed_outline, list):
                outline = [o for o in parsed_outline if isinstance(o, dict)]
            else:
                logger.warning("课程 %s outline 非数组，按空大纲处理", course.id)
        except Exception:  # noqa: BLE001
            logger.warning("课程 %s outline 解析失败，按空大纲处理", course.id)
            outline = []

    docs = (
        await db.scalars(
            select(Document)
            .where(Document.course_id == course.id)
            .order_by(Document.chapter_index)
        )
    ).all()

    chapters = [
        {
            "index": d.chapter_index,
            "title": d.title,
            "summary": d.summary or "",
            "done": d.status == "done",
        }
        for d in docs
    ]

    # 知识点仅取已生成完成章节的：failed/generating 章节的上一版 KP 是陈旧数据，
    # 与摘要的 done 过滤口径保持一致
    done_doc_ids = [d.id for d in docs if d.status == "done"]
    kps_by_chapter: dict[int, list[dict[str, str]]] = {}
    if include_details and done_doc_ids:
        doc_idx = {d.id: d.chapter_index for d in docs}
        kps = (
            await db.scalars(
                select(KnowledgePoint).where(KnowledgePoint.document_id.in_(done_doc_ids))
            )
        ).all()
        for kp in kps:
            kps_by_chapter.setdefault(doc_idx.get(kp.document_id, 0), []).append(
                {"title": kp.title, "summary": kp.summary or ""}
            )

    material = _assemble_course_material(outline, chapters, kps_by_chapter, include_details)
    clean_mat = material.strip()
    if not clean_mat or clean_mat == "【课程大纲】":
        raise ValueError("课程大纲为空且无可用的章节内容，暂无法生成思维导图")

    prompt = f"{course.title}" + (f"（{course.topic[:80]}）" if (course.topic or "").strip() else "")
    res = await generate_mindmap_tree(
        prompt=prompt,
        depth=depth,
        import_content=material,
        db=db,
        content_max_chars=_COURSE_MATERIAL_MAX_CHARS,
        discipline=discipline_for_course(course),
    )
    res["course"] = course
    return res


# ==============================================================================
# 5. 导图伴学 Agent 对话服务 (自然语言指令驱动节点增删改)
# ==============================================================================

MINDMAP_AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "add_nodes",
            "description": "向思维导图中指定父节点追加一个或多个子分支概念节点",
            "parameters": {
                "type": "object",
                "properties": {
                    "parent_id": {"type": "string", "description": "目标父节点的 ID"},
                    "nodes": {
                        "type": "array",
                        "description": "要添加的子节点列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "精炼概念标题（绝不包含冒号）"},
                                "summary": {"type": "string", "description": "概念简明要点说明"}
                            },
                            "required": ["title"]
                        }
                    }
                },
                "required": ["parent_id", "nodes"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "delete_nodes",
            "description": "从思维导图中删除指定的一个或多个分支节点及其全部子孙节点",
            "parameters": {
                "type": "object",
                "properties": {
                    "node_ids": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "要删除的节点 ID 列表"
                    }
                },
                "required": ["node_ids"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "update_node",
            "description": "重命名或更新某个节点的标题或要点说明",
            "parameters": {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "要修改的节点 ID"},
                    "title": {"type": "string", "description": "修改后的概念标题（绝不包含冒号）"},
                    "summary": {"type": "string", "description": "修改后的要点说明"}
                },
                "required": ["node_id"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "expand_branch",
            "description": "对某个节点进行深度多级扩展，补充丰富的下级子概念与实现细节",
            "parameters": {
                "type": "object",
                "properties": {
                    "node_id": {"type": "string", "description": "需要深度展开的节点 ID"},
                    "sub_branches": {
                        "type": "array",
                        "description": "多级子分支列表",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "概念名"},
                                "summary": {"type": "string", "description": "说明"},
                                "children": {
                                    "type": "array",
                                    "items": {"type": "object"},
                                    "description": "更深层孙分支"
                                }
                            },
                            "required": ["title"]
                        }
                    }
                },
                "required": ["node_id", "sub_branches"]
            }
        }
    }
]


MINDMAP_CONFIRM_TIMEOUT_SECONDS = 180
# 导图 delete_nodes 确认队列：mindmap_id -> deque[(future, confirm_seq)]
_pending_mindmap_confirms: dict[str, deque[tuple[asyncio.Future[bool], int]]] = {}


def resolve_mindmap_tool_confirm(
    mindmap_id: str, approve: bool, confirm_seq: int | None = None
) -> bool:
    """落学员对导图 delete_nodes 删除操作的确认决定。"""
    q = _pending_mindmap_confirms.get(mindmap_id)
    if not q:
        return False
    entry = None
    if confirm_seq is not None:
        for item in q:
            if item[1] == confirm_seq:
                entry = item
                break
        if entry is None:
            return False
    else:
        entry = q[0]
    fut, _seq = entry
    if fut.done():
        return False
    fut.set_result(bool(approve))
    with contextlib.suppress(ValueError):
        q.remove(entry)
    if not q:
        _pending_mindmap_confirms.pop(mindmap_id, None)
    return True


async def _wait_mindmap_delete_confirm(mindmap_id: str, seq: int) -> bool:
    fut: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    entry = (fut, int(seq))
    _pending_mindmap_confirms.setdefault(mindmap_id, deque()).append(entry)
    try:
        return await asyncio.wait_for(fut, timeout=MINDMAP_CONFIRM_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        logger.info("导图删除确认超时（mindmap=%s seq=%s），已跳过", mindmap_id, seq)
        return False
    finally:
        q = _pending_mindmap_confirms.get(mindmap_id)
        if q is not None:
            with contextlib.suppress(ValueError):
                q.remove(entry)
            if not q:
                _pending_mindmap_confirms.pop(mindmap_id, None)


def _apply_mindmap_agent_op(
    root: dict[str, Any], fname: str, fargs: dict[str, Any], selected_node_id: str | None
) -> tuple[bool, str]:
    """在指定树上执行单个导图 Agent 工具操作，返回 (是否改变树, 失败说明)。"""
    if fname == "add_nodes":
        pid = fargs.get("parent_id") or selected_node_id or root.get("id")
        nodes = fargs.get("nodes") or []
        if not nodes:
            return False, "nodes 列表为空"
        if add_nodes_to_parent(root, pid, nodes):
            return True, ""
        return False, f"未找到父节点 {pid}"
    if fname == "delete_nodes":
        nids = fargs.get("node_ids") or []
        deleted = [nid for nid in nids if delete_node_from_tree(root, nid)]
        if deleted:
            return True, ""
        return False, f"未找到待删节点：{nids}"
    if fname == "update_node":
        nid = fargs.get("node_id")
        target = find_node(root, nid)
        if target:
            if fargs.get("title"):
                target["title"] = clean_title(fargs["title"])
            if "summary" in fargs:
                raw_summary = fargs["summary"]
                target["summary"] = "" if raw_summary is None else str(raw_summary)
            return True, ""
        return False, f"未找到节点 {nid}"
    if fname == "expand_branch":
        nid = fargs.get("node_id") or selected_node_id
        sub_branches = fargs.get("sub_branches") or []
        if not sub_branches:
            return False, "sub_branches 列表为空"
        if add_nodes_to_parent(root, nid, sub_branches):
            return True, ""
        return False, f"未找到节点 {nid}"
    return False, f"未注册的工具：{fname}"


def _format_tree_outline_for_agent(node: dict[str, Any], level: int = 0) -> str:
    """为 Agent 提示词生成紧凑的树大纲带 ID 映射。"""
    indent = "  " * level
    nid = node.get("id", "")
    title = node.get("title", "")
    summary = f" - {node['summary']}" if node.get("summary") else ""
    lines = [f"{indent}* [{nid}] {title}{summary}"]
    for c in node.get("children") or []:
        lines.append(_format_tree_outline_for_agent(c, level + 1))
    return "\n".join(lines)


async def stream_mindmap_agent(
    mindmap: MindMap,
    user_message: str,
    selected_node_id: str | None,
    history: list[dict[str, str | None]] | None = None,
    *,
    db: AsyncSession,
    confirm_delete: Any = None,
    max_tool_steps: int = 3,
) -> AsyncIterator[dict[str, Any]]:
    """
    思维导图伴学 Agent：
    原生流式多步 Tool Calling（最多 3 步），delete_nodes 须经确认卡放行，
    并在网关不兼容 tool 消息历史时自动折叠降级。
    """
    from app.services.agent_tools.runner import _flatten_tool_history
    from app.services.llm.errors import LLMAuthError, LLMConnectionError, LLMRateLimitError

    adapter = await create_adapter_from_settings(db, scene="chat")
    profile_snippet = await format_profile_for_prompt(db, scope=await discipline_for_course_id(db, mindmap.course_id))
    outline = _format_tree_outline_for_agent(mindmap.root)

    focus_hint = ""
    if selected_node_id:
        target = find_node(mindmap.root, selected_node_id)
        if target:
            focus_hint = f"\n当前用户在画布上选中的焦点节点为：[{selected_node_id}] {target.get('title')}"

    system_prompt = render_prompt(
        "mindmap_agent",
        MAP_TITLE=mindmap.title,
        OUTLINE=outline,
        FOCUS_HINT=focus_hint,
        LEARNER_PROFILE=profile_snippet,
    )

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_prompt},
    ]

    if history:
        budget = 8000
        picked: list[dict[str, str]] = []
        for h in reversed(history):
            if len(picked) >= 20 or budget <= 0:
                break
            role = h.get("role")
            content = h.get("content")
            if role not in ("user", "assistant") or not content:
                continue
            text = content.strip()
            if not text:
                continue
            if len(text) > budget:
                text = text[:budget]
            budget -= len(text)
            picked.append({"role": role, "content": text})
        picked.reverse()
        messages.extend(picked)

    messages.append({"role": "user", "content": user_message})

    tree_changed = False
    confirm_seq = 0
    confirm_cb = confirm_delete or (lambda seq: _wait_mindmap_delete_confirm(mindmap.id, seq))

    for step in range(max_tool_steps):
        step_content = ""
        step_tool_calls: list[dict[str, Any]] = []
        step_emitted_delta = False

        try:
            event_stream = adapter.stream_chat_with_tools(messages, tools=MINDMAP_AGENT_TOOLS)
            try:
                async for ev in event_stream:
                    if ev.get("type") == "delta" and ev.get("text"):
                        step_emitted_delta = True
                        yield ev
                    elif ev.get("type") == "message_end":
                        step_content = str(ev.get("content") or "")
                        step_tool_calls = list(ev.get("tool_calls") or [])
            finally:
                with contextlib.suppress(Exception):
                    await event_stream.aclose()
        except (LLMAuthError, LLMRateLimitError, LLMConnectionError):
            raise
        except Exception as e:
            if step == 0 and not step_emitted_delta:
                logger.warning("MindMap agent stream tool call error, falling back to direct chat: %s", e)
                stream = await adapter.chat(messages, stream=True)
                try:
                    async for chunk in stream:
                        if chunk:
                            yield {"type": "delta", "text": chunk}
                finally:
                    with contextlib.suppress(Exception):
                        await stream.aclose()
                yield {"type": "done", "tree": mindmap.root if tree_changed else None}
                return
            raise

        if not step_tool_calls:
            yield {"type": "done", "tree": mindmap.root if tree_changed else None}
            return

        messages.append({
            "role": "assistant",
            "content": step_content,
            "tool_calls": step_tool_calls,
        })

        ops: list[dict[str, Any]] = []
        step_changed = False
        for tc in step_tool_calls:
            fn_info = tc.get("function") or {}
            fname = str(fn_info.get("name") or "")
            raw_args = fn_info.get("arguments")
            try:
                fargs = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                if not isinstance(fargs, dict):
                    fargs = {}
            except Exception:
                fargs = {}

            if fname == "delete_nodes":
                node_ids = fargs.get("node_ids") or []
                titles = []
                for nid in node_ids[:6]:
                    nd = find_node(mindmap.root, str(nid))
                    titles.append(nd.get("title", str(nid)) if nd else str(nid))
                summary = f"将删除 {len(node_ids)} 个节点及其子分支：" + "、".join(titles)
                confirm_seq += 1
                yield {
                    "type": "tool_call",
                    "name": fname,
                    "args": fargs,
                    "needs_confirm": True,
                    "confirm_seq": confirm_seq,
                    "summary": summary,
                }
                allowed = await confirm_cb(confirm_seq)
                if not allowed:
                    outcome = {"name": fname, "success": False, "detail": "学员未授权删除"}
                    yield {"type": "tool_result", **outcome}
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.get("id") or "",
                        "content": json.dumps(outcome, ensure_ascii=False),
                    })
                    continue
            else:
                yield {"type": "tool_call", "name": fname, "args": fargs}

            op_ok, op_detail = _apply_mindmap_agent_op(mindmap.root, fname, fargs, selected_node_id)
            if op_ok:
                step_changed = True
                ops.append({"name": fname, "args": fargs})
            outcome = {"name": fname, "success": op_ok}
            if op_detail:
                outcome["detail"] = op_detail
            yield {"type": "tool_result", **outcome}
            messages.append({
                "role": "tool",
                "tool_call_id": tc.get("id") or "",
                "content": json.dumps(outcome, ensure_ascii=False),
            })

        if step_changed:
            from app.core.db import async_session_factory

            persisted = False
            replay_failed = False
            try:
                async with _mm_lock(mindmap.id):
                    async with async_session_factory() as fresh_db:
                        fresh = await fresh_db.get(MindMap, mindmap.id)
                        if fresh is not None:
                            for op in ops:
                                op_ok, _detail = _apply_mindmap_agent_op(
                                    fresh.root, op["name"], op["args"], selected_node_id
                                )
                                if not op_ok:
                                    replay_failed = True
                            fresh.root = normalize_node(fresh.root, fresh.title)
                            fresh.settings = sanitize_settings(fresh.settings, fresh.root)
                            fresh.updated_at = utcnow_iso()
                            await fresh_db.commit()
                            mindmap.root = fresh.root
                            persisted = True
            except Exception:
                logger.exception("Agent 树修改持久化失败: mindmap=%s", mindmap.id)
            if persisted and replay_failed:
                yield {
                    "type": "error",
                    "detail": "部分修改因导图刚被其他操作改动而未能全部生效，已保留可生效的部分",
                }
            if persisted:
                tree_changed = True
                yield {"type": "tree_update", "tree": mindmap.root}
            else:
                yield {
                    "type": "error",
                    "detail": "Agent 已理解指令，但保存导图失败，请稍后重试（当前修改未落库）",
                }

    # 步数耗尽后强制收束最终说明：显式 tool_choice="none"；不兼容则折叠历史降级
    yielded_any = False
    try:
        final_stream = adapter.stream_chat_with_tools(
            messages, tools=MINDMAP_AGENT_TOOLS, tool_choice="none"
        )
        try:
            async for ev in final_stream:
                if ev.get("type") == "delta" and ev.get("text"):
                    yielded_any = True
                    yield ev
        finally:
            with contextlib.suppress(Exception):
                await final_stream.aclose()
    except Exception:
        if yielded_any:
            raise

    if not yielded_any:
        stream = await adapter.chat(_flatten_tool_history(messages), stream=True)
        try:
            async for chunk in stream:
                if chunk:
                    yield {"type": "delta", "text": chunk}
        finally:
            with contextlib.suppress(Exception):
                await stream.aclose()

    yield {"type": "done", "tree": mindmap.root if tree_changed else None}


# ==============================================================================
# 6. 节点深度剖析生成与节点专属问答 (接入画像)
# ==============================================================================

async def stream_node_detail(
    mindmap: MindMap,
    node_id: str,
    instruction: str,
    db: AsyncSession,
) -> AsyncIterator[dict[str, Any]]:
    """为特定节点结合其上下文路径与学习者画像，生成详尽深入的 Markdown 知识拆解。"""
    node = find_node(mindmap.root, node_id)
    if not node:
        yield {"type": "error", "detail": "节点不存在"}
        return

    path = get_node_path(mindmap.root, node_id) or [node.get("title", "")]
    path_str = " > ".join(path)
    adapter = await create_adapter_from_settings(db, scene="generation")
    profile_snippet = await format_profile_for_prompt(db, scope=await discipline_for_course_id(db, mindmap.course_id))

    instruction_line = f"- 特别要求：{instruction.strip()}" if instruction.strip() else ""
    prompt = render_prompt(
        "mindmap_node_detail",
        NODE_TITLE=node.get("title", ""),
        NODE_PATH=path_str,
        NODE_SUMMARY=node.get("summary") or "（暂无）",
        EXTRA_INSTRUCTION=instruction_line,
        LEARNER_PROFILE=profile_snippet,
    )

    messages = [
        {"role": "system", "content": "你是一个善于深入剖析概念本质的高级伴学导师。"},
        {"role": "user", "content": prompt},
    ]

    full_text = ""
    stream = await adapter.chat(messages, stream=True)
    try:
        async for chunk in stream:
            if chunk:
                full_text += chunk
                yield {"type": "delta", "text": chunk}
    finally:
        try:
            await stream.aclose()
        except Exception:
            pass

    # 结果持久化：流式生成可能持续数十秒，期间画布编辑/Agent 指令可能已更新库中树。
    # 用全新短会话重新加载最新树，仅改写目标节点的 detail 字段，避免旧内存树整列覆盖造成丢更新。
    from app.core.db import async_session_factory

    persisted = False
    try:
        async with _mm_lock(mindmap.id):
            async with async_session_factory() as fresh_db:
                fresh = await fresh_db.get(MindMap, mindmap.id)
                if fresh is not None:
                    target = find_node(fresh.root, node_id)
                    if target is not None:
                        target["detail"] = full_text.strip()
                        fresh.root = normalize_node(fresh.root, fresh.title)
                        # 节点详情回写同样刷新新者胜时间戳（P1-5 同口径）
                        fresh.updated_at = utcnow_iso()
                        await fresh_db.commit()
                        persisted = True
    except Exception:
        logger.exception("节点详情持久化失败: mindmap=%s node=%s", mindmap.id, node_id)

    yield {"type": "done", "detail": full_text.strip(), "node_id": node_id, "persisted": persisted}


async def stream_node_qa(
    mindmap: MindMap,
    node_id: str,
    question: str,
    history: list[dict[str, str]],
    db: AsyncSession,
) -> AsyncIterator[dict[str, Any]]:
    """针对思维导图中的特定节点展开专注对话问答。"""
    node = find_node(mindmap.root, node_id)
    if not node:
        yield {"type": "error", "detail": "节点不存在"}
        return

    path = get_node_path(mindmap.root, node_id) or [node.get("title", "")]
    path_str = " > ".join(path)
    adapter = await create_adapter_from_settings(db, scene="chat")
    profile_snippet = await format_profile_for_prompt(db, scope=await discipline_for_course_id(db, mindmap.course_id))

    system_prompt = render_prompt(
        "mindmap_node_qa",
        MAP_TITLE=mindmap.title,
        NODE_TITLE=node.get("title", ""),
        NODE_PATH=path_str,
        NODE_SUMMARY=node.get("summary") or "（无）",
        NODE_DETAIL=node.get("detail") or "（暂无详细解析）",
        LEARNER_PROFILE=profile_snippet,
    )

    messages = [{"role": "system", "content": system_prompt}]
    for h in history[-8:]:
        role = h.get("role")
        content = h.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})

    messages.append({"role": "user", "content": question.strip()})

    stream = await adapter.chat(messages, stream=True)
    try:
        async for chunk in stream:
            if chunk:
                yield {"type": "delta", "text": chunk}
    finally:
        try:
            await stream.aclose()
        except Exception:
            pass

    yield {"type": "done"}


async def seed_sample_mindmap(db: AsyncSession) -> None:
    """初次启动播种示例思维导图（若库中没有任何导图且未播种过）。"""
    from app.core.config import settings

    flag_file = settings.data_dir / ".sample_mindmap_seeded"
    if flag_file.exists():
        return

    # 检查数据库是否已有导图
    stmt = select(MindMap).limit(1)
    res = await db.execute(stmt)
    if res.scalars().first():
        try:
            flag_file.touch(exist_ok=True)
        except OSError:
            pass
        return

    sample_tree = {
        "id": "node_root",
        "title": "计算机系统与现代软件架构",
        "summary": "从底层硬件底座到上层分布式软件工程的完整知识图谱",
        "detail": "# 计算机系统与现代软件架构全景\n\n本导图是 LearnFlow 预置的示例思维导图，涵盖计算机体系、操作系统、网络传输与软件架构核心基石。\n\n你可以：\n- 点击任意节点在右侧抽屉查看或生成详细知识剖析\n- 打开「🧠 伴学 Agent」下达自然语言指令增删改导图\n- 点击节点悬浮的「＋」或「🗑️」自由拓展定制",
        "collapsed": False,
        "children": [
            {
                "id": new_node_id(),
                "title": "计算机体系底座",
                "summary": "硬件与体系结构基石",
                "detail": "计算机体系结构关注硬件组件的组织和互连，构成了所有软件系统运行的物理底座。",
                "collapsed": False,
                "children": [
                    {
                        "id": new_node_id(),
                        "title": "CPU流水线与乱序执行",
                        "summary": "指令级并行与分支预测",
                        "detail": "### CPU 流水线\n现代处理器通过将指令执行拆分为取指、译码、执行、访存、写回等多级流水线，配合分支预测器与乱序执行引擎，大幅提升每时钟周期指令数（IPC）。",
                        "children": [],
                    },
                    {
                        "id": new_node_id(),
                        "title": "多级缓存体系与局部性",
                        "summary": "L1/L2/L3 与时间/空间局部性",
                        "detail": "### 内存层次体系\n利用时间局部性和空间局部性原理，现代 CPU 构筑了寄存器、L1、L2、L3 高速缓存与主存的层次结构，以缓解主存访问延迟的物理瓶颈。",
                        "children": [],
                    },
                    {
                        "id": new_node_id(),
                        "title": "虚拟内存与页表机制",
                        "summary": "地址翻译与TLB快表",
                        "detail": "### 虚拟内存\n通过 MMU（内存管理单元）将进程的虚拟地址映射至物理内存页，实现内存空间隔离、安全保护与惰性按需换页机制。",
                        "children": [],
                    },
                ],
            },
            {
                "id": new_node_id(),
                "title": "操作系统核心",
                "summary": "资源管理与抽象调度",
                "detail": "操作系统作为底层硬件与上层应用之间的软件中介，承担 CPU 调度、内存隔离与设备抽象三大支柱。",
                "collapsed": False,
                "children": [
                    {
                        "id": new_node_id(),
                        "title": "进程与线程并发模型",
                        "summary": "上下文切换与状态机",
                        "detail": "### 进程与线程\n- **进程**：资源分配与保护的独立基本单位。\n- **线程**：CPU 调度与指令执行的最小单位，共享所属进程的堆区与代码段，拥有独立的栈和寄存器上下文。",
                        "children": [],
                    },
                    {
                        "id": new_node_id(),
                        "title": "进程间通信机制",
                        "summary": "管道、共享内存与消息队列",
                        "detail": "### IPC 机制\n涵盖匿名管道、命名管道、UNIX域套接字、共享内存与信号量同步，其中共享内存拥有极高的吞吐性能但需要锁配合。",
                        "children": [],
                    },
                    {
                        "id": new_node_id(),
                        "title": "虚拟文件系统与PageCache",
                        "summary": "VFS与脏页回写",
                        "detail": "### VFS 与页缓存\nLinux 通过 VFS 为各种文件系统提供统一 API，结合内核 PageCache 缓存磁盘块，大幅减少机械磁盘或闪存的物理 I/O 次数。",
                        "children": [],
                    },
                ],
            },
            {
                "id": new_node_id(),
                "title": "网络协议与通信",
                "summary": "端到端可靠互联",
                "detail": "网络协议栈负责异构网络节点间的数据封装、路由寻址与端到端可靠性保证。",
                "collapsed": False,
                "children": [
                    {
                        "id": new_node_id(),
                        "title": "TCP可靠传输机制",
                        "summary": "三次握手、滑动窗口与拥塞控制",
                        "detail": "### TCP 核心机制\n基于序列号、确认应答、超时重传、滑动窗口流量控制以及慢启动/拥塞避免机制，提供面向连接的字节流可靠传输保障。",
                        "children": [],
                    },
                    {
                        "id": new_node_id(),
                        "title": "HTTP应用层协议演进",
                        "summary": "HTTP/1.1管道、HTTP/2多路复用与HTTP/3",
                        "detail": "### HTTP 协议演进\n- HTTP/1.1：长连接与文本报文\n- HTTP/2：二进制分帧与单一连接多路复用\n- HTTP/3：基于 UDP 的 QUIC 协议，从根本上解决 TCP 线头阻塞问题",
                        "children": [],
                    },
                ],
            },
            {
                "id": new_node_id(),
                "title": "现代分布式架构",
                "summary": "高可用与扩展性设计",
                "detail": "应对海量请求与海量数据的高并发架构设计原则与中间件技术栈。",
                "collapsed": False,
                "children": [
                    {
                        "id": new_node_id(),
                        "title": "分层缓存与一致性",
                        "summary": "本地缓存、Redis与双写一致策略",
                        "detail": "### 缓存架构\n使用分布式缓存抗住读流量，配合 Cache-Aside（旁路缓存）与延迟双删保证数据最终一致性。",
                        "children": [],
                    },
                    {
                        "id": new_node_id(),
                        "title": "异步解耦与消息队列",
                        "summary": "削峰填谷与发布订阅",
                        "detail": "### 消息队列\n通过 Kafka / RocketMQ 实现系统间强解耦、大促流量削峰填谷，以及跨服务事件驱动最终一致性事务。",
                        "children": [],
                    },
                ],
            },
        ],
    }

    sample_map = MindMap(
        title="计算机系统与现代软件架构",
        topic="计算机科学与软件工程",
        root=sample_tree,
        settings={"layout": "lr", "zoom": 1},
    )
    db.add(sample_map)
    await db.commit()
    try:
        flag_file.touch(exist_ok=True)
    except OSError:
        pass

