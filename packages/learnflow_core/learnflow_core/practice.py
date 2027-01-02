"""共享练习、测验与复做规则（批次 3 第一轮）。

纯逻辑模块：不导入桌面 ``app.*`` 或云端 ``server.*``，不访问数据库。
供云端 server 直接复用；判分规则、草稿校验与隔天复做调度与桌面既有口径保持一致。
"""
from __future__ import annotations

import ast
import json
import math
import re
from datetime import date, timedelta
from typing import Annotated, Any

from pydantic import BaseModel, StringConstraints, field_validator

# ----------------------------------------------------
# 常量（对齐桌面 models/exercise.py、models/revisit.py）
# ----------------------------------------------------
EXERCISE_CODE = "code"
EXERCISE_CONCEPT = "concept"
EXERCISE_CHOICE = "choice"
EXERCISE_FILL = "fill"
EXERCISE_MATH = "math"
EXERCISE_KINDS = (EXERCISE_CODE, EXERCISE_CONCEPT, EXERCISE_CHOICE, EXERCISE_FILL, EXERCISE_MATH)

ATTEMPT_GRADED = "graded"
WEB_CODE_UNSUPPORTED_STATUS = "unsupported"
WEB_CODE_UNSUPPORTED_FEEDBACK = (
    "网页端暂不支持运行代码，无法自动判分，本题不会计为通过；"
    "可查看代码与 AI 讲解，或在桌面客户端运行验证。"
)

SELF_VERIFIED_NONE = 0
SELF_VERIFIED_PASSED = 1
SELF_VERIFIED_CALIBRATED = 2

REVISIT_WAITING = "waiting"
REVISIT_NEED_FIX = "need_fix"
REVISIT_CONSOLIDATED = "consolidated"

REVISIT_RESULT_INDEPENDENT = "independent"
REVISIT_RESULT_ASSISTED = "assisted"
REVISIT_RESULT_FAILED = "failed"

REVISIT_INTERVALS = (1, 3, 7, 14)
REVISIT_CONSOLIDATE_STREAK = 3
REVISIT_CONSOLIDATE_LAST_GAP = 7
REVISIT_DAILY_RECOMMEND = 5

EXERCISE_TITLE_MAX = 200
CHOICE_LETTERS = "ABCDEFG"
MAX_ATTEMPT_LENGTH = 64_000
MAX_TASK_LENGTH = 20_000
MAX_OPTION_LENGTH = 2_000
MAX_TEACHING_TOTAL_BYTES = 1024 * 1024
MAX_TEACHING_FILE_CHARS = 1024 * 1024

LANG_ALIASES = {
    "python": "python",
    "py": "python",
    "python3": "python",
    "cpp": "cpp",
    "c++": "cpp",
    "cxx": "cpp",
    "cc": "cpp",
}

_TEACHING_FILE_EXTS = {".txt", ".csv", ".json", ".h", ".hpp", ".hh", ".hxx"}


def normalize_language(value: str) -> str:
    return LANG_ALIASES.get((value or "").strip().lower(), "")


# ----------------------------------------------------
# 请求 / 草稿模型
# ----------------------------------------------------
class ExerciseGenerateRequest(BaseModel):
    knowledge_point_id: str
    language: str = "python"
    count: int = 0

    @field_validator("language")
    @classmethod
    def _normalize_lang(cls, v: str) -> str:
        return normalize_language(v) or "python"

    @field_validator("count")
    @classmethod
    def _clamp_count(cls, v: int) -> int:
        return max(0, min(4, int(v)))


class QuizGenerateRequest(BaseModel):
    document_id: str
    kp_ids: list[str]
    language: str = "python"
    per_kp: int = 1

    @field_validator("kp_ids")
    @classmethod
    def _require_kps(cls, v: list[str]) -> list[str]:
        kps = [k for k in v if str(k).strip()]
        if not kps:
            raise ValueError("至少选择一个知识点")
        return kps

    @field_validator("language")
    @classmethod
    def _normalize_lang(cls, v: str) -> str:
        return normalize_language(v) or "python"

    @field_validator("per_kp")
    @classmethod
    def _clamp_per_kp(cls, v: int) -> int:
        return max(1, min(3, int(v)))


