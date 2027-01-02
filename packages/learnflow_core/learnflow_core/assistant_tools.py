"""云端 AI 助教工具协议（共享纯逻辑，不依赖桌面或云端数据库模块）。

只定义明确允许的云端学习工具：读工具与需学员确认卡放行的写工具。
刻意不包含代码执行、函数绘图、思维导图、备份、同步、应用更新等桌面/系统能力。
"""
from __future__ import annotations

import json
from typing import Any


def _fn(
    name: str,
    description: str,
    properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
) -> dict[str, Any]:
    params: dict[str, Any] = {"type": "object", "properties": properties or {}}
    if required:
        params["required"] = required
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": params,
        },
    }


_CLOUD_TOOL_SCHEMAS: list[dict[str, Any]] = [
    _fn(
        "inspect_exercise",
        "查询特定练习题的题面任务、提示信息和参考实现（未通过场景自动隐藏参考答案）。",
        {"exercise_id": {"type": "string", "description": "练习题 ID"}},
        ["exercise_id"],
    ),
    _fn(
        "lookup_learned_section",
        "检索学员已学过的课程章节原文片段（按章节标题/知识点标题/正文关键词匹配）。",
        {"keyword": {"type": "string", "description": "检索关键词，如知识点名、章节标题或术语"}},
        ["keyword"],
    ),
    _fn(
        "lookup_past_mistakes",
        "检索学员以前做错的课程练习与题库错题（按题目标题/题面/作答内容关键词匹配）。",
        {"keyword": {"type": "string", "description": "检索关键词"}},
        ["keyword"],
    ),
    _fn(
        "search_learned_content",
        "全文检索所有已学讲义内容，用于回答「我之前在哪学过XX」类问题。",
        {"query": {"type": "string", "description": "检索词，可含多个空格分隔的关键词"}},
        ["query"],
    ),
    _fn(
        "list_courses",
        "查看学员的全部课程列表（含每章生成进度）。",
        {},
    ),
    _fn(
        "get_course_detail",
        "查看某门课程的章节清单与状态。",
        {"course_id": {"type": "string", "description": "课程 ID"}},
        ["course_id"],
    ),
    _fn(
        "read_document",
        "阅读某章讲义正文（含小节目录），可只读某个小节。",
        {
            "document_id": {"type": "string", "description": "章节文档 ID"},
            "section_id": {"type": "string", "description": "可选：只读某个小节"},
        },
        ["document_id"],
    ),
    _fn(
        "list_exercises",
        "查看某章的闯关练习列表与学员作答状态。",
        {"document_id": {"type": "string", "description": "章节文档 ID"}},
        ["document_id"],
    ),
    _fn(
        "list_wrong_questions",
        "查看错题本：最近一次作答未通过的闯关练习（跨课程）。",
        {},
    ),
    _fn(
        "get_study_report",
        "查看学习报告：各课程章节进度、薄弱知识点、学习时长与 Token 用量。",
        {},
    ),
    _fn(
        "get_learner_profile",
        "查看学习者画像与当前活跃的认知盲区。",
        {},
    ),
    _fn(
        "list_banks",
        "查看全部题库及统计（题量/已答/正确率/错题数）。",
        {},
    ),
    _fn(
        "draw_bank_round",
        "从题库抽一轮题预览（题面已脱敏不含答案）。mode: all=随机 / new=只做新题 / wrong=错题重刷。",
        {
            "bank_id": {"type": "string", "description": "题库 ID"},
            "mode": {"type": "string", "enum": ["all", "new", "wrong"], "description": "抽题模式"},
            "size": {"type": "integer", "description": "抽题数量（1-20，默认 5）"},
        },
        ["bank_id", "mode"],
    ),
    _fn(
        "list_annotations",
        "查看某章讲义的划线与批注列表（颜色/备注/状态）。",
        {"document_id": {"type": "string", "description": "章节文档 ID"}},
        ["document_id"],
    ),
    _fn(
        "update_course_outline",
        "重写课程大纲（章标题+要点列表，覆盖式）。课程生成中时不可修改；大纲变更后需重新生成章节才生效。",
        {
            "course_id": {"type": "string", "description": "课程 ID"},
            "chapters": {
                "type": "array",
                "description": "完整章节列表",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "章标题"},
                        "points": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "本章要点（可选）",
                        },
                    },
                    "required": ["title"],
                },
            },
        },
        ["course_id", "chapters"],
    ),
    _fn(
        "toggle_hard_bone",
        "切换练习题的「硬骨头」攻坚标记。",
        {
            "exercise_id": {"type": "string", "description": "练习题 ID"},
            "on": {"type": "boolean", "description": "可选：true=标记 / false=取消（缺省=翻转）"},
        },
        ["exercise_id"],
    ),
    _fn(
        "correct_bank_question",
        "纠错改题：修改题库题目的题面/选项/答案/解析，并自动重判全部历史作答、更新错题池。",
        {
            "question_id": {"type": "string", "description": "题目 ID"},
            "title": {"type": "string", "description": "新题面（不修改则省略）"},
            "options": {
                "type": "array",
                "items": {"type": "string"},
                "description": "新选项列表（2-8 项）",
            },
            "answer": {"type": "string", "description": "新答案字母，多选逗号分隔"},
            "explanation": {"type": "string", "description": "新解析"},
        },
        ["question_id"],
    ),
    _fn(
        "set_bank_prompt",
        "设置题库的自定义答疑提示词（空串恢复默认）。",
        {
            "bank_id": {"type": "string", "description": "题库 ID"},
            "prompt": {"type": "string", "description": "提示词全文（空串恢复默认）"},
        },
        ["bank_id", "prompt"],
    ),
    _fn(
        "create_annotation",
        "在讲义某小节为学员新建一条划线批注。exact 必须与小节原文逐字一致。",
        {
            "document_id": {"type": "string", "description": "章节文档 ID"},
            "section_id": {"type": "string", "description": "小节 ID"},
            "exact": {"type": "string", "description": "划线原文（逐字精确）"},
            "note": {"type": "string", "description": "批注内容"},
            "color": {
                "type": "string",
                "enum": ["yellow", "green", "blue", "pink"],
                "description": "高亮色",
            },
        },
        ["document_id", "section_id", "exact"],
    ),
    _fn(
        "update_annotation",
        "修改已有划线批注的颜色、备注或状态（仅传需要修改的字段）。",
        {
            "annotation_id": {"type": "string", "description": "划线 ID"},
            "color": {
                "type": "string",
                "enum": ["yellow", "green", "blue", "pink"],
                "description": "新颜色",
            },
            "note": {"type": "string", "description": "新备注（空串=清空）"},
            "status": {
                "type": "string",
                "enum": ["active", "orphan"],
                "description": "新状态",
            },
        },
        ["annotation_id"],
    ),
    _fn(
        "update_learner_profile",
        "更新学习者画像：背景描述或苏格拉底启发式开关。仅在学员明确提出时使用。",
        {
            "background": {"type": "string", "description": "学员背景描述"},
            "socratic_enabled": {"type": "boolean", "description": "是否启用苏格拉底启发式答疑"},
        },
    ),
    _fn(
        "resolve_misconception",
        "把某条认知盲区标记为已解决。",
        {"misconception_id": {"type": "string", "description": "盲区记录 ID"}},
        ["misconception_id"],
    ),
    _fn(
        "update_resource_title",
        "重命名云端学习资源（course=课程 / bank=题库 / bank_course=题库课程）。",
        {
            "kind": {"type": "string", "enum": ["course", "bank", "bank_course"]},
            "id": {"type": "string", "description": "资源 ID"},
            "title": {"type": "string", "description": "新标题"},
        },
        ["kind", "id", "title"],
    ),
    _fn(
        "render_math_plot",
        "根据数学表达式绘制 SVG 函数图像（如 y = sin(x) 或多个表达式换行分隔）。仅用于函数绘图展示。",
        {
            "expressions": {"type": "string", "description": "函数表达式文本，每行一条"},
            "x_min": {"type": "number", "description": "横轴最小值（默认 -10）"},
            "x_max": {"type": "number", "description": "横轴最大值（默认 10）"},
        },
        ["expressions"],
    ),
    _fn(
        "list_mindmaps",
        "列出当前账号的所有思维导图（ID、标题、关联课程、节点数、更新时间）。",
        {},
    ),
    _fn(
        "get_mindmap",
        "读取指定思维导图的结构树（节点 ID、标题与层级）。",
        {"mindmap_id": {"type": "string", "description": "思维导图 ID"}},
        ["mindmap_id"],
    ),
    _fn(
        "delete_resource",
        "删除云端学习资源（bank=题库 / bank_course=题库课程 / exercise=练习题 / quiz=小测 / annotation=划线）。不可恢复。",
        {
            "kind": {
                "type": "string",
                "enum": ["bank", "bank_course", "exercise", "quiz", "annotation"],
            },
            "id": {"type": "string", "description": "资源 ID"},
        },
        ["kind", "id"],
    ),
]

