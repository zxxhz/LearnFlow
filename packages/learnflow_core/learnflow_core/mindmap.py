"""思维导图树结构纯逻辑（桌面/云端共享的约束与解析实现）。"""
from __future__ import annotations

import json
import re
import uuid
from typing import Any

MINDMAP_SOURCES = ("manual", "import", "generate", "course")
MAX_TREE_DEPTH = 30


def new_node_id() -> str:
    return f"node_{uuid.uuid4().hex[:10]}"


def clean_title(title: str) -> str:
    """清理节点标题：剥离列表/层级序号前缀与通用引导语冒号前缀。"""
    t = str(title or "").strip()
    t = re.sub(r"^(?:\d+(?:\.\d+)+\s*|\d+[.、)．]\s*|[-*+•]\s+)+", "", t)
    t = re.sub(r"^[.、\s]+", "", t).strip()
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
        m = re.match(r"^([^:：]{2,14})\s*:\s+(.{2,})$", t)
        if m and "::" not in t and not t.startswith(("http", "https")):
            t = m.group(2).strip()
    return t or "未命名概念"


def count_nodes(node: dict[str, Any] | None) -> int:
    if not node or not isinstance(node, dict):
        return 0
    count = 1
    children = node.get("children") or []
    if isinstance(children, list):
        for c in children:
            count += count_nodes(c)
    return count


def normalize_node(
    node: dict[str, Any], default_title: str = "中心主题", _depth: int = 0
) -> dict[str, Any]:
    if _depth > MAX_TREE_DEPTH:
        raise ValueError(f"思维导图层级超过上限（最多 {MAX_TREE_DEPTH} 层）")
    if not isinstance(node, dict):
        return {
            "id": new_node_id(),
            "title": default_title,
            "summary": "",
            "detail": "",
            "children": [],
            "collapsed": False,
        }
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
    if not root or not isinstance(root, dict):
        return None
    if root.get("id") == node_id:
        return root
    for c in root.get("children") or []:
        found = find_node(c, node_id)
        if found:
            return found
    return None


def get_node_path(
    root: dict[str, Any], target_id: str, path: list[str] | None = None
) -> list[str] | None:
    if path is None:
        path = []
    current_path = path + [str(root.get("title", ""))]
    if root.get("id") == target_id:
        return current_path
    for c in root.get("children") or []:
        p = get_node_path(c, target_id, current_path)
        if p:
            return p
    return None


def delete_node_from_tree(root: dict[str, Any], target_id: str) -> bool:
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