class ExerciseSubmitRequest(BaseModel):
    content: str
    is_doubtful: bool = False
    used_hint: bool = False
    used_answer: bool = False
    used_history: bool = False
    revisit_mode: bool = False
    # 云端幂等扩展字段（旧前端不传也可正常工作）
    attempt_id: str | None = None
    request_id: str | None = None

    @field_validator("content")
    @classmethod
    def _content_size(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("提交内容为空")
        if len(v) > MAX_ATTEMPT_LENGTH:
            raise ValueError("提交内容过长（上限 64K 字符）")
        return v


class TeachingFileItem(BaseModel):
    name: Annotated[str, StringConstraints(max_length=64)]
    content: Annotated[str, StringConstraints(max_length=MAX_TEACHING_FILE_CHARS)]
    purpose: str = ""

    @field_validator("name")
    @classmethod
    def _valid_name(cls, v: str) -> str:
        name = (v or "").strip()
        if not name or "/" in name or "\\" in name or ".." in name or ":" in name:
            raise ValueError("教学文件名非法")
        stem, ext = name.rsplit(".", 1) if "." in name else (name, "")
        if not stem or ("." + ext.lower()) not in _TEACHING_FILE_EXTS:
            raise ValueError("不支持的教学文件类型（仅允许 txt/csv/json 与 C/C++ 头文件）")
        return name


class ExerciseDraftItem(BaseModel):
    kind: str
    title: str
    task: Annotated[str, StringConstraints(max_length=MAX_TASK_LENGTH)]
    language: str = ""
    skeleton_code: str = ""
    expected_output: str = ""
    reference_answer: str = ""
    reference_code: str = ""
    hints: list[str] = []
    options: list[Annotated[str, StringConstraints(max_length=MAX_OPTION_LENGTH)]] = []
    answer: str | list[str] = ""
    kp_index: int = 0
    teaching_files: list[TeachingFileItem] = []

    @field_validator("kind")
    @classmethod
    def _valid_kind(cls, v: str) -> str:
        k = v.strip().lower()
        if k not in EXERCISE_KINDS:
            raise ValueError(f"未知的题型 {v}")
        return k

    @field_validator("language")
    @classmethod
    def _normalize_lang(cls, v: str) -> str:
        return normalize_language(v)

    def resolved_language(self, fallback: str) -> str:
        return self.language or fallback

    def _answer_list(self) -> list[str]:
        if isinstance(self.answer, list):
            return [str(x) for x in self.answer]
        return [self.answer] if self.answer else []

    def answer_letter(self) -> str:
        for raw in self._answer_list():
            t = str(raw).strip().upper().rstrip(".")
            if t in CHOICE_LETTERS:
                return t
            if t.isdigit():
                i = int(t)
                if 1 <= i <= len(CHOICE_LETTERS):
                    return CHOICE_LETTERS[i - 1]
        return ""

    def stored_answer(self) -> str:
        if self.kind == EXERCISE_CHOICE:
            return self.answer_letter()
        if self.kind == EXERCISE_FILL:
            return json.dumps(
                [a for a in self._answer_list() if str(a).strip()], ensure_ascii=False
            )
        return ""

    def is_complete(self) -> bool:
        if self.kind == EXERCISE_CODE:
            return bool(
                self.task.strip()
                and self.expected_output.strip()
                and (self.skeleton_code.strip() or self.reference_code.strip())
            )
        if self.kind == EXERCISE_CHOICE:
            return bool(self.task.strip() and len(self.options) >= 2 and self.answer_letter())
        if self.kind == EXERCISE_FILL:
            return bool(self.task.strip() and any(str(a).strip() for a in self._answer_list()))
        if self.kind == EXERCISE_MATH:
            return bool(
                self.task.strip()
                and (self.expected_output.strip() or self.reference_answer.strip())
            )
        return bool(self.task.strip() and self.reference_answer.strip())


class ExerciseDraftSet(BaseModel):
    exercises: list[ExerciseDraftItem] = []

    @field_validator("exercises")
    @classmethod
    def _non_empty(cls, v: list[ExerciseDraftItem]) -> list[ExerciseDraftItem]:
        if not v:
            raise ValueError("模型未返回任何练习题")
        return v


class ConceptGrade(BaseModel):
    passed: bool
    score: int = 0
    feedback: str = ""

    @field_validator("score")
    @classmethod
    def _score_range(cls, v: Any) -> int:
        return max(0, min(100, int(v)))


class BridgeItem(BaseModel):
    title: str
    task: str
    language: str = ""
    hints: list[str] = []
    expected_output: str
    reference_code: str = ""


class BridgeExercisesOutput(BaseModel):
    bridge_exercises: list[BridgeItem]


# ----------------------------------------------------
# 判分（与桌面 exercise.py 同口径）
# ----------------------------------------------------
def normalize_output(s: str) -> str:
    lines = [ln.rstrip() for ln in s.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def norm_fill(s: str) -> str:
    return "".join(normalize_output(s).split()).lower()


def norm_choice(s: str) -> str:
    t = (s or "").strip().upper()
    return t[:1] if t and t[0] in CHOICE_LETTERS else t


def fill_answers(answer_json: str) -> list[str]:
    try:
        data = json.loads(answer_json)
        return [str(x) for x in data] if isinstance(data, list) else [str(data)]
    except (json.JSONDecodeError, TypeError):
        return [answer_json] if answer_json else []


def _is_hardcoded_python(content: str) -> bool | None:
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
            return False
        for arg in stmt.value.args:
            if isinstance(arg, ast.Constant):
                continue
            if isinstance(arg, ast.JoinedStr) and not any(
                isinstance(v, ast.FormattedValue) for v in arg.values
            ):
                continue
            return False
    return True


_CPP_COMMENT_RE = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_CPP_STRING_RE = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'', re.DOTALL)
_CPP_OUTPUT_RE = re.compile(
    r"(?:std::)?\w*cout\b[^;]*;|printf\s*\([^;]*\)\s*;", re.DOTALL
)


def _is_hardcoded_cpp(content: str) -> bool:
    text = _CPP_COMMENT_RE.sub(" ", content)
    text = _CPP_STRING_RE.sub('""', text)
    text = re.sub(r"^\s*#\s*include[^\n]*", " ", text, flags=re.MULTILINE)
    text = re.sub(r"^\s*#[^\n]*", " ", text, flags=re.MULTILINE)
    if re.search(r"\b(?:for|while|if|else|switch|case|def|class)\b", text):
        return False
    if re.search(r"[+\-*/%]", text):
        return False
    outputs = _CPP_OUTPUT_RE.findall(text)
    if not outputs:
        return False
    rest = _CPP_OUTPUT_RE.sub(" ", text)
    rest = re.sub(
        r"\b(?:using|namespace|std|int|void|main|return|char|const)\b", " ", rest
    )
    rest = re.sub(r"\b0\b", " ", rest)
    rest = re.sub(r"[{}();,<>]", " ", rest)
    return not rest.strip()


def is_hardcoded_output(content: str, expected_output: str) -> bool:
    norm_exp = normalize_output(expected_output)
    if not norm_exp or len(norm_exp) < 3:
        return False
    verdict = _is_hardcoded_python(content)
    if verdict is not None:
        return verdict
    return _is_hardcoded_cpp(content)


# 数学表达式：AST 白名单 + 数值等价兜底（无 SymPy 依赖；若环境装有 SymPy 则优先化简）
_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.FloorDiv)
_ALLOWED_UNARYOPS = (ast.UAdd, ast.USub)
_ALLOWED_NAMES = frozenset("x y z t a b c n".split())
_MATH_FUNCS = {
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "asin": math.asin,
    "acos": math.acos,
    "atan": math.atan,
    "sinh": math.sinh,
    "cosh": math.cosh,
    "tanh": math.tanh,
    "exp": math.exp,
    "log": math.log,
    "ln": math.log,
    "log2": math.log2,
    "log10": math.log10,
    "sqrt": math.sqrt,
    "Abs": abs,
    "abs": abs,
    "floor": math.floor,
    "ceiling": math.ceil,
    "factorial": math.factorial,
}