CLOUD_TOOL_SCHEMAS: list[dict[str, Any]] = _CLOUD_TOOL_SCHEMAS
CLOUD_TOOL_NAMES: set[str] = {s["function"]["name"] for s in _CLOUD_TOOL_SCHEMAS}

CLOUD_SENSITIVE_TOOLS: set[str] = {
    "update_course_outline",
    "toggle_hard_bone",
    "correct_bank_question",
    "set_bank_prompt",
    "create_annotation",
    "update_annotation",
    "update_learner_profile",
    "resolve_misconception",
    "update_resource_title",
    "delete_resource",
}
CLOUD_READ_TOOLS: set[str] = CLOUD_TOOL_NAMES - CLOUD_SENSITIVE_TOOLS
CLOUD_DESTRUCTIVE_TOOLS: set[str] = {"delete_resource"}

CLOUD_TOOL_LABELS: dict[str, str] = {
    "inspect_exercise": "查看练习详情",
    "lookup_learned_section": "检索已学小节",
    "lookup_past_mistakes": "检索历史错题",
    "search_learned_content": "全文搜索已学内容",
    "list_courses": "查看课程列表",
    "get_course_detail": "查看课程详情",
    "read_document": "阅读章节讲义",
    "list_exercises": "查看章节练习",
    "list_wrong_questions": "查看错题本",
    "get_study_report": "查看学习报告",
    "get_learner_profile": "查看学习者画像",
    "list_banks": "查看题库列表",
    "draw_bank_round": "题库抽题预览",
    "list_annotations": "查看划线批注",
    "render_math_plot": "绘制函数图像",
    "list_mindmaps": "查看思维导图列表",
    "get_mindmap": "查看思维导图结构",
    "update_course_outline": "重写课程大纲",
    "toggle_hard_bone": "切换硬骨头标记",
    "correct_bank_question": "题库纠错改题",
    "set_bank_prompt": "设置题库提示词",
    "create_annotation": "新建划线批注",
    "update_annotation": "修改划线批注",
    "update_learner_profile": "更新学习者画像",
    "resolve_misconception": "移除认知盲区",
    "update_resource_title": "重命名资源",
    "delete_resource": "删除资源",
}

