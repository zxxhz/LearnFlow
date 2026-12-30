"""高数图形化（PRD §5.9 / 实现备注 14）：SymPy 解析 + Matplotlib 渲染 SVG。

POST /api/math/render {expressions: "sin(x)/x\nf2(x)=cos(x)", x_min, x_max}
每行一个函数：`f名(x)=表达式` 或裸表达式；绘图结果是即时渲染，不持久化。
"""
import asyncio
import io
import logging
import re

import matplotlib

matplotlib.use("Agg")  # 无显示环境
import sympy as sp  # noqa: E402
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, field_validator  # noqa: E402

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/math", tags=["math"])

MAX_LINES = 6
MAX_POINTS = 600


class PlotRequest(BaseModel):
    expressions: str
    x_min: float = -10.0
    x_max: float = 10.0

    @field_validator("expressions")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("表达式为空")
        return v

    @field_validator("x_max")
    @classmethod
    def _range(cls, v: float, info):
        x_min = info.data.get("x_min", -10.0)
        if not (v > x_min):
            raise ValueError("x_max 必须大于 x_min")
        if v - x_min > 10_000:
            raise ValueError("绘图区间过大")
        return v


def _parse_line(line: str, x: sp.Symbol) -> sp.Expr:
    expr = line.strip()
    if "=" in expr and not line.strip().startswith(("=", "<", ">")):
        lhs, _, rhs = expr.partition("=")
        # 允许 f(x)=... / y=... 形式，取等号右侧
        if "(" in lhs or lhs.strip() in ("y", "f", "g", "h"):
            expr = rhs
    expr = expr.strip()
    if not expr:
        raise ValueError("存在空表达式行")
    try:
        from app.services.expr_guard import UnsafeExpression, assert_math_expr_safe

        # 用户习惯 x^2 表示幂；sympify 的 parse 阶段会原生求值属性链/调用，
        # 必须先过 AST 白名单（getattr/下标/gadget 链在此被拒绝）
        guarded = expr.replace("^", "**")
        assert_math_expr_safe(guarded)
        parsed = sp.sympify(guarded, locals={"x": x, "Symbol": sp.Symbol})
    except (sp.SympifyError, SyntaxError, TypeError, UnsafeExpression) as e:
        raise ValueError(f"无法解析的表达式「{line.strip()}」：{e}")
    unknown = parsed.free_symbols - {x}
    if unknown:
        # sympify 会把任意标识符当自由符号（如中文"这不是数学"），必须拒绝
        names = "、".join(sorted(str(s) for s in unknown))
        raise ValueError(f"表达式「{line.strip()}」含未知符号：{names}（只能使用 x）")
    return parsed


def _split_top_level_commas(line: str) -> list[str]:
    """按不在圆/方/花括号内的中英文逗号拆分为多条表达式（保护 Piecewise / log(x, 2) 等参数）。"""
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


def render_sync(expressions: str, x_min: float, x_max: float) -> str:
    # 全局 rcParams 供所有 Figure 生效（不经过 pyplot 全局状态机）
    matplotlib.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "sans-serif"]
    matplotlib.rcParams["axes.unicode_minus"] = False

    x = sp.Symbol("x")
    raw_lines = [l.strip() for l in expressions.strip().splitlines() if l.strip()]
    lines: list[str] = []
    range_regex = re.compile(
        r"^(?:(?:range|x)\s*[:=in]+\s*)?\[?\s*(-?\d+(?:\.\d+)?)\s*[,，]\s*(-?\d+(?:\.\d+)?)\s*\]?$",
        re.IGNORECASE,
    )

    for line in raw_lines:
        # 容错：跳过偶发的注释行（以 #、// 或 -- 开头）
        if line.startswith(("#", "//", "--")):
            continue
        # 智能提取区间说明，如 range: -5, 5 或 [-5, 5] 或 x in [-3, 3]
        m = range_regex.match(line)
        if m and ("range" in line.lower() or "[" in line or "," in line or "，" in line):
            try:
                v1, v2 = float(m.group(1)), float(m.group(2))
                if v2 > v1 and (v2 - v1) <= 10_000:
                    x_min, x_max = v1, v2
                    continue
            except (ValueError, TypeError):
                pass
        # 兼容老库或手写的单行逗号分隔多函数（如 y = x^2, sin(x)/x）
        lines.extend(_split_top_level_commas(line))

    lines = lines[:MAX_LINES]
    if not lines:
        raise ValueError("表达式为空")

    # 面向对象 Figure：不经过 pyplot 全局状态机，异常路径也确保释放资源
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    fig = Figure(figsize=(7.2, 4.2), dpi=110)
    FigureCanvasAgg(fig)
    ax = fig.add_subplot(1, 1, 1)
    try:
        xs = [x_min + (x_max - x_min) * i / MAX_POINTS for i in range(MAX_POINTS + 1)]
        for line in lines:
            expr = _parse_line(line, x)
            f = sp.lambdify(x, expr, modules=["numpy"])
            ys = []
            for xv in xs:
                try:
                    yv = float(f(xv))
                except (TypeError, ValueError, ZeroDivisionError):
                    yv = None  # 奇点/定义域外断开
                ys.append(yv)
            # 分离断点（如 tan、1/x 的奇点）
            seg_x, seg_y = [], []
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
    except (ValueError, sp.SympifyError, TypeError, SyntaxError) as e:
        msg = str(e).strip()
        detail = msg if msg.startswith(("表达式", "无法解析")) else f"表达式无法解析：{msg}"
        raise HTTPException(status_code=400, detail=detail)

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


