"""内容出口：课程导出 Markdown / 静态 HTML（PRD 数据只进不出的另一半）。"""
import html as html_mod

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Course, Document
from app.services.sections_text import load_document_markdown


async def _done_documents(db: AsyncSession, course: Course) -> list[Document]:
    docs = (
        await db.scalars(
            select(Document)
            .where(Document.course_id == course.id, Document.status == "done")
            .order_by(Document.chapter_index)
        )
    ).all()
    return list(docs)


async def course_markdown(db: AsyncSession, course: Course) -> str:
    """整课合并为一个 Markdown 文档（含章节标题）。"""
    parts = [f"# {course.title}\n"]
    for d in await _done_documents(db, course):
        parts.append(f"\n\n---\n\n## 第 {d.chapter_index} 章 {d.title}\n\n")
        parts.append(load_document_markdown(d).strip())
    return "".join(parts) + "\n"


async def course_notes_markdown(db: AsyncSession, course: Course) -> str:
    """整课学习笔记与重点批注汇编导出：课程大纲 + 章节摘要 + 划线原文 + 个人手写随笔 + 助教问答。"""
    from app.models import Annotation, Conversation, Message

    docs = await _done_documents(db, course)
    parts = [
        f"# 《{course.title}》个人学习笔记与重点批注汇编\n\n",
        f"> 主题：{course.topic} | 涵盖章节：{len(docs)} 章\n\n",
        "## 目录大纲\n\n",
    ]
    for d in docs:
        parts.append(f"- 第 {d.chapter_index} 章：{d.title}\n")
    parts.append("\n---\n")

    for d in docs:
        parts.append(f"\n## 第 {d.chapter_index} 章 {d.title}\n")
        if d.summary:
            parts.append(f"> **本章要点摘要**：{d.summary.strip()}\n\n")

        anns = (
            await db.scalars(
                select(Annotation)
                .where(Annotation.document_id == d.id, Annotation.status == "active")
                .order_by(Annotation.created_at)
            )
        ).all()

        if not anns:
            parts.append("*(本章暂无划线与随笔批注)*\n\n")
            continue

        parts.append(f"### 🖍 本章划线与笔记（共 {len(anns)} 处）\n\n")
        for idx, ann in enumerate(anns, 1):
            parts.append(f"#### {idx}. 标注内容\n")
            parts.append(f"> {ann.exact}\n\n")
            parts.append(f"- **高亮颜色**：`{ann.color}`\n")
            if ann.note and ann.note.strip():
                parts.append(f"- **📝 我的随笔批注**：{ann.note.strip()}\n")

            # 关联问答
            conv = (
                await db.scalars(
                    select(Conversation).where(Conversation.annotation_id == ann.id)
                )
            ).first()
            if conv:
                msgs = (
                    await db.scalars(
                        select(Message)
                        .where(Message.conversation_id == conv.id)
                        .order_by(Message.created_at)
                    )
                ).all()
                if msgs:
                    parts.append("- **💬 助教问答研讨回顾**：\n")
                    for m in msgs:
                        role_name = "🙋 学生" if m.role == "user" else "🤖 助教"
                        content_indented = m.content.strip().replace("\n", "\n  ")
                        parts.append(f"  - **{role_name}**：{content_indented}\n")
            parts.append("\n")

    return "".join(parts)


_HTML_TMPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/github-markdown-css@5/github-markdown-light.css">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css">
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/contrib/auto-render.min.js"
  onload="renderMathInElement(document.body,{delimiters:[{left:'$$',right:'$$',display:true},{left:'$',right:'$',display:false}]});"></script>