def add_nodes_to_parent(
    root: dict[str, Any], parent_id: str, new_nodes: list[dict[str, Any]]
) -> bool:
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
    root_title = clean_title(title)
    return {
        "id": "node_root",
        "title": root_title,
        "summary": "核心知识全景概览",
        "detail": (
            f"# {root_title}\n\n点击右上角「💡 AI Agent 深入生成/解析」即可结合学习画像生成本节点的深度阐述。"
        ),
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


def parse_markdown_to_tree(text: str, default_title: str = "") -> dict[str, Any]:
    lines = [line.rstrip() for line in str(text or "").strip().splitlines() if line.strip()]
    if not lines:
        return create_default_tree(default_title or "空白思维导图")
    items: list[tuple[int, str, str]] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("<!--"):
            continue
        level = 0
        title = ""
        summary = ""
        h_match = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if h_match:
            level = len(h_match.group(1))
            raw_content = h_match.group(2).strip()
        else:
            leading_spaces = len(line) - len(line.lstrip(" "))
            indent_level = max(1, leading_spaces // 2 + 1)
            list_match = re.match(r"^[\-\*\+\d\.]+\s+(.*)$", stripped)
            if list_match:
                level = indent_level + 1
                raw_content = list_match.group(1).strip()
            else:
                level = indent_level + 1
                raw_content = stripped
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
    root_title = items[0][1] or default_title or "导入思维导图"
    root: dict[str, Any] = {
        "id": "node_root",
        "title": root_title,
        "summary": items[0][2],
        "detail": "",
        "children": [],
        "collapsed": False,
    }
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
        while len(stack) > 1 and stack[-1][0] >= level:
            stack.pop()
        parent_node = stack[-1][1]
        parent_node["children"].append(new_node)
        stack.append((level, new_node))
    return normalize_node(root)


def export_tree_to_markdown(node: dict[str, Any], level: int = 0) -> str:
    indent = "  " * level
    title = str(node.get("title", ""))
    summary = str(node.get("summary", ""))
    line = f"{indent}- {title}"
    if summary:
        line += f" ({summary})"
    lines = [line]
    for child in node.get("children") or []:
        lines.append(export_tree_to_markdown(child, level + 1))
    return "\n".join(lines)


def collect_node_ids(node: dict[str, Any] | None) -> set[str]:
    ids: set[str] = set()
    if not isinstance(node, dict):
        return ids
    if node.get("id"):
        ids.add(str(node["id"]))
    for c in node.get("children") or []:
        ids |= collect_node_ids(c)
    return ids


def sanitize_settings(settings: Any, root: dict[str, Any] | None) -> dict[str, Any]:
    if not isinstance(settings, dict):
        return {}
    links = settings.get("cross_links")
    if not isinstance(links, list):
        return settings
    node_ids = collect_node_ids(root)
    seen: set[tuple[str, str]] = set()
    clean: list[dict[str, Any]] = []
    for link in links:
        if not isinstance(link, dict) or len(clean) >= 200:
            continue
        src = str(link.get("sourceId") or link.get("source") or "").strip()
        tgt = str(link.get("targetId") or link.get("target") or "").strip()
        if not src or not tgt or src == tgt:
            continue
        if node_ids and (src not in node_ids or tgt not in node_ids):
            continue
        key = (src, tgt)
        if key in seen:
            continue
        seen.add(key)
        clean.append(link)
    return {**settings, "cross_links": clean}


def format_tree_outline_for_agent(node: dict[str, Any], level: int = 0) -> str:
    indent = "  " * level
    nid = node.get("id", "")
    title = node.get("title", "")
    summary = f" - {node['summary']}" if node.get("summary") else ""
    lines = [f"{indent}* [{nid}] {title}{summary}"]
    for c in node.get("children") or []:
        lines.append(format_tree_outline_for_agent(c, level + 1))
    return "\n".join(lines)


def apply_mindmap_agent_op(
    root: dict[str, Any], fname: str, fargs: dict[str, Any], selected_node_id: str | None
) -> tuple[bool, str]:
    if fname == "add_nodes":
        pid = fargs.get("parent_id") or selected_node_id or root.get("id")
        nodes = fargs.get("nodes") or []
        if not isinstance(nodes, list) or not nodes:
            return False, "nodes 列表为空"
        if add_nodes_to_parent(root, str(pid), nodes):
            return True, ""
        return False, f"未找到父节点 {pid}"
    if fname == "delete_nodes":
        nids = fargs.get("node_ids") or []
        if not isinstance(nids, list):
            return False, "node_ids 必须是数组"
        deleted = [nid for nid in nids if delete_node_from_tree(root, str(nid))]
        if deleted:
            return True, ""
        return False, f"未找到待删节点：{nids}"
    if fname == "update_node":
        nid = fargs.get("node_id")
        target = find_node(root, str(nid)) if nid else None
        if target:
            if fargs.get("title"):
                target["title"] = clean_title(str(fargs["title"]))
            if "summary" in fargs:
                raw_summary = fargs["summary"]
                target["summary"] = "" if raw_summary is None else str(raw_summary)
            return True, ""
        return False, f"未找到节点 {nid}"
    if fname == "expand_branch":
        nid = fargs.get("node_id") or selected_node_id
        sub_branches = fargs.get("sub_branches") or []
        if not isinstance(sub_branches, list) or not sub_branches:
            return False, "sub_branches 列表为空"
        if add_nodes_to_parent(root, str(nid), sub_branches):
            return True, ""
        return False, f"未找到节点 {nid}"
    return False, f"未注册的工具：{fname}"


def parse_import_content(
    content: str, fmt: str, title: str
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """解析导入内容，返回 (tree, title, settings)；与桌面 /mindmaps/import 同口径。"""
    raw_content = str(content or "").strip()
    detected_title = str(title or "").strip()
    imported_settings: dict[str, Any] = {}
    tree: dict[str, Any] | None = None
    is_json = False
    if fmt == "json" or (fmt == "auto" and raw_content.startswith("{")):
        try:
            parsed = json.loads(raw_content)
            if isinstance(parsed, dict):
                tree = normalize_node(
                    parsed.get("root") if "root" in parsed else parsed,
                    detected_title or "导入思维导图",
                )
                if not detected_title and parsed.get("title"):
                    detected_title = str(parsed["title"]).strip()
                if isinstance(parsed.get("settings"), dict):
                    imported_settings = parsed["settings"]
                is_json = True
        except json.JSONDecodeError:
            pass
    if not is_json:
        tree = parse_markdown_to_tree(raw_content, detected_title)
    assert tree is not None
    final_title = detected_title or str(tree.get("title") or "导入思维导图")
    tree["title"] = final_title
    return tree, final_title, imported_settings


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
                                "summary": {"type": "string", "description": "概念简明要点说明"},
                            },
                            "required": ["title"],
                        },
                    },
                },
                "required": ["parent_id", "nodes"],
            },
        },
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
                        "description": "要删除的节点 ID 列表",
                    }
                },
                "required": ["node_ids"],
            },
        },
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
                    "summary": {"type": "string", "description": "修改后的要点说明"},
                },
                "required": ["node_id"],
            },
        },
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
                                "children": {"type": "array", "items": {"type": "object"}},
                            },
                            "required": ["title"],
                        },
                    },
                },
                "required": ["node_id", "sub_branches"],
            },
        },
    },
]


__all__ = [
    "MAX_TREE_DEPTH",
    "MINDMAP_AGENT_TOOLS",
    "MINDMAP_SOURCES",
    "add_nodes_to_parent",
    "apply_mindmap_agent_op",
    "clean_title",
    "collect_node_ids",
    "count_nodes",
    "create_default_tree",
    "delete_node_from_tree",
    "export_tree_to_markdown",
    "find_node",
    "format_tree_outline_for_agent",
    "get_node_path",
    "new_node_id",
    "normalize_node",
    "parse_import_content",
    "parse_markdown_to_tree",
    "sanitize_settings",
]