class _MathUnsafe(ValueError):
    pass


def _validate_math_ast(expr: str) -> ast.Expression:
    if len(expr) > 500:
        raise _MathUnsafe("表达式过长")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as exc:
        raise _MathUnsafe(str(exc)) from exc
    if sum(1 for _ in ast.walk(tree)) > 400:
        raise _MathUnsafe("表达式过于复杂")
    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Load, *_ALLOWED_BINOPS, *_ALLOWED_UNARYOPS)):
            continue
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, _ALLOWED_BINOPS):
                raise _MathUnsafe("不支持的运算符")
            if isinstance(node.op, ast.Pow):
                if isinstance(node.right, ast.BinOp) and isinstance(node.right.op, ast.Pow):
                    raise _MathUnsafe("不允许幂塔")
                if isinstance(node.right, ast.Constant) and isinstance(node.right.value, (int, float)):
                    if abs(node.right.value) > 10000:
                        raise _MathUnsafe("指数过大")
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, _ALLOWED_UNARYOPS):
                raise _MathUnsafe("不支持的一元运算")
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _MATH_FUNCS:
                raise _MathUnsafe("不支持的函数")
            if node.keywords:
                raise _MathUnsafe("函数不支持关键字参数")
            if node.func.id == "factorial":
                if any(isinstance(a, ast.Call) for a in node.args):
                    raise _MathUnsafe("阶乘参数不允许嵌套调用")
        elif isinstance(node, (ast.Name, ast.Constant)):
            if isinstance(node, ast.Name) and node.id not in _ALLOWED_NAMES and node.id not in (
                "pi",
                "E",
            ):
                raise _MathUnsafe(f"未知符号 {node.id}")
            if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
                raise _MathUnsafe("只允许数字常量")
        else:
            raise _MathUnsafe(f"不支持的语法 {type(node).__name__}")
    return tree


