"""数学表达式安全约束与函数绘图（共享实现，供受限重计算子进程调用）。

- 复用桌面 api/math.py 的表达式白名单与区间约束；
- 重依赖 sympy / numpy / matplotlib 仅在渲染函数内延迟导入；
- 禁止属性链、下标、非白名单函数与爆炸性幂/阶乘，防 sympify 求值绕过。
"""
from __future__ import annotations

import ast
import io
import math
import os
import re
import tempfile
from typing import Any


class UnsafeExpression(ValueError):
    """表达式包含不允许的语法结构或调用。"""


_ALLOWED_BINOPS = (ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Pow, ast.Mod, ast.FloorDiv)
_ALLOWED_UNARYOPS = (ast.UAdd, ast.USub)

_ALLOWED_FUNCS = frozenset(
    """
    sin cos tan cot sec csc
    asin acos atan acot asec acsc atan2
    sinh cosh tanh asinh acosh atanh
    exp log log2 log10 ln sqrt cbrt root
    Abs abs sign floor ceiling frac
    factorial binomial gamma beta erf erfc
    Min Max re im arg conjugate
    zeta LambertW Ei Si Ci Shi Chi li li2
    simplify expand factor trigsimp radsimp nsimplify
    pi E oo zoo I
    Symbol
    """.split()
)

_BOUNDED_FUNCS = frozenset(
    "factorial binomial gamma beta zeta LambertW Ei Si Ci Shi Chi li li2".split()
)
_BOUNDED_ARG_LIMIT = 10_000

MAX_EXPRESSIONS_CHARS = 4000
MAX_LINES = 6
MAX_POINTS = 600
MAX_RANGE_SPAN = 10_000.0


def assert_math_expr_safe(expr: str, max_len: int = 500, max_nodes: int = 400) -> None:
    """校验表达式只含白名单语法；不安全时抛 UnsafeExpression。"""
    if len(expr) > max_len:
        raise UnsafeExpression(f"表达式过长（>{max_len} 字符）")
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError as e:
        raise UnsafeExpression(f"表达式语法错误：{e}") from e
    if sum(1 for _ in ast.walk(tree)) > max_nodes:
        raise UnsafeExpression("表达式过长或过于复杂")

    def _const_abs(node: Any) -> float | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return abs(float(node.value))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            return _const_abs(node.operand)
        return None

    for node in ast.walk(tree):
        if isinstance(node, (ast.Expression, ast.Load, *_ALLOWED_BINOPS, *_ALLOWED_UNARYOPS)):
            continue
        if isinstance(node, ast.BinOp):
            if not isinstance(node.op, _ALLOWED_BINOPS):
                raise UnsafeExpression(f"不允许的运算符：{type(node.op).__name__}")
            if isinstance(node.op, ast.Pow):
                if isinstance(node.right, ast.BinOp) and isinstance(node.right.op, ast.Pow):
                    raise UnsafeExpression("表达式包含嵌套幂运算（幂塔），会导致计算爆炸")
                for sub in ast.walk(node.right):
                    if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                        if sub.func.id in _BOUNDED_FUNCS:
                            raise UnsafeExpression("幂运算的指数部分不允许使用阶乘或组合数等爆炸性函数")
                mag = _const_abs(node.right)
                if mag is not None and mag > 10_000:
                    raise UnsafeExpression("指数过大，会导致计算爆炸")
        elif isinstance(node, ast.UnaryOp):
            if not isinstance(node.op, _ALLOWED_UNARYOPS):
                raise UnsafeExpression(f"不允许的一元运算符：{type(node.op).__name__}")
        elif isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
                raise UnsafeExpression("只允许调用白名单内的数学函数")
            if node.keywords:
                raise UnsafeExpression("函数调用不允许关键字参数")
            if node.func.id in _BOUNDED_FUNCS:
                for arg in node.args:
                    if isinstance(arg, ast.Call):
                        raise UnsafeExpression(f"{node.func.id} 的参数不允许再嵌套函数调用")
                    mag = _const_abs(arg)
                    if mag is None or mag > _BOUNDED_ARG_LIMIT:
                        raise UnsafeExpression(
                            f"{node.func.id} 的参数必须是绝对值 ≤ {_BOUNDED_ARG_LIMIT} 的数字常量"
                        )
        elif isinstance(node, (ast.Name, ast.Constant)):
            if isinstance(node, ast.Constant) and not isinstance(node.value, (int, float)):
                raise UnsafeExpression("只允许数字常量")
        else:
            raise UnsafeExpression(f"表达式包含不允许的语法：{type(node).__name__}")


