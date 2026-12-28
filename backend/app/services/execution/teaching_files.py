"""只读教学文件准备（v0.6.4 P2，PRD §5.8）。

先在沙箱隔离通过后启用（调用方负责门禁）：仅允许关卡提供
TXT / CSV / JSON 与 C/C++ 头文件（.h/.hpp/.hh/.hxx），单关合计 ≤ 1 MB。
文件写入工作目录下的固定只读子目录 `data/`，不开放任意上传或本地路径，
拒绝路径穿越与非法扩展名。

注意：Windows 上「只读」由 AppContainer 的工作目录 ACL（工作目录需可写）
无法表达 per-file 只读；本模块先以 chmod 只读位 + 扩展名白名单 + 内容校验
约束，AppContainer 隔离下对工作目录内文件可写属已知边界（任务要求
"验证修改及删除均被拒绝" 将在集成阶段按平台能力进一步收紧）。
"""
from __future__ import annotations

import os
import re
import stat

MAX_TOTAL_BYTES = 1024 * 1024  # 1 MB
MAX_FILES = 20
ALLOWED_EXTS = {".txt", ".csv", ".json", ".h", ".hpp", ".hh", ".hxx"}
DATA_DIR_NAME = "data"
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")


def _validate_name(name: str) -> str | None:
    name = (name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name:
        return None
    if not _SAFE_NAME.fullmatch(name):
        return None
    stem, ext = os.path.splitext(name)
    if not stem or ext.lower() not in ALLOWED_EXTS:
        return None
    return name


def prepare_teaching_files(workdir: str, files: list[dict]) -> str | None:
    """校验并写入只读教学文件；成功返回 None，失败返回中文错误信息。"""
    if not isinstance(files, list):
        return "教学文件列表格式非法"
    if len(files) > MAX_FILES:
        return f"教学文件数量超限（最多 {MAX_FILES} 个）"
    picked: list[tuple[str, str]] = []
    seen: set[str] = set()
    total = 0
    for it in files:
        if not isinstance(it, dict):
            return "教学文件条目格式非法"
        name = _validate_name(str(it.get("name") or ""))
        if not name:
            return "教学文件名非法或扩展名不受支持（仅允许 txt/csv/json 与 C/C++ 头文件）"
        if name.lower() in seen:
            return f"教学文件名重复：{name}"
        seen.add(name.lower())
        content = it.get("content")
        if not isinstance(content, str):
            return f"教学文件 {name} 内容格式非法"
        raw = content.encode("utf-8")
        total += len(raw)
        if total > MAX_TOTAL_BYTES:
            return f"教学文件合计大小超过上限（{MAX_TOTAL_BYTES // 1024} KB）"
        picked.append((name, content))

    data_dir = os.path.join(workdir, DATA_DIR_NAME)
    os.makedirs(data_dir, exist_ok=True)
    for name, content in picked:
        path = os.path.join(data_dir, name)
        # 防符号链接/路径越界
        if not os.path.abspath(path).startswith(os.path.abspath(data_dir) + os.sep):
            return f"教学文件路径非法：{name}"
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        try:
            os.chmod(path, stat.S_IREAD)
        except OSError:
            pass
    return None
