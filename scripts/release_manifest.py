# -*- coding: utf-8 -*-
"""发布清单生成与校验 CLI（供 GHCR 工作流、部署脚本与本地测试使用）。

用法示例：
  python scripts/release_manifest.py validate server-updates/version.json
  python scripts/release_manifest.py check-version --component server --version 1.0.0
  python scripts/release_manifest.py publish \
      --server-digest sha256:... --web-digest sha256:... \
      --notes-file release-notes.md --order server,web
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from learnflow_release import (  # noqa: E402
    COMPONENTS,
    ManifestError,
    guard_publish,
    load_manifest,
    publish_manifests,
    read_version,
    semver_key,
    validate_manifest,
)


def cmd_validate(args: argparse.Namespace) -> int:
    paths = [Path(p) for p in args.paths]
    if not paths:
        paths = [Path(p) for p in ("server-updates/version.json", "web-updates/version.json", "updates/version.json")]
    failed = False
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            validate_manifest(data, require_published=not args.allow_unpublished)
            print(f"OK {path}")
        except (OSError, json.JSONDecodeError, ManifestError) as exc:
            failed = True
            print(f"FAIL {path}: {exc}", file=sys.stderr)
    return 1 if failed else 0


def cmd_check_version(args: argparse.Namespace) -> int:
    try:
        version = read_version(args.component)
        if version != args.version:
            raise ManifestError(
                f"{args.component} 版本源为 {version}，与触发版本 {args.version} 不一致（请先同步组件版本源）"
            )
        if args.component == "server" and args.expected_config_version:
            config = Path("server/config.py").read_text(encoding="utf-8")
            needle = f'SERVER_VERSION: str = "{args.version}"'
            if needle not in config:
                raise ManifestError(f"server/config.py 中未找到 {needle}")
        print(f"OK {args.component} version {version}")
        return 0
    except (OSError, ManifestError) as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


def cmd_publish(args: argparse.Namespace) -> int:
    notes = args.notes or ""
    if args.notes_file:
        try:
            notes = Path(args.notes_file).read_text(encoding="utf-8")
        except OSError as exc:
            print(f"FAIL: 无法读取发布说明文件：{exc}", file=sys.stderr)
            return 1
    order = None
    if args.order:
        order = [part.strip() for part in args.order.split(",") if part.strip()]
    try:
        result = publish_manifests(
            server_digest=args.server_digest,
            web_digest=args.web_digest,
            notes=notes,
            order=order,
            source_commit=args.commit,
            workflow_run=args.workflow_run,
            existing_root=Path(args.existing_root) if args.existing_root else None,
        )
    except ManifestError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"written": result["written"], "order": result["order"]}, ensure_ascii=False))
    return 0


def cmd_normalize(args: argparse.Namespace) -> int:
    try:
        data = load_manifest(args.manifest, require_published=not args.allow_unpublished)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    except ManifestError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


def cmd_guard(args: argparse.Namespace) -> int:
    current_root = Path(args.current)
    for name in args.files:
        candidate = json.loads(Path(name).read_text(encoding="utf-8"))
        prev_path = current_root / name
        if not prev_path.is_file():
            continue
        previous = json.loads(prev_path.read_text(encoding="utf-8"))
        if "components" in candidate:
            prev_components = previous.get("components") if isinstance(previous, dict) else {}
            if not isinstance(prev_components, dict):
                continue
            for comp_name, comp_cand in (candidate.get("components") or {}).items():
                comp_prev = prev_components.get(comp_name)
                if isinstance(comp_prev, dict) and isinstance(comp_cand, dict):
                    guard_publish(comp_prev, comp_cand)
            continue
        guard_publish(previous, candidate)
    return 0


def cmd_precheck(args: argparse.Namespace) -> int:
    """镜像构建/推送前对照 main 清单校验版本号未倒退且未重复发布同版本。"""
    current_path = Path(args.current_manifest)
    if not current_path.is_file():
        return 0
    previous = json.loads(current_path.read_text(encoding="utf-8"))
    if not previous.get("published", False):
        return 0
    old_ver = str(previous.get("version") or "").strip()
    old_key = semver_key(old_ver)
    new_key = semver_key(args.version)
    if new_key < old_key:
        print(
            f"FAIL: {args.component} 目标版本 {args.version} 低于 main 已发布版本 {old_ver}，禁止构建推送旧版本",
            file=sys.stderr,
        )
        return 1
    if new_key == old_key:
        print(
            f"FAIL: {args.component} 版本 {args.version} 已在 main 发布，禁止覆盖同版本镜像 tag，请先递增版本号",
            file=sys.stderr,
        )
        return 1
    print(f"OK precheck {args.component}: {old_ver} -> {args.version}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LearnFlow 组件发布清单工具")
    sub = parser.add_subparsers(dest="command", required=True)

    guard = sub.add_parser("guard", help="核对主分支版本与候选清单")
    guard.add_argument("--current", required=True)
    guard.add_argument("files", nargs="+")
    guard.set_defaults(func=cmd_guard)

    precheck = sub.add_parser("precheck", help="构建推送前对照 main 清单预检版本")
    precheck.add_argument("--component", choices=COMPONENTS, required=True)
    precheck.add_argument("--version", required=True)
    precheck.add_argument("--current-manifest", required=True)
    precheck.set_defaults(func=cmd_precheck)

    p_validate = sub.add_parser("validate", help="校验组件/发布清单结构、digest、版本与 API 范围")
    p_validate.add_argument("paths", nargs="*")
    p_validate.add_argument("--allow-unpublished", action="store_true")
    p_validate.set_defaults(func=cmd_validate)

    p_check = sub.add_parser("check-version", help="校验触发 tag/版本与组件版本源一致")
    p_check.add_argument("--component", choices=COMPONENTS, required=True)
    p_check.add_argument("--version", required=True)
    p_check.add_argument("--expected-config-version", action="store_true")
    p_check.set_defaults(func=cmd_check_version)

    p_publish = sub.add_parser("publish", help="镜像构建成功后写入固定 digest 的组件清单")
    p_publish.add_argument("--server-digest", default=None)
    p_publish.add_argument("--web-digest", default=None)
    p_publish.add_argument("--notes", default="")
    p_publish.add_argument("--notes-file", default=None)
    p_publish.add_argument("--order", default=None, help="逗号分隔的更新顺序，如 server,web")
    p_publish.add_argument("--commit", default="")
    p_publish.add_argument("--workflow-run", default="")
    p_publish.add_argument("--existing-root", default=None, help="单组件发布时读取另一组件已发布清单的根目录（如 CI 中的 ..）")
    p_publish.set_defaults(func=cmd_publish)

    p_norm = sub.add_parser("normalize", help="读取并输出归一化清单")
    p_norm.add_argument("manifest")
    p_norm.add_argument("--allow-unpublished", action="store_true")
    p_norm.set_defaults(func=cmd_normalize)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
