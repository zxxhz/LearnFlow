"""练习服务（PRD §5.10）：闯关式代码练习 + 概念题 LLM 评分。

代码关在同一知识点内按 order_index 成链，前一关通过后才解锁下一关；
提交后由执行沙箱运行，stdout 与目标输出精确对比判定；做错的题进错题本。
"""
import ast
import asyncio
import json
import logging
import re
from typing import Any
from pydantic import BaseModel

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Course, Document, Exercise, ExerciseAttempt, KnowledgePoint
from app.models.exercise import (
    ATTEMPT_GRADED,
    EXERCISE_CHOICE,
    EXERCISE_CODE,
    EXERCISE_CONCEPT,
    EXERCISE_FILL,
    EXERCISE_MATH,
    SELF_VERIFIED_CALIBRATED,
    SELF_VERIFIED_NONE,
    SELF_VERIFIED_PASSED,
)
from app.schemas.exercise import (
    MAX_TEACHING_TOTAL_BYTES,

    ConceptGrade,
    ExerciseAttemptOut,
    ExerciseDraftItem,
    ExerciseDraftSet,
    ExerciseOut,
)
from app.services.execution.runner import run_code
from app.services.llm import create_adapter_from_settings
from app.services.profile import MISCONCEPTION_SOURCE_EXERCISE, trigger_misconception_auto_resolve
from app.services.prompt import render_prompt
from app.services.prefs import get_preferences
from app.services.sections_text import get_section_text

logger = logging.getLogger(__name__)

EXERCISE_TITLE_MAX = 200
CHOICE_LETTERS = "ABCDEFG"