_CORE_TOOLS = [
    "inspect_exercise",
    "lookup_learned_section",
    "lookup_past_mistakes",
    "search_learned_content",
    "get_study_report",
    "get_learner_profile",
    "resolve_misconception",
    "update_learner_profile",
]
_DOCUMENT_TOOLS = [
    "read_document",
    "list_courses",
    "get_course_detail",
    "list_exercises",
    "list_wrong_questions",
    "list_annotations",
    "render_math_plot",
    "list_mindmaps",
    "get_mindmap",
    "create_annotation",
    "update_annotation",
    "update_course_outline",
    "toggle_hard_bone",
    "update_resource_title",
    "delete_resource",
]
_BANK_TOOLS = [
    "list_banks",
    "draw_bank_round",
    "list_wrong_questions",
    "correct_bank_question",
    "set_bank_prompt",
    "update_resource_title",
    "delete_resource",
]
CLOUD_TOOL_SETS: dict[str, list[str]] = {
    "document": _CORE_TOOLS + _DOCUMENT_TOOLS,
    "bank_question": _CORE_TOOLS + _BANK_TOOLS,
    "global": [s["function"]["name"] for s in _CLOUD_TOOL_SCHEMAS],
}

_CLOUD_SLIM_CORE_BY_CONTEXT: dict[str, list[str]] = {
    "document": [
        "search_learned_content",
        "read_document",
        "lookup_past_mistakes",
        "inspect_exercise",
        "lookup_learned_section",
        "list_exercises",
    ],
    "bank_question": [
        "search_learned_content",
        "lookup_past_mistakes",
        "draw_bank_round",
        "list_banks",
    ],
    "global": [
        "search_learned_content",
        "list_courses",
        "read_document",
        "lookup_past_mistakes",
        "get_study_report",
        "get_learner_profile",
        "list_banks",
    ],
}