def _eval_math_node(node: ast.AST, env: dict[str, float]) -> float:
    if isinstance(node, ast.Expression):
        return _eval_math_node(node.body, env)
    if isinstance(node, ast.Constant):
        return float(node.value)
    if isinstance(node, ast.Name):
        if node.id == "pi":
            return math.pi
        if node.id == "E":
            return math.e
        return float(env[node.id])
    if isinstance(node, ast.UnaryOp):
        val = _eval_math_node(node.operand, env)
        return +val if isinstance(node.op, ast.UAdd) else -val
    if isinstance(node, ast.BinOp):
        left = _eval_math_node(node.left, env)
        right = _eval_math_node(node.right, env)
        if isinstance(node.op, ast.Add):
            return left + right
        if isinstance(node.op, ast.Sub):
            return left - right
        if isinstance(node.op, ast.Mult):
            return left * right
        if isinstance(node.op, ast.Div):
            return left / right
        if isinstance(node.op, ast.FloorDiv):
            return left // right
        if isinstance(node.op, ast.Mod):
            return left % right
        if isinstance(node.op, ast.Pow):
            if abs(right) > 1000 or abs(left) > 1e12:
                raise OverflowError
            return left**right
    if isinstance(node, ast.Call):
        fn = _MATH_FUNCS[node.func.id]  # type: ignore[union-attr]
        args = [_eval_math_node(a, env) for a in node.args]
        if fn is math.factorial:
            if len(args) != 1 or args[0] < 0 or args[0] > 10000 or args[0] != int(args[0]):
                raise ValueError("factorial 参数非法")
            return float(math.factorial(int(args[0])))
        return float(fn(*args))
    raise _MathUnsafe("无法求值")


def _names_in(tree: ast.Expression) -> set[str]:
    return {
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name) and node.id in _ALLOWED_NAMES
    }


def _normalized_expr(expr: str) -> str:
    return "".join(expr.replace("^", "**").split()).lower()


def check_math_equality(user_expr_str: str, expected_expr_str: str) -> bool:
    """校验数学表达式与参考目标的代数/数值等价性（安全、无代码执行）。"""
    u_str = (user_expr_str or "").strip()
    e_str = (expected_expr_str or "").strip()
    if not u_str or not e_str:
        return False
    if u_str == e_str:
        return True
    if _normalized_expr(u_str) == _normalized_expr(e_str):
        return True
    try:
        u_tree = _validate_math_ast(u_str.replace("^", "**"))
        e_tree = _validate_math_ast(e_str.replace("^", "**"))
    except _MathUnsafe:
        return False
    # 环境若装有 SymPy，先走代数化简（与桌面口径一致）
    try:
        import sympy as sp  # type: ignore

        symbols = {name: sp.Symbol(name) for name in _ALLOWED_NAMES}
        diff = sp.simplify(
            sp.sympify(u_str.replace("^", "**"), locals=symbols)
            - sp.sympify(e_str.replace("^", "**"), locals=symbols)
        )
        return bool(diff == 0)
    except Exception:  # noqa: BLE001
        pass
    names = sorted(_names_in(u_tree) | _names_in(e_tree))
    if not names:
        samples = [{}]
    else:
        base = (0.37, 0.71, 1.13, 1.57, 2.03, 2.71)
        samples = [{name: base[(i + j) % len(base)] for j, name in enumerate(names)} for i in range(6)]
    compared = 0
    for env in samples:
        try:
            uv = _eval_math_node(u_tree, env)
            ev = _eval_math_node(e_tree, env)
        except Exception:  # noqa: BLE001
            continue
        if not (math.isfinite(uv) and math.isfinite(ev)):
            continue
        if abs(uv - ev) > 1e-7 * max(1.0, abs(uv), abs(ev)):
            return False
        compared += 1
    return compared > 0


