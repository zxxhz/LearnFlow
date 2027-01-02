# -*- coding: utf-8 -*-
"""LearnFlow Server / Web 独立发布清单（component release manifest）共享工具。

只使用 Python 标准库，供发布脚本、部署执行器和定向测试复用。
版本源：
- server: server/VERSION + server/api-compat.json
- web: web/VERSION + web/api-compat.json
清单路径：
- server-updates/version.json（Server 单组件清单）
- web-updates/version.json（Web 单组件清单）
- updates/version.json（可联合触发的发布计划/组件清单）
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]

COMPONENTS = ("server", "web")
IMAGES = {
    "server": "ghcr.io/zxxhz/learnflow-server",
    "web": "ghcr.io/zxxhz/learnflow-web",
}
SERVICE_NAMES = {
    "server": "learnflow-server",
    "web": "learnflow-web",
}
TAG_PREFIXES = {"server": "server-v", "web": "web-v"}
VERSION_FILES = {"server": "server/VERSION", "web": "web/VERSION"}
API_COMPAT_FILES = {
    "server": "server/api-compat.json",
    "web": "web/api-compat.json",
}
MANIFEST_PATHS = {
    "server": "server-updates/version.json",
    "web": "web-updates/version.json",
    "release": "updates/version.json",
}
COMPONENT_FORMAT = "learnflow-component-release-v1"
RELEASE_FORMAT = "learnflow-release-manifest-v1"
SCHEMA_VERSION = 1

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
API_VERSION_RE = re.compile(r"^\d+\.\d+$")
PLACEHOLDER_DIGEST = "sha256:" + "0" * 64


class ManifestError(ValueError):
    """发布清单格式、摘要或兼容性校验失败。"""


def repo_root(root: Optional[Path | str] = None) -> Path:
    return Path(root).resolve() if root is not None else REPO_ROOT


def read_version(component: str, root: Optional[Path | str] = None) -> str:
    if component not in COMPONENTS:
        raise ManifestError(f"未知组件：{component!r}")
    path = repo_root(root) / VERSION_FILES[component]
    try:
        version = path.read_text(encoding="utf-8").lstrip("\ufeff").strip()
    except OSError as exc:
        raise ManifestError(f"无法读取版本源 {path}: {exc}") from exc
    if not SEMVER_RE.fullmatch(version):
        raise ManifestError(f"版本源格式不合法：{path} = {version!r}")
    return version


def read_api_compat(component: str, root: Optional[Path | str] = None) -> Dict[str, Any]:
    if component not in COMPONENTS:
        raise ManifestError(f"未知组件：{component!r}")
    path = repo_root(root) / API_COMPAT_FILES[component]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"无法读取 API 兼容源 {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"API 兼容源必须是 JSON 对象：{path}")
    return data


def semver_key(version: str) -> tuple[int, int, int]:
    value = str(version or "").strip()
    if value.startswith("v"):
        value = value[1:]
    if not SEMVER_RE.fullmatch(value):
        raise ManifestError(f"版本号格式不合法：{version!r}")
    major, minor, patch = (int(part) for part in value.split("."))
    return major, minor, patch


def is_newer(candidate: str, current: str) -> bool:
    try:
        return semver_key(candidate) > semver_key(current)
    except ManifestError:
        return False


def is_placeholder_digest(digest: str) -> bool:
    return str(digest or "").strip().lower() == PLACEHOLDER_DIGEST


def validate_digest(digest: str, *, allow_placeholder: bool = False) -> str:
    value = str(digest or "").strip()
    if not DIGEST_RE.fullmatch(value):
        raise ManifestError(f"镜像摘要必须是固定 sha256 digest（sha256:<64位十六进制>），实际：{digest!r}")
    if is_placeholder_digest(value) and not allow_placeholder:
        raise ManifestError("镜像摘要仍为占位值，尚未由构建工作流发布真实 digest")
    return value


def _parse_api_range(value: Any, label: str) -> tuple[str, str]:
    if not isinstance(value, dict):
        raise ManifestError(f"{label} 必须是包含 min/max 的对象")
    lo = str(value.get("min") or "").strip()
    hi = str(value.get("max") or "").strip()
    if not API_VERSION_RE.fullmatch(lo) or not API_VERSION_RE.fullmatch(hi):
        raise ManifestError(f"{label} 的 min/max 必须是 x.y 形式：{value!r}")
    if _api_key(lo) > _api_key(hi):
        raise ManifestError(f"{label} 的 min 不能大于 max：{value!r}")
    return lo, hi


def _api_key(value: str) -> tuple[int, int]:
    major, minor = str(value).split(".", 1)
    return int(major), int(minor)


def api_in_range(api_version: str, api_range: Dict[str, Any], label: str = "api") -> bool:
    lo, hi = _parse_api_range(api_range, label)
    value = str(api_version or "").strip()
    if not API_VERSION_RE.fullmatch(value):
        return False
    return _api_key(lo) <= _api_key(value) <= _api_key(hi)


def ranges_covered(outer: Dict[str, Any], inner: Dict[str, Any]) -> bool:
    o_lo, o_hi = _parse_api_range(outer, "outer")
    i_lo, i_hi = _parse_api_range(inner, "inner")
    return _api_key(o_lo) <= _api_key(i_lo) and _api_key(i_hi) <= _api_key(o_hi)


def server_supports_web(server_state: Optional[dict], web_state: Optional[dict]) -> bool:
    """Server 声明的 supported_api 覆盖 Web 声明的 requires_server_api。"""
    if not server_state or not web_state:
        return True
    server_range = server_state.get("supported_api")
    if not server_range and server_state.get("api_version"):
        api = str(server_state["api_version"])
        server_range = {"min": api, "max": api}
    web_range = web_state.get("requires_server_api")
    if not web_range and web_state.get("compatibility"):
        web_range = (web_state.get("compatibility") or {}).get("server_api")
    if not web_range and web_state.get("api_version"):
        api = str(web_state["api_version"])
        web_range = {"min": api, "max": api}
    if not server_range or not web_range:
        return False
    try:
        return ranges_covered(server_range, web_range)
    except ManifestError:
        return False


def make_component_manifest(
    component: str,
    version: str,
    digest: str,
    *,
    notes: str = "",
    order: Optional[Iterable[str]] = None,
    root: Optional[Path | str] = None,
    published: bool = True,
    source_commit: str = "",
    workflow_run: str = "",
    published_at: Optional[str] = None,
) -> Dict[str, Any]:
    if component not in COMPONENTS:
        raise ManifestError(f"未知组件：{component!r}")
    if not SEMVER_RE.fullmatch(str(version or "")):
        raise ManifestError(f"版本号格式不合法：{version!r}")
    digest = validate_digest(digest, allow_placeholder=not published)
    compat = read_api_compat(component, root)
    order_list = [str(x) for x in (order or [component])]
    if component not in order_list:
        order_list.append(component)
    payload: Dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "format": COMPONENT_FORMAT,
        "component": component,
        "version": str(version),
        "tag": f"{TAG_PREFIXES[component]}{version}",
        "image": IMAGES[component],
        "digest": digest,
        "image_ref": f"{IMAGES[component]}@{digest}",
        "api_version": str(compat.get("api_version") or "").strip(),
        "order": order_list,
        "order_index": order_list.index(component) + 1,
        "notes": str(notes or ""),
        "release_notes": str(notes or ""),
        "published_at": published_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "published": bool(published),
        "source_commit": str(source_commit or ""),
        "workflow_run": str(workflow_run or ""),
    }
    if component == "server":
        payload["supported_api"] = dict(compat.get("supported_api") or {})
        payload["compatibility"] = {"web_api": dict(compat.get("supported_api") or {})}
    else:
        payload["requires_server_api"] = dict(compat.get("requires_server_api") or {})
        payload["compatibility"] = {"server_api": dict(compat.get("requires_server_api") or {})}
    validate_component_manifest(payload, require_published=published)
    return payload


def make_release_manifest(
    components: Dict[str, Dict[str, Any]],
    *,
    order: Optional[Iterable[str]] = None,
    notes: str = "",
    published: bool = True,
    source_commit: str = "",
    workflow_run: str = "",
    published_at: Optional[str] = None,
) -> Dict[str, Any]:
    order_list = [str(x) for x in (order or [c for c in COMPONENTS if c in components])]
    for comp in components:
        if comp not in order_list:
            order_list.append(comp)
    release_id = "+".join(
        f"{TAG_PREFIXES.get(comp, comp + '-v')}{components[comp].get('version', '')}" for comp in order_list if comp in components
    )
    return {
        "schema": SCHEMA_VERSION,
        "format": RELEASE_FORMAT,
        "release_id": release_id,
        "order": order_list,
        "components": components,
        "notes": str(notes or ""),
        "release_notes": str(notes or ""),
        "published_at": published_at or datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "published": bool(published),
        "source_commit": str(source_commit or ""),
        "workflow_run": str(workflow_run or ""),
    }


def validate_component_manifest(data: Any, *, require_published: bool = False) -> None:
    if not isinstance(data, dict):
        raise ManifestError("组件清单必须是 JSON 对象")
    component = data.get("component")
    if component not in COMPONENTS:
        raise ManifestError(f"组件清单 component 不合法：{component!r}")
    if data.get("format") not in (None, COMPONENT_FORMAT):
        raise ManifestError(f"组件清单 format 不合法：{data.get('format')!r}")
    version = str(data.get("version") or "")
    if not SEMVER_RE.fullmatch(version):
        raise ManifestError(f"组件清单 version 不合法：{version!r}")
    expected_tag = f"{TAG_PREFIXES[component]}{version}"
    if data.get("tag") != expected_tag:
        raise ManifestError(f"组件清单 tag 必须为 {expected_tag!r}，实际：{data.get('tag')!r}")
    image = str(data.get("image") or "")
    if image != IMAGES[component]:
        raise ManifestError(f"组件清单 image 必须为 {IMAGES[component]!r}，实际：{image!r}")
    digest = str(data.get("digest") or "")
    validate_digest(digest, allow_placeholder=not require_published and data.get("published") is False)
    if data.get("image_ref") not in (None, f"{image}@{digest}"):
        raise ManifestError("组件清单 image_ref 必须与 image@digest 一致")
    order = data.get("order")
    if not isinstance(order, list) or not order or any(x not in COMPONENTS for x in order):
        raise ManifestError("组件清单 order 必须是非空组件列表")
    if component not in order:
        raise ManifestError("组件清单 order 必须包含自身组件")
    notes = data.get("notes")
    if notes is None:
        notes = data.get("release_notes")
    if not isinstance(notes, str):
        raise ManifestError("组件清单 notes/release_notes 必须是字符串")
    if require_published and not notes.strip():
        raise ManifestError("已发布清单的说明 notes 不能为空")
    api_version = str(data.get("api_version") or "").strip()
    if not API_VERSION_RE.fullmatch(api_version):
        raise ManifestError(f"组件清单 api_version 不合法：{api_version!r}")
    if component == "server":
        supported = data.get("supported_api")
        if not supported and data.get("compatibility"):
            supported = (data.get("compatibility") or {}).get("web_api")
        _parse_api_range(supported, "server.supported_api")
        if not api_in_range(api_version, supported, "server.supported_api"):
            raise ManifestError("Server 的 api_version 必须位于 supported_api 范围内")
    else:
        requires = data.get("requires_server_api")
        if not requires and data.get("compatibility"):
            requires = (data.get("compatibility") or {}).get("server_api")
        _parse_api_range(requires, "web.requires_server_api")
        if not api_in_range(api_version, requires, "web.requires_server_api"):
            raise ManifestError("Web 的 api_version 必须位于 requires_server_api 范围内")


def validate_manifest(data: Any, *, require_published: bool = False) -> None:
    if not isinstance(data, dict):
        raise ManifestError("清单必须是 JSON 对象")
    fmt = data.get("format")
    if fmt == RELEASE_FORMAT or (fmt is None and isinstance(data.get("components"), dict)):
        components = data.get("components")
        if not isinstance(components, dict) or not components:
            raise ManifestError("发布计划 components 必须是非空对象")
        for name, comp in components.items():
            if name not in COMPONENTS:
                raise ManifestError(f"发布计划包含未知组件：{name!r}")
            validate_component_manifest(comp, require_published=require_published)
            if comp.get("component") != name:
                raise ManifestError(f"发布计划 components[{name}] 的 component 字段不匹配")
        order = data.get("order")
        if not isinstance(order, list) or not order or any(x not in COMPONENTS for x in order):
            raise ManifestError("发布计划 order 必须是非空组件列表")
        for name in components:
            if name not in order:
                raise ManifestError(f"发布计划 order 缺少组件 {name}")
        if require_published:
            notes = data.get("notes")
            if notes is None:
                notes = data.get("release_notes")
            if not isinstance(notes, str) or not notes.strip():
                raise ManifestError("已发布发布计划的说明 notes 不能为空")
        return
    validate_component_manifest(data, require_published=require_published)


def normalize_manifest(data: Any, *, require_published: bool = False) -> Dict[str, Any]:
    """返回 {'components': {name: manifest}, 'order': [...], 'notes': str}。"""
    validate_manifest(data, require_published=require_published)
    if isinstance(data.get("components"), dict):
        components = {name: dict(comp) for name, comp in data["components"].items()}
        order = [x for x in data.get("order", []) if x in components]
        for name in components:
            if name not in order:
                order.append(name)
        notes = str(data.get("notes") or data.get("release_notes") or "")
        return {"components": components, "order": order, "notes": notes, "format": RELEASE_FORMAT}
    comp = dict(data)
    name = comp["component"]
    order = [x for x in comp.get("order", [name]) if x in COMPONENTS]
    if name not in order:
        order = [name]
    notes = str(comp.get("notes") or comp.get("release_notes") or "")
    return {"components": {name: comp}, "order": order, "notes": notes, "format": COMPONENT_FORMAT}


def load_manifest(path: Path | str, *, require_published: bool = False) -> Dict[str, Any]:
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManifestError(f"无法读取清单 {p}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ManifestError(f"清单不是合法 JSON {p}: {exc}") from exc
    return normalize_manifest(data, require_published=require_published)


def merge_manifests(manifests: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    components: Dict[str, Dict[str, Any]] = {}
    order: list[str] = []
    notes_parts: list[str] = []
    for manifest in manifests:
        normalized = normalize_manifest(manifest) if isinstance(manifest, dict) and "components" not in manifest else manifest
        for name in normalized.get("order", []):
            if name in normalized["components"] and name not in order:
                order.append(name)
        for name, comp in normalized.get("components", {}).items():
            if name in components and components[name].get("version") != comp.get("version"):
                raise ManifestError(f"同一组件 {name} 出现冲突版本：{components[name].get('version')} / {comp.get('version')}")
            if name in components and components[name].get("digest") != comp.get("digest"):
                raise ManifestError(f"同一组件 {name} 的镜像摘要不一致")
            components[name] = dict(comp)
        note = str(normalized.get("notes") or "").strip()
        if note and note not in notes_parts:
            notes_parts.append(note)
    for name in components:
        if name not in order:
            order.append(name)
    return {
        "components": components,
        "order": order,
        "notes": "\n\n".join(notes_parts),
    }


def component_state_for_compat(manifest: Dict[str, Any]) -> Dict[str, Any]:
    comp = manifest.get("component")
    if comp == "server":
        return {
            "component": "server",
            "version": manifest.get("version"),
            "api_version": manifest.get("api_version"),
            "supported_api": manifest.get("supported_api") or (manifest.get("compatibility") or {}).get("web_api"),
        }
    return {
        "component": "web",
        "version": manifest.get("version"),
        "api_version": manifest.get("api_version"),
        "requires_server_api": manifest.get("requires_server_api")
        or (manifest.get("compatibility") or {}).get("server_api"),
    }


def check_compat(plan: Dict[str, Any], current_state: Optional[Dict[str, Any]] = None) -> list[str]:
    """检查新清单自身、最终状态及按序更新每一步中间态的 API 兼容性。"""
    errors: list[str] = []
    components = plan.get("components") or {}
    order = [c for c in (plan.get("order") or []) if c in components]
    for c in components:
        if c not in order:
            order.append(c)
    current = dict(current_state or {})
    final = dict(current)
    for name, comp in components.items():
        final[name] = component_state_for_compat(comp)
    if not server_supports_web(final.get("server"), final.get("web")):
        errors.append(
            "目标版本 API 不兼容：Server supported_api 未覆盖 Web requires_server_api"
        )
    state = dict(current)
    for name in order:
        state[name] = component_state_for_compat(components[name])
        if not server_supports_web(state.get("server"), state.get("web")):
            errors.append(
                f"按顺序更新到 {name} 后的中间态 API 不兼容（请调整顺序或使用包含联动组件的清单）"
            )
    return errors


def guard_publish(previous: dict, candidate: dict) -> None:
    """Check against the main branch, even when an old tag is rebuilt."""
    validate_component_manifest(previous, require_published=False)
    validate_component_manifest(candidate, require_published=True)
    if previous["component"] != candidate["component"]:
        raise ManifestError("组件不匹配")
    if not previous.get("published", True):
        return
    old = semver_key(previous["version"])
    new = semver_key(candidate["version"])
    if new < old:
        raise ManifestError("发布版本不可倒退，回滚请使用部署脚本")
    if new == old and previous["digest"] != candidate["digest"]:
        raise ManifestError("相同版本不可更改镜像摘要，请递增版本号")


def publish_manifests(
    *,
    server_digest: Optional[str] = None,
    web_digest: Optional[str] = None,
    notes: str = "",
    order: Optional[Iterable[str]] = None,
    source_commit: str = "",
    workflow_run: str = "",
    root: Optional[Path | str] = None,
    existing_root: Optional[Path | str] = None,
) -> Dict[str, Any]:
    base = repo_root(root)
    existing_base = Path(existing_root) if existing_root is not None else base
    provided: list[str] = []
    if server_digest:
        provided.append("server")
    if web_digest:
        provided.append("web")
    if not provided:
        raise ManifestError("至少需要提供一个组件的镜像 digest")
    if order is None:
        order_list = ["server", "web"] if len(provided) == 2 else provided[:]
    else:
        order_list = [str(x) for x in order]
    for name in provided:
        if name not in order_list:
            raise ManifestError(f"order 缺少组件 {name}")
    if not str(notes or "").strip():
        raise ManifestError("发布说明 notes 不能为空")
    components: Dict[str, Dict[str, Any]] = {}
    for name in provided:
        digest = server_digest if name == "server" else web_digest
        version = read_version(name, base)
        components[name] = make_component_manifest(
            name,
            version,
            digest or "",
            notes=notes,
            order=order_list,
            root=base,
            published=True,
            source_commit=source_commit,
            workflow_run=workflow_run,
        )
    written: Dict[str, Any] = {}
    for name, comp in components.items():
        path = base / MANIFEST_PATHS[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(comp, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        written[name] = str(path)
    release_components: Dict[str, Dict[str, Any]] = dict(components)
    # 单组件发布时保留已有已发布的另一组件，避免覆写 updates/version.json 后丢失另一端导致全新安装失败
    if len(provided) == 1:
        for other in COMPONENTS:
            if other in release_components:
                continue
            other_path = existing_base / MANIFEST_PATHS[other]
            if other_path.is_file():
                try:
                    other_data = json.loads(other_path.read_text(encoding="utf-8"))
                    if other_data.get("published"):
                        validate_component_manifest(other_data, require_published=True)
                        release_components[other] = other_data
                except (OSError, json.JSONDecodeError, ManifestError):
                    pass
    release_order = list(order_list)
    if len(release_components) == 2:
        for default_name in ("server", "web"):
            if default_name not in release_order:
                release_order.append(default_name)
    release = make_release_manifest(
        release_components,
        order=release_order,
        notes=notes,
        published=True,
        source_commit=source_commit,
        workflow_run=workflow_run,
    )
    validate_manifest(release, require_published=True)
    release_path = base / MANIFEST_PATHS["release"]
    release_path.parent.mkdir(parents=True, exist_ok=True)
    release_path.write_text(json.dumps(release, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    written["release"] = str(release_path)
    return {"written": written, "components": list(components), "order": order_list, "release": release}


def initial_placeholder_manifests() -> None:
    """生成 1.0.0 占位清单（published=false，等待工作流写入真实 digest）。"""
    base = REPO_ROOT
    notes = (
        "LearnFlow 独立组件发布起点。Server 与 Web 使用各自版本号与镜像；"
        "正式发布清单由 GHCR 构建工作流在镜像成功后写入固定 digest。"
    )
    server = make_component_manifest(
        "server",
        read_version("server", base),
        PLACEHOLDER_DIGEST,
        notes=notes,
        order=["server"],
        root=base,
        published=False,
    )
    web = make_component_manifest(
        "web",
        read_version("web", base),
        PLACEHOLDER_DIGEST,
        notes=notes,
        order=["web"],
        root=base,
        published=False,
    )
    release = make_release_manifest(
        {"server": server, "web": web},
        order=["server", "web"],
        notes=notes,
        published=False,
    )
    for name, data in (("server", server), ("web", web), ("release", release)):
        path = base / MANIFEST_PATHS[name]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
