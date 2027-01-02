# -*- coding: utf-8 -*-
"""独立组件版本同步（与桌面 sync_versions.py 解耦）。

用法：
  python scripts/sync_component_versions.py server <version> [--dry]
  python scripts/sync_component_versions.py web <version> [--dry]

- server：更新 server/VERSION 与 server/config.py 的 SERVER_VERSION 字面量
- web：更新 web/VERSION（Web 构建产物 /app/version.json 随之生成）
桌面 v* 版本继续由 backend/scripts/sync_versions.py 管理，不再触碰 server 版本。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SEMVER = re.compile(r"^\d+\.\d+\.\d+$")


def targets(component: str, version: str) -> list[tuple[Path, str, str | None, str]]:
    """(文件, 说明, 正则/None=整文件写入, 替换内容)"""
    if component == "server":
        return [
            (REPO / "server/VERSION", "server/VERSION", None, version),
            (
                REPO / "server/config.py",
                "server SERVER_VERSION",
                r'SERVER_VERSION: str = "\d+\.\d+\.\d+"',
                f'SERVER_VERSION: str = "{version}"',
            ),
        ]
    if component == "web":
        return [(REPO / "web/VERSION", "web/VERSION", None, version)]
    raise ValueError(f"未知组件：{component!r}")


def main() -> int:
    if len(sys.argv) < 3:
        print("用法: sync_component_versions.py <server|web> <version> [--dry]")
        return 2
    component = sys.argv[1].strip().lower()
    version = sys.argv[2].strip()
    if component not in ("server", "web"):
        print(f"❌ 未知组件：{component!r}")
        return 1
    if not SEMVER.fullmatch(version):
        print(f"❌ 版本号格式不合法：{version!r}")
        return 1
    dry = "--dry" in sys.argv[3:]

    plans = []
    problems = []
    for path, label, pattern, replacement in targets(component, version):
        if not path.exists():
            problems.append(f"{label}: 文件不存在 {path}")
            continue
        text = path.read_bytes().decode("utf-8")
        if pattern is None:
            plans.append((path, label, None, replacement, text.strip()))
            continue
        rx = re.compile(pattern)
        hits = rx.findall(text)
        if len(hits) != 1:
            problems.append(f"{label}: 期望恰好 1 处匹配，实际 {len(hits)} 处（{path}）")
            continue
        plans.append((path, label, rx, replacement, rx.search(text).group(0)))

    if problems:
        print("❌ 组件版本同步中止：")
        for p in problems:
            print(f"  - {p}")
        return 1
    if dry:
        print(f"✅ --dry 校验通过，将把 {component} 版本同步为 {version}：")
        for _, label, _, _, old in plans:
            print(f"  - {label}: {old} -> {version}")
        return 0
    for path, label, rx, replacement, old in plans:
        text = path.read_bytes().decode("utf-8")
        if rx is None:
            expected = replacement
        else:
            expected = rx.sub(replacement, text, count=1)
        if expected == text and rx is None and text.strip() == replacement:
            print(f"  ℹ️ {label} 已是 {version}")
            continue
        path.write_bytes(expected.encode("utf-8"))
        back = path.read_bytes().decode("utf-8")
        if rx is not None and old in back and old != replacement:
            print(f"❌ {label}: 写入后回读校验失败")
            return 1
        print(f"  ✅ {label}")
    print(f"✅ {component} 版本已同步为 {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