_CLOUD_INTENT_TOOL_BUNDLES: list[tuple[tuple[str, ...], list[str]]] = [
    (
        ("建课", "开课", "新课", "课程", "大纲", "讲义", "这章", "这一节", "本章", "重命名", "改名"),
        [
            "list_courses",
            "get_course_detail",
            "update_course_outline",
            "update_resource_title",
        ],
    ),
    (
        ("练习", "出题", "加练", "换题", "小测", "测验", "硬骨头", "错题", "关卡"),
        ["list_exercises", "list_wrong_questions", "toggle_hard_bone"],
    ),
    (
        ("划线", "批注", "高亮", "标黄", "标绿", "标蓝", "标粉", "备注"),
        ["list_annotations", "create_annotation", "update_annotation"],
    ),
    (
        ("题库", "抽题", "刷题", "改题", "纠错", "答案错", "提示词", "题库课"),
        [
            "list_banks",
            "draw_bank_round",
            "list_wrong_questions",
            "correct_bank_question",
            "set_bank_prompt",
            "update_resource_title",
        ],
    ),
    (
        ("画像", "盲区", "薄弱", "报告", "统计", "进度", "苏格拉底", "启发", "学得怎么样", "背景"),
        ["get_study_report", "get_learner_profile", "update_learner_profile", "resolve_misconception"],
    ),
    (
        ("画图", "函数图", "绘图", "图像", "曲线", "坐标系", "plot"),
        ["render_math_plot"],
    ),
    (
        ("导图", "思维导图", "脑图", "mindmap"),
        ["list_mindmaps", "get_mindmap"],
    ),
    (
        ("删除", "删掉", "移除", "清掉"),
        [
            "delete_resource",
            "list_courses",
            "list_banks",
            "list_exercises",
            "list_annotations",
        ],
    ),
]


def _schema_names(names: list[str]) -> list[dict[str, Any]]:
    by_name = {s["function"]["name"]: s for s in _CLOUD_TOOL_SCHEMAS}
    return [by_name[n] for n in names if n in by_name]


def select_cloud_tool_schemas(
    context_type: str,
    user_message: str = "",
    recent_user_messages: list[str] | None = None,
) -> list[dict[str, Any]]:
    """按会话归属域与用户意图裁剪注入给模型的云端工具 schema。"""
    domain_list = CLOUD_TOOL_SETS.get(context_type, CLOUD_TOOL_SETS["global"])
    allowed = set(domain_list)
    probe_parts = [user_message.strip()] if user_message and user_message.strip() else []
    if recent_user_messages:
        probe_parts.extend(m.strip() for m in recent_user_messages[-2:] if m and m.strip())
    if not probe_parts:
        return _schema_names(domain_list)

    selected: set[str] = set(
        n
        for n in _CLOUD_SLIM_CORE_BY_CONTEXT.get(
            context_type, _CLOUD_SLIM_CORE_BY_CONTEXT["global"]
        )
        if n in allowed
    )
    combined = "\n".join(probe_parts).lower()
    for keywords, bundle in _CLOUD_INTENT_TOOL_BUNDLES:
        if any(kw in combined for kw in keywords):
            for name in bundle:
                if name in allowed:
                    selected.add(name)
    return [s for s in _CLOUD_TOOL_SCHEMAS if s["function"]["name"] in selected]