@router.post("/render")
async def render(body: PlotRequest):
    try:
        svg = await asyncio.wait_for(
            asyncio.to_thread(render_sync, body.expressions, body.x_min, body.x_max),
            timeout=10.0,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=400, detail="数学表达式计算超时，请简化函数")
    except HTTPException:
        raise
    except (OverflowError, TypeError, ValueError) as e:
        logger.warning("math render calculation error: %s", e)
        raise HTTPException(status_code=400, detail="数学表达式数值计算溢出或无效")
    except Exception:  # noqa: BLE001
        # 未预期的内部错误不外泄原始异常文本
        logger.exception("math render failed")
        raise HTTPException(status_code=400, detail="绘图失败，请稍后重试")
    return {"svg": svg}


class PlotFixRequest(BaseModel):
    """绘图失败后的一键 AI 自修请求（吸收 DeepTutor Visual Repair 闭环思路）。"""

    expressions: str
    error: str
    x_min: float = -10.0
    x_max: float = 10.0

    @field_validator("expressions")
    @classmethod
    def _non_empty_expr(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("表达式为空")
        if len(v) > 4000:
            raise ValueError("表达式过长")
        return v

    @field_validator("error")
    @classmethod
    def _bound_error(cls, v: str) -> str:
        return (v or "")[:1000]


class PlotFixOutput(BaseModel):
    expressions: str

    @field_validator("expressions")
    @classmethod
    def _non_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("模型未返回修正后的表达式")
        if len(v) > 4000:
            raise ValueError("修正后的表达式过长")
        return v


@router.post("/fix")
async def fix_plot(body: PlotFixRequest):
    """根据渲染报错让 LLM 只修正函数表达式，并当场验证可渲染后返回 SVG。"""
    from app.core.db import async_session_factory
    from app.services.llm import create_adapter_from_settings
    from app.services.llm.errors import LLMError, LLMNotConfiguredError
    from app.services.prompt import render_prompt

    prompt = render_prompt(
        "plot_fix",
        ORIGINAL_EXPRESSIONS=body.expressions[:4000],
        ERROR_MESSAGE=body.error[:1000],
    )
    # 仅用短会话读配置构建适配器，LLM 调用不占用数据库连接
    async with async_session_factory() as db:
        adapter = await create_adapter_from_settings(db, scene="chat")
    try:
        fixed: PlotFixOutput = await adapter.chat_json(
            [{"role": "user", "content": prompt}], PlotFixOutput
        )
    except LLMNotConfiguredError:
        raise HTTPException(status_code=400, detail="尚未配置 LLM 服务，无法自动修正表达式")
    except LLMError as e:
        raise HTTPException(status_code=400, detail=e.message)

    # 修正结果必须先过与 /render 完全相同的解析渲染路径，修不好就带着原因返回
    try:
        svg = await asyncio.wait_for(
            asyncio.to_thread(render_sync, fixed.expressions, body.x_min, body.x_max),
            timeout=10.0,
        )
    except asyncio.TimeoutError:
        raise HTTPException(status_code=400, detail="修正后的表达式计算超时，请手动简化")
    except HTTPException as e:
        raise HTTPException(status_code=400, detail=f"AI 修正后仍无法绘图：{e.detail}")
    except (OverflowError, TypeError, ValueError):
        raise HTTPException(status_code=400, detail="AI 修正后的表达式数值计算溢出或无效")
    return {"expressions": fixed.expressions, "svg": svg}
