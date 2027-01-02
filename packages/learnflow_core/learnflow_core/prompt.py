"""Prompt 模板加载与渲染（共享核心单一来源）。

模板随 ``learnflow_core.prompts`` 包发布，通过 ``importlib.resources`` 读取，任意工作目录、
已安装包、PyInstaller 打包与 Server 镜像均可加载。占位符使用 [[VAR]] 语法（避免与正文中的
花括号冲突），禁止在业务代码里内联长 prompt（PRD §7.3）。
"""
from __future__ import annotations

import logging
import re
import sys
from importlib import resources
from pathlib import Path

logger = logging.getLogger(__name__)

_RESOURCE_PACKAGE = "learnflow_core.prompts"
_cache: dict[str, str] = {}

# 单遍渲染：只替换模板文本里的 [[VAR]]，变量值中的 [[…]] 不再二次替换
_PLACEHOLDER_RE = re.compile(r"\[\[([A-Z_0-9]+)\]\]")
# 任何 [[…]] 形态的记号（用于预加载检查）
_ANY_BRACKET_RE = re.compile(r"\[\[([^\[\]]+)\]\]")


def _prompts_root():
    return resources.files(_RESOURCE_PACKAGE)


def _frozen_prompts_dir() -> Path | None:
    if not getattr(sys, "frozen", False):
        return None
    candidate = Path(getattr(sys, "_MEIPASS", "")) / "learnflow_core" / "prompts"  # noqa: SLF001
    return candidate if candidate.is_dir() else None


def prompt_names() -> list[str]:
    """返回包内全部模板名（不含 .md 后缀，按名称排序）。"""
    try:
        root = _prompts_root()
        names = [item.name[:-3] for item in root.iterdir() if item.name.endswith(".md")]
        return sorted(names)
    except (OSError, ModuleNotFoundError):
        frozen = _frozen_prompts_dir()
        if frozen is not None:
            return sorted(p.name[:-3] for p in frozen.glob("*.md"))
        raise


def _read_prompt_text(name: str) -> str:
    errors: list[str] = []
    try:
        resource = _prompts_root().joinpath(f"{name}.md")
        return resource.read_text(encoding="utf-8")
    except (OSError, ModuleNotFoundError) as e:
        errors.append(f"importlib.resources: {e}")
    # PyInstaller 冻结环境兜底：datas 位于 _internal/learnflow_core/prompts
    frozen = _frozen_prompts_dir()
    if frozen is not None:
        try:
            return (frozen / f"{name}.md").read_text(encoding="utf-8")
        except OSError as e:
            errors.append(f"frozen datas: {e}")
    raise RuntimeError(
        f"Prompt 模板缺失：{name}（{_RESOURCE_PACKAGE}：{'; '.join(errors)}）"
    )


def load_prompt(name: str) -> str:
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise RuntimeError(f"非法 Prompt 模板名：{name!r}")
    if name not in _cache:
        text = _read_prompt_text(name)
        if not text.strip():
            raise RuntimeError(f"Prompt 模板为空：{name}（{_RESOURCE_PACKAGE}）")
        _cache[name] = text
    return _cache[name]


def render_prompt(name: str, **variables: str) -> str:
    """单遍渲染：缺变量保持 [[VAR]] 占位符原样（与旧 replace 行为一致）；
    变量值里若本身含 [[…]] 字样不会被二次替换。"""
    text = load_prompt(name)
    return _PLACEHOLDER_RE.sub(lambda m: variables.get(m.group(1), m.group(0)), text)


def preload_prompts() -> None:
    """启动预加载：逐个加载全部模板（缺失/空白即刻暴露），并静态检查占位符形态。"""
    try:
        names = prompt_names()
    except (OSError, ModuleNotFoundError) as e:
        logger.warning("prompts 资源不可读，跳过预加载：%s", e)
        return
    for name in names:
        try:
            text = load_prompt(name)
        except RuntimeError as e:
            logger.error("%s", e)
            continue
        bad = sorted(
            {tok for tok in _ANY_BRACKET_RE.findall(text) if not _PLACEHOLDER_RE.fullmatch(f"[[{tok}]]")}
        )
        if bad:
            logger.warning("prompt 模板 %s 含永远不会被渲染替换的 [[…]] 记号：%s", name, bad)


# 导入即预加载：模板缺失/空白在启动期就通过日志暴露（内部已兜底，不影响导入成功）
preload_prompts()