def _split_top_level_commas(line: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in line:
        if ch in "([{":
            depth += 1
            buf.append(ch)
        elif ch in ")]}":
            depth = max(0, depth - 1)
            buf.append(ch)
        elif ch in (",", "，") and depth == 0:
            seg = "".join(buf).strip()
            if seg:
                parts.append(seg)
            buf = []
        else:
            buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def validate_plot_range(x_min: float, x_max: float) -> tuple[float, float]:
    try:
        lo = float(x_min)
        hi = float(x_max)
    except (TypeError, ValueError) as exc:
        raise ValueError("绘图区间无效") from exc
    if not (math.isfinite(lo) and math.isfinite(hi)):
        raise ValueError("绘图区间无效")
    if not (hi > lo):
        raise ValueError("x_max 必须大于 x_min")
    if hi - lo > MAX_RANGE_SPAN:
        raise ValueError("绘图区间过大")
    return lo, hi


def render_math_svg(expressions: str, x_min: float, x_max: float) -> str:
    """解析并渲染一维函数图像为 SVG；非法表达式抛 ValueError。"""
    raw_text = str(expressions or "")
    if not raw_text.strip():
        raise ValueError("表达式为空")
    if len(raw_text) > MAX_EXPRESSIONS_CHARS:
        raise ValueError(f"表达式过长（上限 {MAX_EXPRESSIONS_CHARS} 字符）")
    x_min, x_max = validate_plot_range(x_min, x_max)

    os.environ.setdefault(
        "MPLCONFIGDIR",
        os.path.join(tempfile.gettempdir(), "learnflow-mpl"),
    )
    import matplotlib

    matplotlib.use("Agg")
    import numpy as np
    import sympy as sp
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "sans-serif"]
    matplotlib.rcParams["axes.unicode_minus"] = False

    x = sp.Symbol("x")
    raw_lines = [line.strip() for line in raw_text.strip().splitlines() if line.strip()]
    lines: list[str] = []
    range_regex = re.compile(
        r"^(?:(?:range|x)\s*[:=in]+\s*)?\[?\s*(-?\d+(?:\.\d+)?)\s*[,，]\s*(-?\d+(?:\.\d+)?)\s*\]?$",
        re.IGNORECASE,
    )
    for line in raw_lines:
        if line.startswith(("#", "//", "--")):
            continue
        m = range_regex.match(line)
        if m and ("range" in line.lower() or "[" in line or "," in line or "，" in line):
            try:
                v1, v2 = float(m.group(1)), float(m.group(2))
                if v2 > v1 and (v2 - v1) <= MAX_RANGE_SPAN:
                    x_min, x_max = v1, v2
                    continue
            except (ValueError, TypeError):
                pass
        lines.extend(_split_top_level_commas(line))
    lines = lines[:MAX_LINES]
    if not lines:
        raise ValueError("表达式为空")

    def _parse_line(line: str) -> Any:
        expr = line.strip()
        if "=" in expr and not line.strip().startswith(("=", "<", ">")):
            lhs, _, rhs = expr.partition("=")
            if "(" in lhs or lhs.strip() in ("y", "f", "g", "h"):
                expr = rhs
        expr = expr.strip()
        if not expr:
            raise ValueError("存在空表达式行")
        try:
            guarded = expr.replace("^", "**")
            assert_math_expr_safe(guarded)
            parsed = sp.sympify(guarded, locals={"x": x, "Symbol": sp.Symbol})
        except (sp.SympifyError, SyntaxError, TypeError, UnsafeExpression) as exc:
            raise ValueError(f"无法解析的表达式「{line.strip()}」：{exc}") from exc
        unknown = parsed.free_symbols - {x}
        if unknown:
            names = "、".join(sorted(str(s) for s in unknown))
            raise ValueError(f"表达式「{line.strip()}」含未知符号：{names}（只能使用 x）")
        return parsed

    fig = Figure(figsize=(7.2, 4.2), dpi=110)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(1, 1, 1)
    try:
        xs = [x_min + (x_max - x_min) * i / MAX_POINTS for i in range(MAX_POINTS + 1)]
        for line in lines:
            expr = _parse_line(line)
            f = sp.lambdify(x, expr, modules=["numpy"])
            ys = []
            for xv in xs:
                try:
                    yv = float(f(xv))
                except (TypeError, ValueError, ZeroDivisionError, OverflowError):
                    yv = None
                if yv is not None and not math.isfinite(yv):
                    yv = None
                ys.append(yv)
            seg_x: list[float] = []
            seg_y: list[float] = []
            for xv, yv in zip(xs, ys):
                if yv is None or abs(yv) > 1e6:
                    if len(seg_x) > 1:
                        ax.plot(seg_x, seg_y, linewidth=1.8)
                    seg_x, seg_y = [], []
                    continue
                seg_x.append(xv)
                seg_y.append(yv)
            if len(seg_x) > 1:
                ax.plot(seg_x, seg_y, linewidth=1.8, label=line.strip())
    except (ValueError, sp.SympifyError, TypeError, SyntaxError) as exc:
        msg = str(exc).strip()
        detail = msg if msg.startswith(("表达式", "无法解析")) else f"表达式无法解析：{msg}"
        raise ValueError(detail) from exc

    ax.axhline(0, color="#9ca3af", linewidth=0.8)
    ax.axvline(0, color="#9ca3af", linewidth=0.8)
    ax.grid(True, alpha=0.25)
    ax.set_xlabel("x")
    if len(lines) > 1:
        ax.legend(fontsize=9)
    buf = io.BytesIO()
    fig.tight_layout()
    fig.savefig(buf, format="svg", bbox_inches="tight")
    return buf.getvalue().decode("utf-8")


__all__ = [
    "MAX_EXPRESSIONS_CHARS",
    "MAX_LINES",
    "MAX_POINTS",
    "MAX_RANGE_SPAN",
    "UnsafeExpression",
    "assert_math_expr_safe",
    "render_math_svg",
    "validate_plot_range",
]