<style>
  body { background:#f6f8fa; margin:0; padding:24px 0; }
  .markdown-body { max-width: 860px; margin: 0 auto; background:#fff; padding:48px 56px; border-radius:8px; box-shadow:0 1px 4px rgba(0,0,0,.08); }
  hr.chapter { margin: 48px 0; border:none; border-top:2px dashed #d0d7de; }
  @media print { body { background:#fff; padding:0; } .markdown-body { box-shadow:none; padding:0; max-width:none; } }
</style>
</head>
<body>
<article class="markdown-body">
__BODY__
</article>
</body>
</html>
"""


async def course_html(db: AsyncSession, course: Course) -> str:
    """整课渲染为单文件静态 HTML：KaTeX 自动渲染公式（CDN），可直接浏览器打开/打印 PDF。"""
    from markdown_it import MarkdownIt

    md = MarkdownIt("commonmark", {"html": False, "typographer": True}).enable("table")
    parts = [f"<h1>{html_mod.escape(course.title)}</h1>"]
    for d in await _done_documents(db, course):
        parts.append(f"<hr class='chapter'><h2>第 {d.chapter_index} 章 · {html_mod.escape(d.title)}</h2>")
        parts.append(md.render(load_document_markdown(d)))
    body = "\n".join(parts)
    # C6（v0.5.10 体检）：两段 str.replace 会因课程标题含 "__BODY__" 字面量把
    # 整份正文注入 <title>——改单趟正则替换，替换产物不参与二次匹配
    import re as _re

    escaped_title = html_mod.escape(course.title)
    return _re.sub(
        r"__(TITLE|BODY)__",
        lambda m: escaped_title if m.group(1) == "TITLE" else body,
        _HTML_TMPL,
    )


# ---------------- 题库导出（v0.6.0：JSON / 独立可打印 HTML） ----------------

_BANK_QTYPE_LABELS = {"single": "单选题", "multi": "多选题", "judge": "判断题", "essay": "简答题"}


def _bank_question_option_list(options_json: str) -> list[str]:
    import json as _json

    try:
        parsed = _json.loads(options_json) if options_json else []
    except Exception:  # noqa: BLE001
        parsed = []
    if not isinstance(parsed, list):
        return []
    return [str(x) for x in parsed]


def _bank_question_image_list(images):  # noqa: ANN001
    """题干配图 data URL 数组；仅接受 data:image/，解析失败按空数组。"""
    from app.services.bank import parse_question_images

    return [u for u in parse_question_images(images) if u.startswith("data:image/")]


def build_bank_export_payload(bank, questions) -> dict:
    """导出 JSON 结构：{name, source_file, exported_at, questions:[...]}。"""
    from app.models.base import utcnow_iso

    items = []
    for q in questions:
        items.append(
            {
                "qtype": q.qtype,
                "title": q.title,
                "options": _bank_question_option_list(q.options),
                "answer": q.answer or "",
                "answer_raw": q.answer_raw or "",
                "explanation": q.explanation or "",
                "difficulty": q.difficulty or "",
                "images": _bank_question_image_list(getattr(q, "images", "[]")),
                "knowledge_point_id": getattr(q, "knowledge_point_id", "") or "",
            }
        )
    return {
        "name": bank.name,
        "source_file": bank.source_file,
        "exported_at": utcnow_iso(),
        "questions": items,
    }


def render_bank_export_html(bank, questions) -> str:
    """独立可打印 A4 HTML：内联 CSS、无外部 CDN、包含题干/选项/答案/解析。"""
    esc = html_mod.escape
    parts: list[str] = []
    for idx, q in enumerate(questions, 1):
        type_label = _BANK_QTYPE_LABELS.get(q.qtype, q.qtype)
        options = _bank_question_option_list(q.options)
        opts_html = ""
        if q.qtype not in ("judge", "essay"):
            opt_lines = [
                f'<div class="opt"><span class="opt-letter">{chr(65 + i)}.</span> {esc(str(opt))}</div>'
                for i, opt in enumerate(options[:8])
                if str(opt).strip()
            ]
            if opt_lines:
                opts_html = f'<div class="options">{"".join(opt_lines)}</div>'
        if q.answer:
            answer_text = q.answer_raw or (
                ("正确" if q.answer == "A" else "错误")
                if q.qtype == "judge"
                else q.answer.replace(",", "、")
            )
        else:
            answer_text = "（待补全）"
        explanation_html = (
            f'<div class="explanation">{esc(q.explanation).replace(chr(10), "<br>")}</div>'
            if (q.explanation or "").strip()
            else '<div class="explanation muted">（暂无解析）</div>'
        )
        title_html = esc(q.title).replace("\n", "<br>")
        images_html = ""
        q_images = _bank_question_image_list(getattr(q, "images", "[]"))
        if q_images:
            imgs = "".join(
                f'<img src="{esc(u)}" alt="题干配图" style="max-width:100%">' for u in q_images
            )
            images_html = f'<div class="q-images">{imgs}</div>'
        diff_html = (
            f'<span class="tag">难度：{esc(q.difficulty)}</span>' if (q.difficulty or "").strip() else ""
        )
        ans_extra = (
            f'<span class="answer-raw">（字母：{esc(q.answer)}）</span>'
            if q.qtype == "judge"
            else ""
        )
        answer_html = (
            f'<div class="answer"><span class="label">参考答案：</span>'
            f'<span class="answer-text">{esc(answer_text).replace(chr(10), "<br>")}</span></div>'
            if q.qtype == "essay"
            else f'<div class="answer"><span class="label">答案：</span>{esc(answer_text)}{ans_extra}</div>'
        )
        parts.append(
            '<section class="question">'
            f'<div class="q-head"><span class="q-no">第 {idx} 题</span>'
            f'<span class="tag">{esc(type_label)}</span>{diff_html}</div>'
            f'<div class="title">{title_html}</div>'
            f"{images_html}"
            f"{opts_html}"
            f"{answer_html}"
            f'<div class="exp-label">解析</div>{explanation_html}'
            "</section>"
        )
    body = "\n".join(parts)
    name = esc(bank.name or "题库")
    source = esc(bank.source_file or "")
    from app.models.base import utcnow_iso

    exported_at = esc(utcnow_iso())
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{name} - 题库导出</title>
<style>
  @page {{ size: A4; margin: 14mm 12mm; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; padding: 24px; background: #f5f6f8; color: #1f2328;
    font-family: -apple-system, "PingFang SC", "Microsoft YaHei", "Noto Sans SC", sans-serif;
    font-size: 14px; line-height: 1.65; }}
  .sheet {{ max-width: 820px; margin: 0 auto; background: #fff; padding: 32px 36px;
    border-radius: 8px; box-shadow: 0 1px 4px rgba(0,0,0,.08); }}
  header {{ border-bottom: 2px solid #d0d7de; padding-bottom: 14px; margin-bottom: 18px; }}
  h1 {{ margin: 0 0 6px; font-size: 22px; }}
  .meta {{ color: #656d76; font-size: 12px; }}
  .question {{ border: 1px solid #d0d7de; border-radius: 6px; padding: 14px 16px;
    margin: 0 0 14px; page-break-inside: avoid; break-inside: avoid; }}
  .q-head {{ display: flex; align-items: center; gap: 8px; margin-bottom: 8px; flex-wrap: wrap; }}
  .q-no {{ font-weight: 600; }}
  .tag {{ font-size: 12px; background: #eef2f7; color: #3b4652; border-radius: 4px; padding: 1px 6px; }}
  .title {{ white-space: normal; word-break: break-word; margin-bottom: 8px; }}
  .q-images {{ margin: 6px 0 8px; display: flex; flex-direction: column; gap: 6px; }}
  .q-images img {{ max-width: 100%; height: auto; border-radius: 4px; border: 1px solid #d0d7de; }}
  .options {{ margin: 4px 0 8px 4px; }}
  .opt {{ padding: 2px 0; word-break: break-word; }}
  .opt-letter {{ font-weight: 600; margin-right: 2px; }}
  .answer {{ margin-top: 6px; padding: 6px 10px; background: #eef7ee; border-radius: 4px; }}
  .answer .label {{ font-weight: 600; }}
  .answer-raw {{ color: #656d76; font-size: 12px; margin-left: 4px; }}
  .exp-label {{ margin-top: 8px; font-weight: 600; font-size: 13px; color: #3b4652; }}
  .explanation {{ margin-top: 2px; color: #30363d; word-break: break-word; }}
  .explanation.muted {{ color: #8c959f; }}
  @media print {{
    body {{ background: #fff; padding: 0; font-size: 12.5px; }}
    .sheet {{ max-width: none; margin: 0; padding: 0; box-shadow: none; border-radius: 0; }}
    .question {{ border-color: #bbb; }}
  }}
</style>
</head>
<body>
<div class="sheet">
<header>
  <h1>{name}</h1>
  <div class="meta">来源文件：{source or "（无）"} · 共 {len(questions)} 题 · 导出时间：{exported_at}</div>
</header>
{body}
</div>
</body>
</html>
"""