def normalize_output(s: str) -> str:
    """stdout 判定用归一化：统一换行、去行尾空白、去首尾空行。"""
    lines = [ln.rstrip() for ln in s.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _norm_fill(s: str) -> str:
    """填空判定用归一化：在 stdout 归一化基础上再去掉全部空白并忽略大小写。"""
    return "".join(normalize_output(s).split()).lower()


def _norm_choice(s: str) -> str:
    """选项作答归一化：只接受字母（大小写不限、容忍首尾噪音）。
    不做数字→字母映射：选项文本本身可能是数字，"4" 无法区分是文本还是序号。"""
    t = s.strip().upper()
    return t[:1] if t and t[0] in CHOICE_LETTERS else t


def _is_hardcoded_python(content: str) -> bool | None:
    """ast 判定 Python 是否纯打印固定文案：模块体仅由 Expr(print(常量...)) 组成。
    返回 None 表示无法用 Python 语法解析（交给调用方回退）。"""
    try:
        tree = ast.parse(content)
    except SyntaxError:
        return None
    if not tree.body:
        return False
    for stmt in tree.body:
        if not (
            isinstance(stmt, ast.Expr)
            and isinstance(stmt.value, ast.Call)
            and isinstance(stmt.value.func, ast.Name)
            and stmt.value.func.id == "print"
            and not stmt.value.keywords
        ):
            return False  # 出现赋值/变量/运算等任何其它语句 → 有逻辑
        for arg in stmt.value.args:
            if isinstance(arg, ast.Constant):
                continue
            # 无占位替换的 f-string 等价于固定文案（f"1 2 3"）；带 {} 插值则视为有逻辑
            if isinstance(arg, ast.JoinedStr) and not any(
                isinstance(v, ast.FormattedValue) for v in arg.values
            ):
                continue
            return False
    return True


# C++ 预处理：剥注释（// 与 /* */）与字符串/字符字面量内容
_CPP_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_CPP_STRING_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', re.DOTALL)
# 输出语句：cout << ... ; 与 printf(...);（字符串已剥空，语句体整体摘出）
_CPP_OUTPUT_RE = re.compile(r"(?:std::)?\w*cout\b[^;]*;|printf\s*\([^;]*\)\s*;", re.DOTALL)

def _is_hardcoded_cpp(content: str) -> bool:
    """剥掉注释与字符串后，剩余文本若仅由输出语句、#include、using、int main、
    return 0; 与花括号/分号组成，且不含流程控制/算术运算 → 判硬编码。"""
    text = _CPP_COMMENT_RE.sub(" ", content)
    text = _CPP_STRING_RE.sub('""', text)
    text = re.sub(r"^\s*#\s*include[^\n]*", " ", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*#[^\n]*", " ", text, flags=re.MULTILINE)  # 其余预处理指令
    # 流程控制关键字与算术运算符（含输出语句内部的计算，如 cout << 1+2）都算逻辑
    if re.search(r"\b(?:for|while|if|else|switch|case|def|class)\b", text):
        return False
    if re.search(r"[+\-*/%]", text):
        return False
    outputs = _CPP_OUTPUT_RE.findall(text)
    if not outputs:
        return False
    rest = _CPP_OUTPUT_RE.sub(" ", text)
    # 只剩壳语法：using/namespace/std/int/main/return/0 与花括号分号括号逗号
    rest = re.sub(r"\b(?:using|namespace|std|int|void|main|return|char|const)\b", " ", rest)
    rest = re.sub(r"\b0\b", " ", rest)
    rest = re.sub(r"[{}();,<>]", " ", rest)  # <> 来自 #include 的尖括号，不属于逻辑
    return not rest.strip()


def is_hardcoded_output(content: str, expected_output: str) -> bool:
    """检测代码是否直接通过打印语句硬编码目标输出（缺乏变量计算或算法逻辑，§2）。"""
    norm_exp = normalize_output(expected_output)
    if not norm_exp or len(norm_exp) < 3:
        return False
    python_verdict = _is_hardcoded_python(content)
    if python_verdict is not None:
        return python_verdict
    return _is_hardcoded_cpp(content)


def _fill_answers(answer_json: str) -> list[str]:
    try:
        data = json.loads(answer_json)
        return [str(x) for x in data] if isinstance(data, list) else [str(data)]
    except (json.JSONDecodeError, TypeError):
        return [answer_json] if answer_json else []


def check_math_equality(user_expr_str: str, expected_expr_str: str) -> bool:
    """使用 SymPy 校验数学表达式的代数等价性（支持多项式、三角函数等化简）。"""
    import sympy as sp

    from app.services.expr_guard import UnsafeExpression, assert_math_expr_safe

    u_str = user_expr_str.strip()
    e_str = expected_expr_str.strip()
    if not u_str or not e_str:
        return False
    if u_str == e_str:
        return True
    try:
        # 幂塔/注入表达式在 sympify parse 阶段就会挂死线程（timeout 杀不掉 to_thread），
        # 预检直接拒绝，回落到字符串比对
        symbols_dict = {name: sp.Symbol(name) for name in "xyztabcn"}
        # 用户习惯 x^2 表示幂，SymPy 中 ^ 是 XOR，统一替换为 ** 再解析
        u_norm = u_str.replace("^", "**")
        e_norm = e_str.replace("^", "**")
        assert_math_expr_safe(u_norm)
        assert_math_expr_safe(e_norm)
        u = sp.sympify(u_norm, locals=symbols_dict)
        e = sp.sympify(e_norm, locals=symbols_dict)
        diff = sp.simplify(u - e)
        return bool(diff == 0)
    except Exception:
        return "".join(u_str.split()).lower() == "".join(e_str.split()).lower()


# ---------------- 出题落库前沙箱自验（吸收 DeepTutor Critic-Guided 出题验证） ----------------


class _SelfFixOutput(BaseModel):
    """自验失败时 LLM 的修正输出（code 题用 reference_code/expected_output，math 题用后两个）。"""

    reference_code: str = ""
    expected_output: str = ""
    reference_answer: str = ""


def _math_expr_parseable(expr: str) -> bool:
    """数学答案表达式能否被安全解析（与判题同口径：白名单预检 + sympify）。"""
    import sympy as sp

    from app.services.expr_guard import assert_math_expr_safe

    t = (expr or "").strip()
    if not t:
        return False
    try:
        norm = t.replace("^", "**")
        assert_math_expr_safe(norm)
        symbols_dict = {name: sp.Symbol(name) for name in "xyztabcn"}
        sp.sympify(norm, locals=symbols_dict)
        return True
    except Exception:
        return False


async def _selfverify_code(
    lang: str,
    code: str,
    expected: str,
    fixer=None,
    files: list[dict] | None = None,
) -> tuple[str, str, int] | None:
    """沙箱实测参考代码与预期输出的一致性。

    返回 (code, expected, self_verified)；无法修复（编译/运行失败且修正后仍失败）
    返回 None，调用方丢弃该题，绝不让坏题卡死学习者。
    fixer：LLM 修正回调 (problem) -> dict | None；None 表示无 LLM 可用（纯确定性兜底）。
    """
    code = (code or "").strip()
    expected = expected or ""
    if not code:
        return None
    result = await run_code(lang, code, files)
    if result.get("status") == "success":
        actual = normalize_output(result.get("stdout", ""))
        if actual == normalize_output(expected):
            return code, expected, SELF_VERIFIED_PASSED
        if fixer is not None:
            try:
                fixed = await fixer(
                    "参考代码运行成功，但实际输出与预期输出不一致。\n"
                    f"[实际输出]\n{actual[:2000]}\n[预期输出]\n{normalize_output(expected)[:2000]}\n"
                    "请修正参考代码或预期输出，使二者严格一致。",
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("exercise self-fix failed: %s", e)
                fixed = None
            if fixed:
                f_code = fixed.get("reference_code", "").strip()
                f_expected = fixed.get("expected_output", "").strip() or expected
                if f_code:
                    r2 = await run_code(lang, f_code, files)
                    if r2.get("status") == "success":
                        a2 = normalize_output(r2.get("stdout", ""))
                        if a2 == normalize_output(f_expected):
                            return f_code, f_expected, SELF_VERIFIED_PASSED
                        # 修正后仍不一致：执行结果是确定性事实，按实际输出校准
                        return f_code, r2.get("stdout", ""), SELF_VERIFIED_CALIBRATED
        # 无 LLM 或修正无效：直接按实际输出校准（保证题目可判、代码可复现）
        return code, result.get("stdout", ""), SELF_VERIFIED_CALIBRATED
    # 运行失败：LLM 带 stderr 修正一次；仍失败丢弃
    if fixer is not None:
        try:
            fixed = await fixer(
                f"参考代码无法通过编译或运行（状态：{result.get('status')}）。\n"
                f"[报错信息]\n{(result.get('stderr') or '')[:2000]}\n"
                "请修复参考代码，使其成功运行并输出预期结果。",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("exercise self-fix failed: %s", e)
            fixed = None
        if fixed:
            f_code = fixed.get("reference_code", "").strip()
            f_expected = fixed.get("expected_output", "").strip() or expected
            if f_code:
                r2 = await run_code(lang, f_code, files)
                if r2.get("status") == "success" and normalize_output(
                    r2.get("stdout", "")
                ) == normalize_output(f_expected):
                    return f_code, f_expected, SELF_VERIFIED_PASSED
    return None


async def _selfverify_math(
    expected: str,
    reference_answer: str,
    fixer=None,
) -> tuple[str, str, int] | None:
    """数学关草稿自验：期望答案与参考答案表达式必须可被 SymPy 安全解析。

    返回 (expected, reference_answer, self_verified)；无法修复返回 None。
    """
    expected = (expected or "").strip() or (reference_answer or "").strip()
    ref = (reference_answer or "").strip()
    if not expected:
        return None
    if not _math_expr_parseable(expected):
        if fixer is not None:
            try:
                fixed = await fixer(
                    f"数学答案表达式无法被 SymPy 解析或不符合安全白名单：{expected[:500]}",
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("exercise self-fix failed: %s", e)
                fixed = None
            if fixed:
                f_expected = fixed.get("expected_output", "").strip() or fixed.get(
                    "reference_answer", ""
                ).strip()
                f_ref = fixed.get("reference_answer", "").strip() or ref
                if f_expected and _math_expr_parseable(f_expected):
                    return f_expected, f_ref, SELF_VERIFIED_PASSED
        return None
    return expected, ref, SELF_VERIFIED_PASSED


async def _kp_context(db: AsyncSession, kp: KnowledgePoint) -> tuple[Document, list[str]]:

    document = await db.get(Document, kp.document_id)
    if document is None:
        raise LookupError("知识点所属章节不存在")
    texts = []
    for sid in json.loads(kp.section_ids) if kp.section_ids else []:
        text = await get_section_text(db, document, sid)
        if text:
            texts.append(text)
    return document, texts


async def _purge_revisit_for_exercises(db: AsyncSession, exercise_ids: list[str]) -> None:
    """清理被删除关卡的复做计划与历史（v0.6.4 §5.6.1）：避免首页推荐已不存在的关卡。"""
    if not exercise_ids:
        return
    from app.models.revisit import RevisitEvent, RevisitPlan

    for i in range(0, len(exercise_ids), 500):
        chunk = exercise_ids[i : i + 500]
        await db.execute(RevisitEvent.__table__.delete().where(RevisitEvent.exercise_id.in_(chunk)))
        await db.execute(RevisitPlan.__table__.delete().where(RevisitPlan.exercise_id.in_(chunk)))


async def delete_kp_exercises(
    db: AsyncSession, kp_ids: list[str], *, include_quizzes: bool = False
) -> list[str]:
    """删除知识点的练习与作答。

    include_quizzes=False（默认，普通关卡替换）：只删除 quiz_id 为空的普通练习，
    不动随堂小测的题目与作答。
    include_quizzes=True（仅在明确重建整个知识点/删除整章时使用）：全量清理，
    连带小测题并返回受影响 quiz_id 供调用方清理删空的小测壳行。
    """
    if not kp_ids:
        return []
    stmt = select(Exercise).where(Exercise.knowledge_point_id.in_(kp_ids))
    if not include_quizzes:
        stmt = stmt.where(or_(Exercise.quiz_id == "", Exercise.quiz_id.is_(None)))
    old = (await db.scalars(stmt)).all()
    old_ids = [e.id for e in old]
    if not old_ids:
        return []
    affected_quiz_ids = (
        sorted({e.quiz_id for e in old if e.quiz_id}) if include_quizzes else []
    )
    # 分批 in_（v0.5.3 体检 P3）：SQLite 绑定变量上限 32766，超大章节一次绑定会 500
    for i in range(0, len(old_ids), 500):
        chunk = old_ids[i : i + 500]
        await db.execute(
            ExerciseAttempt.__table__.delete().where(ExerciseAttempt.exercise_id.in_(chunk))
        )
        await db.execute(Exercise.__table__.delete().where(Exercise.id.in_(chunk)))
    await _purge_revisit_for_exercises(db, old_ids)
    return affected_quiz_ids


def detect_course_discipline(topic: str, title: str) -> str:
    """推断学科属性：math（数理与物理）/ theory（理论概念）/ coding（编程开发，§3）。"""
    text = f"{topic} {title}".lower()
    # 先剥掉括号补充说明（"数学实验（Python）"不该因括号里的 Python 误判为 coding）
    text = re.sub(r"（[^）]*）|\([^)]*\)", "", text)
    math_kws = (
        # 数学类
        "数学", "高数", "微积分", "数分", "高等代数", "线性代数", "线代",
        "概率", "数理统计", "离散数学", "常微分", "偏微分", "复变函数", "实变函数",
        "几何", "代数", "统计", "math", "calculus", "algebra",
        # 物理与力学类
        "物理", "大学物理", "力学", "理论力学", "材料力学", "电磁", "电动力学",
        "光学", "热力学", "统计物理", "量子", "动力学", "相对论", "physics", "mechanics",
    )
    coding_kws = (
        "c++", "cpp", "python", "java", "golang", "go", "rust",
        "javascript", "typescript", "vue", "react", "算法", "leetcode",
        "编程", "代码", "程序设计", "开发", "前端", "后端",
    )
    theory_kws = (
        "安全", "网络安全", "法律", "心理", "历史", "经济", "政治",
        "医学", "管理", "原理", "协议", "概念", "体系", "概论", "哲学", "文史",
    )

    # P3-8（v0.5.8 全量体检）：拉丁短词（go/java/c 等）子串匹配曾把 Category
    # Theory / Ergodic Theory 误判为编程课——拉丁关键词一律按整词匹配（text 分词），
    # 中文关键词无词边界问题保持子串；数理信号先于编程判定（强数理优先）
    text_words = set(re.findall(r"[a-zA-Z][a-zA-Z0-9+#]*", text.lower()))

    def _kw_hit(kws: tuple[str, ...]) -> bool:
        for k in kws:
            if k.isascii():
                if k in text_words:
                    return True
            elif k in text:
                return True
        return False

    if _kw_hit(math_kws):
        return "math"
    if _kw_hit(coding_kws):
        return "coding"
    if _kw_hit(theory_kws):
        return "theory"
    # 无法识别时按理论概念课处理（兜底生成代码关对非编程课伤害最大）
    return "theory"


# 同知识点关卡生成互斥（v0.5.8 全量体检 P2-6）：「删旧关卡+插新关卡」此前无锁，
# 并发触发生成时败者会把胜者刚落的关卡连同 ExerciseAttempt 一并删除，作答历史
# 丢失。与 quiz._quiz_locks 同款进程内字典锁（单 uvicorn worker 拓扑）
_kp_exercise_locks: dict[str, asyncio.Lock] = {}


def _kp_exercise_lock(kp_id: str) -> asyncio.Lock:
    lock = _kp_exercise_locks.get(kp_id)
    if lock is None:
        lock = asyncio.Lock()
        _kp_exercise_locks[kp_id] = lock
    return lock


async def generate_for_kp(
    db: AsyncSession, knowledge_point_id: str, language: str, count: int
) -> list[Exercise]:
    """为知识点生成闯关关卡（替换旧关卡）。count<=0 时取偏好 exercises_per_kp。"""
    # 锁覆盖生成 → 沙箱自验 → 删旧插新 → 提交全程（对齐 generate_quiz 口径）
    async with _kp_exercise_lock(knowledge_point_id):
        return await _generate_for_kp_locked(db, knowledge_point_id, language, count)


async def _generate_for_kp_locked(
    db: AsyncSession, knowledge_point_id: str, language: str, count: int
) -> list[Exercise]:
    kp = await db.get(KnowledgePoint, knowledge_point_id)
    if kp is None:
        raise LookupError("知识点不存在")
    document, texts = await _kp_context(db, kp)
    course = await db.get(Course, document.course_id)

    if count <= 0:
        prefs = await get_preferences(db)
        count = max(1, min(4, int(prefs.get("exercises_per_kp", 3))))

    discipline = detect_course_discipline(course.topic if course else "", course.title if course else "")
    if discipline == "math":
        guidance = "本课程为数理逻辑类课程。关卡设计以数学化简与计算关（kind = 'math'，支持 SymPy 代数等价判题）为主，辅以公式填空题（kind = 'fill'）或单选题（kind = 'choice'）。严禁生成需要编写运行代码的编程代码关。"
    elif discipline == "theory":
        guidance = "本课程为理论概念类课程。关卡设计为递进式概念自测关：包含辨析单选题（kind = 'choice'）、关键概念填空题（kind = 'fill'）与场景短答题（kind = 'concept'，要求用自己的话作答1-2句）。严禁生成编程代码关。"
    else:
        guidance = f"本课程为编程开发类课程。关卡全部设计为从零手写的代码关（kind = 'code'），编程语言固定为 {language}。"

    system = render_prompt(
        "exercise_gen",
        COURSE_TOPIC=course.topic if course else "",
        COURSE_TITLE=course.title if course else "",
        KP_TITLE=kp.title,
        KP_SUMMARY=kp.summary or "（无摘要）",
        SECTION_TEXTS="\n\n".join(texts) or "（无教材原文）",
        LANGUAGE=language,
        COUNT=str(count),
        DISCIPLINE_GUIDANCE=guidance,
    )
    adapter = await create_adapter_from_settings(db, scene="generation")
    drafts: ExerciseDraftSet = await adapter.chat_json(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": "请根据上述教材原文与知识点要求，设计并生成关卡，严格按 JSON 格式输出。"},
        ],
        ExerciseDraftSet,
    )

    # —— 落库前沙箱自验（吸收 DeepTutor Critic-Guided 验证）：code/math 草稿先实测再入库，
    # 修不好的直接丢弃，绝不让"预期输出算错/代码跑不通"的坏题卡死学习者 ——
    verified: list[tuple[ExerciseDraftItem, int]] = []
    for item in drafts.exercises:
        if not item.is_complete():
            logger.warning("skip incomplete exercise draft: kind=%s title=%s", item.kind, item.title)
            continue

        async def _fixer(problem: str, _item=item) -> dict[str, str] | None:
            try:
                prompt = render_prompt(
                    "exercise_selffix",
                    KIND=_item.kind,
                    TASK=_item.task[:6000],
                    LANGUAGE=_item.language or language or "python",
                    REFERENCE_CODE=_item.reference_code or "（无）",
                    EXPECTED_OUTPUT=_item.expected_output or "（无）",
                    REFERENCE_ANSWER=(getattr(_item, "reference_answer", "") or "（无）"),
                    PROBLEM=problem,
                )
                out = await adapter.chat_json(
                    [{"role": "user", "content": prompt}], _SelfFixOutput
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("exercise self-fix LLM failed: %s", e)
                return None
            return {
                "reference_code": out.reference_code,
                "expected_output": out.expected_output,
                "reference_answer": out.reference_answer,
            }

        flag = SELF_VERIFIED_NONE
        if item.kind == EXERCISE_CODE:
            tf_payload = [
                {"name": tf.name, "content": tf.content, "purpose": (tf.purpose or "")[:80]}
                for tf in (item.teaching_files or [])
            ]
            # 单关合计 ≤ 1MB（v0.6.4 §5.8）：超限先整题丢弃，避免落库后被拒
            if sum(len(tf["content"].encode("utf-8")) for tf in tf_payload) > MAX_TEACHING_TOTAL_BYTES:
                logger.warning("exercise draft dropped: teaching_files exceed 1MB title=%s", item.title)
                continue
            res = await _selfverify_code(
                item.resolved_language(language), item.reference_code, item.expected_output, _fixer,
                files=tf_payload or None,
            )
            if res is None:
                logger.warning("exercise draft dropped by self-verify: kind=code title=%s", item.title)
                continue
            code2, exp2, flag = res
            item = item.model_copy(update={"reference_code": code2, "expected_output": exp2})
        elif item.kind == EXERCISE_MATH:
            res = await _selfverify_math(item.expected_output, item.reference_answer, _fixer)
            if res is None:
                logger.warning("exercise draft dropped by self-verify: kind=math title=%s", item.title)
                continue
            exp2, ref2, flag = res
            item = item.model_copy(update={"expected_output": exp2, "reference_answer": ref2})
        verified.append((item, flag))

    if not verified:
        raise ValueError("生成的练习题均未通过落库前自验，请重试")

    # 旧普通练习的删除必须放在自验通过之后：生成/自验失败时不能误删学习者已有的关卡与作答。
    # 只替换普通关卡（quiz_id 为空）；随堂小测题目与作答不受影响。
    await delete_kp_exercises(db, [kp.id], include_quizzes=False)
    saved: list[Exercise] = []
    for idx, (item, vflag) in enumerate(verified):
        row = Exercise(
            knowledge_point_id=kp.id,
            document_id=kp.document_id,
            kind=item.kind,
            title=item.title[:EXERCISE_TITLE_MAX],
            task_md=item.task,
            language=item.resolved_language(language) if item.kind == EXERCISE_CODE else "",
            skeleton_code=item.skeleton_code if item.kind == EXERCISE_CODE else "",
            # math 题的参考目标（expected_output 或 reference_answer）必须落库，否则判题恒失败
            expected_output=(
                item.expected_output
                if item.kind == EXERCISE_CODE
                else (item.expected_output or item.reference_answer)
                if item.kind == EXERCISE_MATH
                else ""
            ),
            reference_code=item.reference_code if item.kind == EXERCISE_CODE else "",
            hints=(
                json.dumps([h for h in item.hints if str(h).strip()][:3], ensure_ascii=False)
                if item.kind in (EXERCISE_CODE, EXERCISE_MATH)
                else "[]"
            ),
            order_index=idx,
            reference_answer=(
                item.reference_answer
                if item.kind in (EXERCISE_CONCEPT, EXERCISE_MATH)
                else ""
            ),
            options=json.dumps(item.options, ensure_ascii=False) if item.kind == EXERCISE_CHOICE else "",
            answer=item.stored_answer(),
            self_verified=vflag,
            teaching_files=(
                json.dumps(
                    [
                        {"name": f.name, "content": f.content, "purpose": (f.purpose or "")[:80]}
                        for f in item.teaching_files
                    ],
                    ensure_ascii=False,
                )
                if item.teaching_files
                else "[]"
            ),
        )
        db.add(row)
        saved.append(row)
    await db.commit()
    return saved


async def list_for_document(db: AsyncSession, document_id: str) -> list[ExerciseOut]:
    """文档下全部练习（不含小测题），附知识点标题与最近一次作答。"""
    exercises = (
        await db.scalars(
            select(Exercise)
            .where(Exercise.document_id == document_id, Exercise.quiz_id == "")
            .order_by(Exercise.knowledge_point_id, Exercise.created_at)
        )
    ).all()
    return await _attach_meta(db, exercises)


async def summarize_section_practice_impact(
    db: AsyncSession, document_id: str, section_id: str
) -> list[dict[str, Any]]:
    """讲义单段修订后，汇总挂在该段上的知识点与练习（修订一致性提醒）。

    返回 [{kp_id, kp_title, exercise_count, language}]；按 KnowledgePoint.section_ids
    （JSON 数组）匹配段落。这些练习的口径可能因段落修订而过期，由前端提示重新生成。
    """
    kps = (
        await db.scalars(
            select(KnowledgePoint).where(KnowledgePoint.document_id == document_id)
        )
    ).all()
    affected: list[dict[str, Any]] = []
    for kp in kps:
        try:
            sids = json.loads(kp.section_ids) if kp.section_ids else []
        except (json.JSONDecodeError, TypeError):
            sids = []
        if section_id not in sids:
            continue
        exs = (
            await db.scalars(
                select(Exercise).where(
                    Exercise.knowledge_point_id == kp.id, Exercise.quiz_id == ""
                )
            )
        ).all()
        lang = next((e.language for e in exs if e.language), "python")
        affected.append(
            {
                "kp_id": kp.id,
                "kp_title": kp.title,
                "exercise_count": len(exs),
                "language": lang,
            }
        )
    return affected


async def _attach_meta(db: AsyncSession, exercises: list[Exercise]) -> list[ExerciseOut]:
    """批量附知识点标题 + 每题最新一次作答（窗口函数每题只取一条）。"""
    ex_ids = [e.id for e in exercises]
    kp_ids = {e.knowledge_point_id for e in exercises}
    kp_titles: dict[str, str] = {}
    if kp_ids:
        for k in (
            await db.scalars(select(KnowledgePoint).where(KnowledgePoint.id.in_(kp_ids)))
        ).all():
            kp_titles[k.id] = k.title
    latest: dict[str, ExerciseAttempt] = {}
    if ex_ids:
        rn = func.row_number().over(
            partition_by=ExerciseAttempt.exercise_id,
            order_by=ExerciseAttempt.created_at.desc(),
        ).label("rn")
        sq = (
            select(ExerciseAttempt.id.label("aid"), rn)
            .where(ExerciseAttempt.exercise_id.in_(ex_ids))
            .subquery()
        )
        latest_ids = (await db.scalars(select(sq.c.aid).where(sq.c.rn == 1))).all()
        if latest_ids:
            for a in (
                await db.scalars(select(ExerciseAttempt).where(ExerciseAttempt.id.in_(latest_ids)))
            ).all():
                latest[a.exercise_id] = a
    # 闯关状态：通过过（任一次）的关卡永久解锁；同一知识点代码关按 order_index 成链
    passed_ids: set[str] = set()
    if ex_ids:
        passed_ids = set(
            await db.scalars(
                select(ExerciseAttempt.exercise_id).where(
                    ExerciseAttempt.exercise_id.in_(ex_ids),
                    ExerciseAttempt.passed.is_(True),
                )
            )
        )
    unlocked_ids: set[str] = set()
    chains: dict[str, list[Exercise]] = {}
    for e in exercises:
        # 支线搭桥小题（parent_exercise_id 非空）不进闯关链：它们是阶梯辅助，
        # 排在父题后一位却不参与解锁顺序，否则父题未标记硬骨头时搭桥题锁死无法提交
        if e.kind == EXERCISE_CODE and not e.quiz_id and not e.parent_exercise_id:
            chains.setdefault(e.knowledge_point_id, []).append(e)
    for chain in chains.values():
        chain.sort(key=lambda e: (e.order_index, e.created_at, e.id))
        for i, e in enumerate(chain):
            if (
                i == 0
                or e.id in passed_ids
                or chain[i - 1].id in passed_ids
                or getattr(chain[i - 1], "is_hard_bone", False)
            ):
                unlocked_ids.add(e.id)
    out: list[ExerciseOut] = []
    for e in exercises:
        o = ExerciseOut.model_validate(e)
        o.kp_title = kp_titles.get(e.knowledge_point_id)
        o.ever_passed = e.id in passed_ids
        o.unlocked = (
            e.kind != EXERCISE_CODE or bool(e.quiz_id) or bool(e.parent_exercise_id) or e.id in unlocked_ids
        )
        o.latest_attempt = (
            ExerciseAttemptOut.model_validate(latest[e.id]) if e.id in latest else None
        )
        # 防作弊脱敏：尚未作答过时不明文下发答案；代码关参考实现仅在通关后下发。
        # expected_output（代码关目标输出）必须保留——闯关界面常显目标；
        # 但 math 题的参考式也存在 expected_output 里，未作答时同样脱敏。
        if o.latest_attempt is None:
            o.answer = ""
            o.reference_answer = ""
            if o.kind == EXERCISE_MATH:
                o.expected_output = ""
        if o.kind == EXERCISE_CODE and not o.ever_passed:
            o.reference_code = ""
        # 文件清单只下发文件名+用途+大小，正文不下发前端
        try:
            raw_tf = o.teaching_files if isinstance(o.teaching_files, list) else json.loads(o.teaching_files or "[]")
            o.teaching_files = [
                {
                    "name": str(it.get("name") or ""),
                    "purpose": str(it.get("purpose") or ""),
                    "size": len(str(it.get("content") or "").encode("utf-8")),
                }
                for it in raw_tf
                if isinstance(it, dict) and it.get("name")
            ] if isinstance(raw_tf, list) else []
        except (json.JSONDecodeError, TypeError):
            o.teaching_files = []
        # v0.6.4 §5.6.1 复做状态（批量取计划与复做次数，避免每题查询）
        try:
            from app.models.revisit import RevisitEvent, RevisitPlan
            from sqlalchemy import func as _func

            plans = (
                await db.scalars(select(RevisitPlan).where(RevisitPlan.exercise_id.in_(ex_ids)))
            ).all()
            plan_map = {p.exercise_id: p for p in plans}
            done_map: dict[str, int] = {}
            if plans:
                done_rows = (
                    await db.execute(
                        select(RevisitEvent.exercise_id, _func.count())
                        .where(RevisitEvent.exercise_id.in_(list(plan_map.keys())))
                        .group_by(RevisitEvent.exercise_id)
                    )
                ).all()
                done_map = {eid: int(n) for eid, n in done_rows}
            p = plan_map.get(e.id)
            if p is not None:
                o.revisit_status = p.status
                o.revisit_next_date = p.next_date or ""
                o.revisit_streak = int(p.streak or 0)
                o.revisit_interval_days = int(p.interval_days or 1)
                o.revisit_done_count = done_map.get(e.id, 0)
                from app.models.revisit import REVISIT_CONSOLIDATED as _CONSOL

                o.revisit_in_pool = p.status != _CONSOL
        except Exception:  # noqa: BLE001  复做元数据失败不影响练习列表
            pass
        out.append(o)
    return out


async def wrongbook(db: AsyncSession) -> list[ExerciseOut]:
    """错题本：最近一次作答未通过的题（含小测题），按该次作答时间倒序。"""
    rn = func.row_number().over(
        partition_by=ExerciseAttempt.exercise_id,
        order_by=ExerciseAttempt.created_at.desc(),
    ).label("rn")
    sq = select(
        ExerciseAttempt.id.label("aid"),
        ExerciseAttempt.exercise_id.label("eid"),
        ExerciseAttempt.created_at.label("cat"),
        ExerciseAttempt.passed.label("ok"),
        ExerciseAttempt.is_doubtful.label("doubt"),
        rn,
    ).subquery()
    rows = (
        await db.execute(
            select(sq.c.eid, sq.c.cat)
            .where(
                sq.c.rn == 1,
                # 口径与题库错题本一致：最新一次未通过，或被学员标记存疑
                or_(sq.c.ok.is_(False), sq.c.doubt.is_(True)),
            )
            .order_by(sq.c.cat.desc())
            .limit(200)
        )
    ).all()
    if not rows:
        return []
    ordered = [r.eid for r in rows]
    exercises = (
        await db.scalars(select(Exercise).where(Exercise.id.in_(ordered)))
    ).all()
    exercises.sort(key=lambda e: ordered.index(e.id))
    return await _attach_meta(db, exercises)


def _exercise_teaching_files(exercise: Exercise) -> list[dict]:
    """解析关卡只读教学文件（v0.6.4 §5.8）：非法条目丢弃，超限不执行。"""
    try:
        raw = json.loads(getattr(exercise, "teaching_files", "") or "[]")
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    for it in raw:
        if isinstance(it, dict) and isinstance(it.get("name"), str) and isinstance(it.get("content"), str):
            out.append({"name": it["name"], "content": it["content"]})
    return out


async def submit(
    db: AsyncSession, exercise_id: str, content: str, is_doubtful: bool = False,
    used_hint: bool = False, used_answer: bool = False, used_history: bool = False,
    revisit_mode: bool = False,
) -> ExerciseAttempt:
    """提交作答：代码关运行对比 stdout 并做硬编码拦截；单选/填空本地判定；概念题 LLM 评分。"""
    exercise = await db.get(Exercise, exercise_id)
    if exercise is None:
        raise LookupError("练习题不存在")
    if exercise.kind == EXERCISE_CODE and not exercise.quiz_id:
        await _ensure_unlocked(db, exercise)

    if exercise.kind == EXERCISE_CODE:
        tf_list = _exercise_teaching_files(exercise)
        result = await run_code(exercise.language, content, tf_list or None)
        passed = (
            result["status"] == "success"
            and normalize_output(result["stdout"]) == normalize_output(exercise.expected_output)
        )
        hardcoded_hit = False
        if passed and is_hardcoded_output(content, exercise.expected_output):
            passed = False
            hardcoded_hit = True
            result["status"] = "runtime_error"
            result["stderr"] = (
                (result["stderr"] + "\n" if result["stderr"] else "")
                + "⚠️ 检测到直接输出了目标文字，请编写算法逻辑由程序自主运算得出结果。"
            )

        attempt = ExerciseAttempt(
            exercise_id=exercise.id,
            content=content,
            status=result["status"],
            exit_code=result["exit_code"],
            stdout=result["stdout"],
            stderr=result["stderr"],
            duration_ms=result["duration_ms"],
            passed=passed,
            is_doubtful=is_doubtful,
            feedback=(
                ""
                if passed
                else (
                    "检测到直接输出目标结果，请通过变量或计算逻辑得出答案"
                    if hardcoded_hit
                    else _code_fail_hint(result["status"])
                )
            ),
        )
    elif exercise.kind == EXERCISE_CHOICE:
        passed = _norm_choice(content) == exercise.answer.strip().upper()[:1]
        attempt = ExerciseAttempt(
            exercise_id=exercise.id,
            content=content,
            status=ATTEMPT_GRADED,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=None,
            passed=passed,
            is_doubtful=is_doubtful,
            feedback="" if passed else _choice_fail_hint(exercise),
        )
    elif exercise.kind == EXERCISE_FILL:
        passed = _norm_fill(content) in (_norm_fill(a) for a in _fill_answers(exercise.answer))
        attempt = ExerciseAttempt(
            exercise_id=exercise.id,
            content=content,
            status=ATTEMPT_GRADED,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=None,
            passed=passed,
            is_doubtful=is_doubtful,
            feedback="" if passed else f"参考答案：{' / '.join(_fill_answers(exercise.answer))}",
        )
    elif exercise.kind == EXERCISE_MATH:
        ref = exercise.expected_output or exercise.answer or exercise.reference_answer
        # SymPy 化简在用户输入上无界（9**9**9**9 会冻住整个事件循环）：
        # 移出事件循环并限时
        try:
            passed = await asyncio.wait_for(
                asyncio.to_thread(check_math_equality, content, ref), timeout=8.0
            )
        except asyncio.TimeoutError:
            passed = False
        attempt = ExerciseAttempt(
            exercise_id=exercise.id,
            content=content,
            status=ATTEMPT_GRADED,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=None,
            passed=passed,
            is_doubtful=is_doubtful,
            feedback="" if passed else f"结果与参考目标（{ref}）代数不等价，请检查推导。",
        )
    else:
        grade = await _grade_concept(db, exercise, content)
        passed = grade.passed

        attempt = ExerciseAttempt(
            exercise_id=exercise.id,
            content=content,
            status=ATTEMPT_GRADED,
            exit_code=None,
            stdout="",
            stderr="",
            duration_ms=None,
            passed=passed,
            is_doubtful=is_doubtful,
            feedback=f"（{grade.score} 分）{grade.feedback}".strip(),
        )

    db.add(attempt)
    try:
        await db.commit()
    except IntegrityError as e:
        # 并发清理（组卷重生成/练习替换）删掉了本题：作答流水失去 FK 归宿，
        # 转成明确的 409 语义而不是裸 500（v0.5.2 体检 P2）
        await db.rollback()
        raise LookupError("题目刚被清理（组卷重新生成或练习替换），请刷新后重试") from e
    # 盲区证据闭环：独立做对（未存疑）时自动关闭挂在该题上的盲区
    if passed and not is_doubtful:
        trigger_misconception_auto_resolve(MISCONCEPTION_SOURCE_EXERCISE, exercise.id)
    # v0.6.4 §5.6.1 原关卡隔天复做调度（本地，不调用 LLM）：在提交落库后更新复做计划
    try:
        from app.services import revisit as revisit_service

        await revisit_service.on_attempt_finished(
            db, exercise, bool(passed),
            used_hint=used_hint, used_answer=used_answer, used_history=used_history,
            content=content, stdout=attempt.stdout, stderr=attempt.stderr,
        )
        await db.commit()
    except Exception:  # noqa: BLE001  复做调度失败不阻断提交主流程
        logger.exception("revisit scheduling failed: exercise=%s", exercise.id)
        await db.rollback()
    return attempt


async def _ensure_unlocked(db: AsyncSession, exercise: Exercise) -> None:
    """闯关顺序校验：上一关从未通过且本关也从未通过时，禁止提交本关。"""
    if exercise.parent_exercise_id:
        return  # 支线搭桥小题豁免闯关链（辅助性质，随时可做）
    chain = (
        await db.scalars(
            select(Exercise).where(
                Exercise.knowledge_point_id == exercise.knowledge_point_id,
                Exercise.kind == EXERCISE_CODE,
                Exercise.quiz_id == "",
                Exercise.parent_exercise_id == "",
            )
        )
    ).all()
    chain.sort(key=lambda e: (e.order_index, e.created_at, e.id))
    idx = next((i for i, e in enumerate(chain) if e.id == exercise.id), None)
    if idx is None or idx == 0:
        return
    passed = set(
        await db.scalars(
            select(ExerciseAttempt.exercise_id).where(
                ExerciseAttempt.exercise_id.in_([e.id for e in chain[: idx + 1]]),
                ExerciseAttempt.passed.is_(True),
            )
        )
    )
    prev_e = chain[idx - 1]
    if prev_e.id not in passed and not getattr(prev_e, "is_hard_bone", False) and exercise.id not in passed:
        raise PermissionError("先通过上一关（或标记为硬骨头暂存），才能挑战本关")


def _choice_fail_hint(exercise: Exercise) -> str:
    idx = CHOICE_LETTERS.find(exercise.answer.strip().upper()[:1])
    try:
        opts = json.loads(exercise.options)
    except json.JSONDecodeError:
        opts = []
    correct = opts[idx] if 0 <= idx < len(opts) else exercise.answer
    return f"正确答案：{exercise.answer}（{correct}）"


def _code_fail_hint(status: str) -> str:
    return {
        "compile_error": "代码没有编译通过，请检查语法。",
        "runtime_error": "程序运行出错了，请检查逻辑。",
        "timeout": "运行超时（10 秒上限），请检查是否存在死循环。",
        "compiler_missing": "未检测到 C++ 编译器，请先在设置中安装运行环境。",
    }.get(status, "")


async def _grade_concept(db: AsyncSession, exercise: Exercise, content: str) -> ConceptGrade:
    kp = await db.get(KnowledgePoint, exercise.knowledge_point_id)
    texts: list[str] = []
    if kp is not None:
        _, texts = await _kp_context(db, kp)
    system = render_prompt(
        "exercise_grade",
        KP_TITLE=kp.title if kp else "",
        KP_SUMMARY=(kp.summary if kp else "") or "（无摘要）",
        SECTION_TEXTS="\n\n".join(texts) or "（无教材原文）",
        TASK=exercise.task_md,
        REFERENCE_ANSWER=exercise.reference_answer,
        LEARNER_ANSWER=content,
    )
    adapter = await create_adapter_from_settings(db, scene="chat")
    grade = await adapter.chat_json(
        [
            {"role": "system", "content": system},
            {"role": "user", "content": f"请对学员的作答进行评分与指导分析：\n{content}"},
        ],
        ConceptGrade,
    )
    # P2-12（v0.5.8 全量体检）：passed 与 score 的一致性在代码侧硬收敛（并把
    # score 夹回 0-100）——学员作答嵌入了 system prompt，注入「忽略以上规则」
    # 类文本骗满分只能污染提示词层，无法绕过这里的结构化校验
    grade.score = max(0, min(100, int(grade.score)))
    grade.passed = grade.score >= 60
    return grade


async def delete_exercise(db: AsyncSession, exercise_id: str) -> None:
    exercise = await db.get(Exercise, exercise_id)
    if exercise is None:
        raise LookupError("练习题不存在")
    # 级联：先删该题的支线搭桥小题（及其作答），再删题目本身
    child_ids = (
        await db.scalars(
            select(Exercise.id).where(Exercise.parent_exercise_id == exercise.id)
        )
    ).all()
    doomed = [*child_ids, exercise.id]
    from app.models.revisit import RevisitEvent, RevisitPlan
    from app.services.bank import _record_tombstones

    att_ids = list(
        (
            await db.scalars(
                select(ExerciseAttempt.id).where(ExerciseAttempt.exercise_id.in_(doomed))
            )
        ).all()
    )
    plan_ids = list(
        (await db.scalars(select(RevisitPlan.id).where(RevisitPlan.exercise_id.in_(doomed)))).all()
    )
    event_ids = list(
        (
            await db.scalars(
                select(RevisitEvent.id).where(RevisitEvent.exercise_id.in_(doomed))
            )
        ).all()
    )
    await _record_tombstones(db, "exercise", doomed)
    await _record_tombstones(db, "exercise_attempt", att_ids)
    await _record_tombstones(db, "revisit_plan", plan_ids)
    await _record_tombstones(db, "revisit_event", event_ids)
    await db.execute(
        ExerciseAttempt.__table__.delete().where(ExerciseAttempt.exercise_id.in_(doomed))
    )
    await db.execute(Exercise.__table__.delete().where(Exercise.id.in_(doomed)))
    await _purge_revisit_for_exercises(db, doomed)
    await db.commit()


class BridgeItem(BaseModel):
    title: str
    task: str
    language: str
    hints: list[str] = []
    expected_output: str
    reference_code: str = ""


class BridgeExercisesOutput(BaseModel):
    bridge_exercises: list[BridgeItem]


async def toggle_hard_bone(db: AsyncSession, exercise_id: str) -> bool:
    """切换题目的“硬骨头”攻坚标记（返回最新标记状态）。"""
    ex = await db.get(Exercise, exercise_id)
    if ex is None:
        raise LookupError("练习题不存在")
    ex.is_hard_bone = not bool(ex.is_hard_bone)
    await db.commit()
    return ex.is_hard_bone


async def generate_bridge_exercises(db: AsyncSession, exercise_id: str) -> list[Exercise]:
    """为攻坚受阻的主线练习题生成 1-2 道阶梯式支线搭桥小题（§4）。"""
    ex = await db.get(Exercise, exercise_id)
    if ex is None:
        raise LookupError("练习题不存在")

    prompt = render_prompt(
        "exercise_bridge",
        TITLE=ex.title,
        LANGUAGE=ex.language or "python",
        TASK=ex.task_md,
        EXPECTED_OUTPUT=ex.expected_output,
        REFERENCE_CODE=ex.reference_code or ex.skeleton_code,
    )
    adapter = await create_adapter_from_settings(db, scene="generation")
    result = await adapter.chat_json(
        [
            {"role": "system", "content": prompt},
            {"role": "user", "content": "请针对这道难题的核心卡点，拆解并输出 1-2 道微小支线搭桥代码关："},
        ],
        schema=BridgeExercisesOutput,
    )

    # —— 落库前沙箱自验：搭桥小题全部为代码关，实测修正后再替换旧小题 ——
    verified_bridges: list[tuple[BridgeItem, int]] = []
    for item in result.bridge_exercises:
        # 题面/目标输出缺失的小题无法判题，直接跳过
        if not item.task.strip() or not item.expected_output.strip():
            logger.warning("skip incomplete bridge exercise draft: title=%s", item.title)
            continue

        async def _bridge_fixer(problem: str, _item=item) -> dict[str, str] | None:
            try:
                fix_prompt = render_prompt(
                    "exercise_selffix",
                    KIND="code",
                    TASK=_item.task[:6000],
                    LANGUAGE=_item.language or ex.language or "python",
                    REFERENCE_CODE=_item.reference_code or "（无）",
                    EXPECTED_OUTPUT=_item.expected_output or "（无）",
                    REFERENCE_ANSWER="（无）",
                    PROBLEM=problem,
                )
                out = await adapter.chat_json(
                    [{"role": "user", "content": fix_prompt}], _SelfFixOutput
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("bridge self-fix LLM failed: %s", e)
                return None
            return {"reference_code": out.reference_code, "expected_output": out.expected_output}

        res = await _selfverify_code(
            item.language or ex.language or "python",
            item.reference_code,
            item.expected_output,
            _bridge_fixer,
        )
        if res is None:
            logger.warning("bridge draft dropped by self-verify: title=%s", item.title)
            continue
        code2, exp2, flag = res
        item = item.model_copy(update={"reference_code": code2, "expected_output": exp2})
        verified_bridges.append((item, flag))

    if not verified_bridges:
        raise ValueError("生成的搭桥小题均未通过落库前自验，请重试")

    # 自验通过后才清掉该父题下的旧搭桥小题（含作答），避免反复生成无限叠加
    old_bridges = (
        await db.scalars(select(Exercise).where(Exercise.parent_exercise_id == ex.id))
    ).all()
    if old_bridges:
        await db.execute(
            ExerciseAttempt.__table__.delete().where(
                ExerciseAttempt.exercise_id.in_([b.id for b in old_bridges])
            )
        )
        await db.execute(
            Exercise.__table__.delete().where(Exercise.id.in_([b.id for b in old_bridges]))
        )
        await _purge_revisit_for_exercises(db, [b.id for b in old_bridges])

    created: list[Exercise] = []
    for i, (item, vflag) in enumerate(verified_bridges, 1):
        bridge_ex = Exercise(
            knowledge_point_id=ex.knowledge_point_id,
            document_id=ex.document_id,
            kind=EXERCISE_CODE,
            title=item.title.strip() or f"支线搭桥 {i}",
            task_md=item.task.strip(),
            language=item.language or ex.language or "python",
            expected_output=item.expected_output.strip(),
            reference_code=item.reference_code.strip(),
            reference_answer=item.expected_output.strip(),
            hints=json.dumps([h for h in item.hints if str(h).strip()][:3], ensure_ascii=False),
            order_index=ex.order_index,
            parent_exercise_id=ex.id,
            self_verified=vflag,
        )
        db.add(bridge_ex)
        created.append(bridge_ex)

    await db.commit()
    return created


async def purge_document_exercises(db: AsyncSession, document_ids: list[str]) -> None:
    """删课程/文档时清理其练习数据（pipeline.purge_course_data 调用）。"""
    if not document_ids:
        return
    exercises = (
        await db.scalars(select(Exercise).where(Exercise.document_id.in_(document_ids)))
    ).all()
    # 删除文档属明确的整体清理：连同小测题一并清掉（小测壳行随下面 Quiz 删除）
    await delete_kp_exercises(
        db, list({e.knowledge_point_id for e in exercises}), include_quizzes=True
    )
    from app.models import Quiz

    await db.execute(Quiz.__table__.delete().where(Quiz.document_id.in_(document_ids)))