def grade_choice(content: str, answer: str, options_json: str) -> tuple[bool, str]:
    passed = norm_choice(content) == (answer or "").strip().upper()[:1]
    if passed:
        return True, ""
    idx = CHOICE_LETTERS.find((answer or "").strip().upper()[:1])
    try:
        opts = json.loads(options_json or "[]")
    except (json.JSONDecodeError, TypeError):
        opts = []
    correct = opts[idx] if 0 <= idx < len(opts) else answer
    return False, f"正确答案：{answer}（{correct}）"


def grade_fill(content: str, answer_json: str) -> tuple[bool, str]:
    answers = fill_answers(answer_json)
    passed = norm_fill(content) in (norm_fill(a) for a in answers)
    if passed:
        return True, ""
    return False, f"参考答案：{' / '.join(answers)}"


def grade_math(content: str, ref: str) -> tuple[bool, str]:
    passed = check_math_equality(content, ref)
    if passed:
        return True, ""
    return False, f"结果与参考目标（{ref}）代数不等价，请检查推导。"


# ----------------------------------------------------
# 复做调度纯逻辑（对齐桌面 services/revisit.py）
# ----------------------------------------------------
def parse_day(s: str | None) -> date | None:
    try:
        return date.fromisoformat((s or "").strip()[:10])
    except ValueError:
        return None


def next_interval(streak: int) -> int:
    idx = max(0, min(int(streak), len(REVISIT_INTERVALS) - 1))
    return REVISIT_INTERVALS[idx]


def day_not_due(next_date: str | None, now: date) -> bool:
    due = parse_day(next_date)
    if due is None:
        return False
    return due > now


def gap_days(last_done_date: str, created_at: str, now: date) -> int:
    last = parse_day(last_done_date)
    if last is None:
        created = parse_day(created_at)
        return max(1, (now - created).days) if created else 1
    return max(1, (now - last).days)


def initial_plan_state(
    *,
    exercise_id: str,
    document_id: str,
    knowledge_point_id: str,
    source: str,
    manual: bool,
    today: date,
    now_iso: str,
) -> dict[str, Any]:
    return {
        "id": None,
        "exercise_id": exercise_id,
        "document_id": document_id or "",
        "knowledge_point_id": knowledge_point_id or "",
        "source": source,
        "status": REVISIT_WAITING,
        "next_date": (today + timedelta(days=1)).isoformat(),
        "interval_days": 1,
        "streak": 0,
        "last_done_date": "",
        "skipped_date": "",
        "is_manual": bool(manual),
        "updated_at": now_iso,
        "created_at": now_iso,
    }


def ensure_plan_state(
    plan: dict[str, Any] | None,
    *,
    exercise_id: str,
    document_id: str,
    knowledge_point_id: str,
    source: str,
    manual: bool,
    today: date,
    now_iso: str,
) -> dict[str, Any]:
    if plan is None:
        return initial_plan_state(
            exercise_id=exercise_id,
            document_id=document_id,
            knowledge_point_id=knowledge_point_id,
            source=source,
            manual=manual,
            today=today,
            now_iso=now_iso,
        )
    if plan.get("status") == REVISIT_CONSOLIDATED and not manual:
        return plan
    if plan.get("status") == REVISIT_CONSOLIDATED and manual:
        plan["status"] = REVISIT_WAITING
        plan["streak"] = 0
        plan["interval_days"] = 1
        plan["next_date"] = (today + timedelta(days=1)).isoformat()
        plan["last_done_date"] = ""
        plan["skipped_date"] = ""
        plan["source"] = source
    if source and plan.get("source") != source:
        if int(plan.get("streak") or 0) == 0 and not plan.get("is_manual"):
            plan["source"] = source
    plan["updated_at"] = now_iso
    return plan