_CLOUD_TOOL_INVALIDATION_KEYS: dict[str, list[str]] = {
    "update_course_outline": ["courses", "course", "today-study-hub"],
    "toggle_hard_bone": ["exercises", "exercises-wrongbook", "quizzes", "doc-kps", "today-study-hub"],
    "correct_bank_question": ["banks", "bank-wrong", "bank-courses", "bank-course", "bank-course-wrong"],
    "set_bank_prompt": ["banks", "bank-wrong", "bank-courses", "bank-course", "bank-course-wrong"],
    "create_annotation": ["doc-anns", "compare-highlights"],
    "update_annotation": ["doc-anns", "compare-highlights"],
    "update_learner_profile": ["dashboard", "today-study-hub"],
    "resolve_misconception": ["dashboard", "today-study-hub"],
}

_CLOUD_RESOURCE_KIND_INVALIDATION: dict[str, list[str]] = {
    "course": ["courses", "course", "today-study-hub"],
    "bank": ["banks", "bank-wrong", "bank-courses", "bank-course", "bank-course-wrong"],
    "bank_course": ["bank-courses", "bank-course", "bank-course-wrong", "banks"],
    "exercise": ["exercises", "exercises-wrongbook", "today-study-hub"],
    "quiz": ["quizzes", "exercises", "exercises-wrongbook"],
    "annotation": ["doc-anns", "compare-highlights"],
}


def get_cloud_invalidation_keys(
    tool_name: str, args: dict[str, Any] | None = None
) -> list[str]:
    if tool_name in ("delete_resource", "update_resource_title"):
        kind = str((args or {}).get("kind") or "")
        return list(_CLOUD_RESOURCE_KIND_INVALIDATION.get(kind, []))
    return list(_CLOUD_TOOL_INVALIDATION_KEYS.get(tool_name, []))


_CLOUD_KEY_ID_FIELDS = (
    "course_id",
    "document_id",
    "section_id",
    "exercise_id",
    "bank_id",
    "bank_course_id",
    "question_id",
    "annotation_id",
    "misconception_id",
    "quiz_id",
)


def extract_cloud_tool_key_ids(
    args: dict[str, Any] | None, result: dict[str, Any] | None
) -> dict[str, str]:
    out: dict[str, str] = {}
    for src in (args or {}, result or {}):
        if not isinstance(src, dict):
            continue
        for field in _CLOUD_KEY_ID_FIELDS:
            val = src.get(field)
            if isinstance(val, str) and val.strip() and field not in out:
                out[field] = val.strip()[:64]
        for nested_key in ("course", "document", "bank", "question", "annotation"):
            nested = src.get(nested_key)
            if (
                isinstance(nested, dict)
                and isinstance(nested.get("id"), str)
                and nested["id"].strip()
            ):
                mapped = {
                    "course": "course_id",
                    "document": "document_id",
                    "bank": "bank_id",
                    "question": "question_id",
                    "annotation": "annotation_id",
                }[nested_key]
                out.setdefault(mapped, nested["id"].strip()[:64])
    return out


def summarize_cloud_tool_args(args: dict[str, Any]) -> str:
    parts: list[str] = []
    for key, value in (args or {}).items():
        if value is None or value == "" or key.startswith("_"):
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        if key in ("code", "markdown", "text", "source_text", "prompt"):
            text = f"{len(str(value))} 字内容"
        parts.append(f"{key}={text[:60]}")
        if len(parts) >= 3:
            break
    return "；".join(parts) or "（无参数）"


__all__ = [
    "CLOUD_DESTRUCTIVE_TOOLS",
    "CLOUD_READ_TOOLS",
    "CLOUD_SENSITIVE_TOOLS",
    "CLOUD_TOOL_LABELS",
    "CLOUD_TOOL_NAMES",
    "CLOUD_TOOL_SCHEMAS",
    "CLOUD_TOOL_SETS",
    "extract_cloud_tool_key_ids",
    "get_cloud_invalidation_keys",
    "select_cloud_tool_schemas",
    "summarize_cloud_tool_args",
]