def apply_assist_marker(
    plan: dict[str, Any] | None,
    *,
    exercise_id: str,
    document_id: str,
    knowledge_point_id: str,
    kind: str,
    today: date,
    now_iso: str,
) -> dict[str, Any] | None:
    if kind == "favorite":
        return ensure_plan_state(
            plan,
            exercise_id=exercise_id,
            document_id=document_id,
            knowledge_point_id=knowledge_point_id,
            source="favorite",
            manual=True,
            today=today,
            now_iso=now_iso,
        )
    if kind in ("hint", "answer"):
        state = ensure_plan_state(
            plan,
            exercise_id=exercise_id,
            document_id=document_id,
            knowledge_point_id=knowledge_point_id,
            source=kind,
            manual=False,
            today=today,
            now_iso=now_iso,
        )
        if state.get("status") != REVISIT_CONSOLIDATED:
            state["updated_at"] = now_iso
        return state
    return None


def apply_manual_add(
    plan: dict[str, Any] | None,
    *,
    exercise_id: str,
    document_id: str,
    knowledge_point_id: str,
    today: date,
    now_iso: str,
) -> dict[str, Any]:
    return ensure_plan_state(
        plan,
        exercise_id=exercise_id,
        document_id=document_id,
        knowledge_point_id=knowledge_point_id,
        source="manual",
        manual=True,
        today=today,
        now_iso=now_iso,
    )


def apply_skip_today(
    plan: dict[str, Any] | None, today: date, now_iso: str
) -> dict[str, Any] | None:
    if plan is None or plan.get("status") == REVISIT_CONSOLIDATED:
        return plan
    plan["skipped_date"] = today.isoformat()
    plan["updated_at"] = now_iso
    return plan


def apply_attempt_finished(
    plan: dict[str, Any] | None,
    *,
    exercise_id: str,
    document_id: str,
    knowledge_point_id: str,
    passed: bool,
    assisted: bool,
    today: date,
    now_iso: str,
    content: str = "",
    stdout: str = "",
    stderr: str = "",
    used_hint: bool = False,
    used_answer: bool = False,
    used_history: bool = False,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """单次提交结束后的复做调度。

    返回 ``(new_plan_state_or_None, event_data_or_None)``。
    ``event_data`` 不含 ``id`` / ``plan_id`` / ``created_at``，由持久化层补齐。
    """
    if not passed:
        if plan is None:
            return (
                initial_plan_state(
                    exercise_id=exercise_id,
                    document_id=document_id,
                    knowledge_point_id=knowledge_point_id,
                    source="wrong",
                    manual=False,
                    today=today,
                    now_iso=now_iso,
                ),
                None,
            )
        if plan.get("status") == REVISIT_CONSOLIDATED:
            return plan, None
        if plan.get("last_done_date") == today.isoformat() and plan.get("status") == REVISIT_NEED_FIX:
            return plan, None
        plan["status"] = REVISIT_NEED_FIX
        plan["streak"] = 0
        plan["interval_days"] = 1
        plan["next_date"] = (today + timedelta(days=1)).isoformat()
        plan["last_done_date"] = today.isoformat()
        plan["skipped_date"] = ""
        plan["updated_at"] = now_iso
        # 与桌面既有实现保持同序：先更新 last_done_date，再计算 gap（失败事件记为 1）
        gap = gap_days(plan.get("last_done_date", ""), plan.get("created_at", ""), today)
        event = {
            "exercise_id": exercise_id,
            "day": today.isoformat(),
            "result": REVISIT_RESULT_FAILED,
            "used_hint": bool(used_hint),
            "used_answer": bool(used_answer),
            "used_history": bool(used_history),
            "content": (content or "")[:20000],
            "stdout": (stdout or "")[:8000],
            "stderr": (stderr or "")[:8000],
            "gap_days": gap,
            "status_after": plan["status"],
        }
        return plan, event

    if plan is None:
        return None, None
    if plan.get("status") == REVISIT_CONSOLIDATED:
        return plan, None
    due = parse_day(plan.get("next_date"))
    if due is not None and due > today:
        return plan, None
    if (
        plan.get("last_done_date") == today.isoformat()
        and plan.get("status") in (REVISIT_WAITING, REVISIT_NEED_FIX)
        and int(plan.get("streak") or 0) > 0
    ):
        return plan, None
    gap = gap_days(plan.get("last_done_date", ""), plan.get("created_at", ""), today)
    if assisted:
        plan["status"] = REVISIT_NEED_FIX
        plan["streak"] = 0
        plan["interval_days"] = 1
        plan["next_date"] = (today + timedelta(days=1)).isoformat()
        plan["last_done_date"] = today.isoformat()
        plan["skipped_date"] = ""
        result = REVISIT_RESULT_ASSISTED
    else:
        plan["streak"] = int(plan.get("streak") or 0) + 1
        plan["last_done_date"] = today.isoformat()
        plan["skipped_date"] = ""
        result = REVISIT_RESULT_INDEPENDENT
        if (
            plan["streak"] >= REVISIT_CONSOLIDATE_STREAK
            and gap >= REVISIT_CONSOLIDATE_LAST_GAP
        ):
            plan["status"] = REVISIT_CONSOLIDATED
            plan["next_date"] = ""
        else:
            plan["interval_days"] = next_interval(plan["streak"])
            plan["next_date"] = (today + timedelta(days=plan["interval_days"])).isoformat()
            plan["status"] = REVISIT_WAITING
    plan["updated_at"] = now_iso
    event = {
        "exercise_id": exercise_id,
        "day": today.isoformat(),
        "result": result,
        "used_hint": bool(used_hint),
        "used_answer": bool(used_answer),
        "used_history": bool(used_history),
        "content": (content or "")[:20000],
        "stdout": (stdout or "")[:8000],
        "stderr": (stderr or "")[:8000],
        "gap_days": gap,
        "status_after": plan["status"],
    }
    return plan, event


__all__ = [
    "ATTEMPT_GRADED",
    "BridgeExercisesOutput",
    "BridgeItem",
    "CHOICE_LETTERS",
    "ConceptGrade",
    "EXERCISE_CHOICE",
    "EXERCISE_CODE",
    "EXERCISE_CONCEPT",
    "EXERCISE_FILL",
    "EXERCISE_KINDS",
    "EXERCISE_MATH",
    "EXERCISE_TITLE_MAX",
    "ExerciseDraftItem",
    "ExerciseDraftSet",
    "ExerciseGenerateRequest",
    "ExerciseSubmitRequest",
    "LANG_ALIASES",
    "MAX_ATTEMPT_LENGTH",
    "MAX_OPTION_LENGTH",
    "MAX_TASK_LENGTH",
    "MAX_TEACHING_FILE_CHARS",
    "MAX_TEACHING_TOTAL_BYTES",
    "QuizGenerateRequest",
    "REVISIT_CONSOLIDATED",
    "REVISIT_CONSOLIDATE_LAST_GAP",
    "REVISIT_CONSOLIDATE_STREAK",
    "REVISIT_DAILY_RECOMMEND",
    "REVISIT_INTERVALS",
    "REVISIT_NEED_FIX",
    "REVISIT_RESULT_ASSISTED",
    "REVISIT_RESULT_FAILED",
    "REVISIT_RESULT_INDEPENDENT",
    "REVISIT_WAITING",
    "SELF_VERIFIED_CALIBRATED",
    "SELF_VERIFIED_NONE",
    "SELF_VERIFIED_PASSED",
    "TeachingFileItem",
    "WEB_CODE_UNSUPPORTED_FEEDBACK",
    "WEB_CODE_UNSUPPORTED_STATUS",
    "apply_assist_marker",
    "apply_attempt_finished",
    "apply_manual_add",
    "apply_skip_today",
    "check_math_equality",
    "day_not_due",
    "ensure_plan_state",
    "fill_answers",
    "gap_days",
    "grade_choice",
    "grade_fill",
    "grade_math",
    "initial_plan_state",
    "is_hardcoded_output",
    "next_interval",
    "norm_choice",
    "norm_fill",
    "normalize_language",
    "normalize_output",
    "parse_day",
]
