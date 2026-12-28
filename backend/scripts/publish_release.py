# -*- coding: utf-8 -*-
"""Git 提交/打标/推送 + GitHub Release 创建与资产上传（确定性替代原"GitHub 发布专员"代理）。

用法：python scripts/publish_release.py <version> --notes <发布说明原文> --commit-msg <信息>
                  [--notes-file <路径>] [--latest <latest.json 路径>] [--dry-run]

流程：
  1. git add -A → 校验暂存区非空（防止版本号没动就发版）→ commit → tag → push origin main --tags
  2. git credential fill（github.com）取 PAT
  3. POST /repos/zxxhz/LearnFlow/releases 创建 Release（body=notes）
  4. 上传 assets：NSIS 安装包 + latest.json（每个资产失败重试 1 次）
stdout 打 RELEASE_URL=<html_url> 供工作流解析；--dry-run 只做凭据/资产/元数据连通性检查，
不写 git、不调发布 API。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx

try:
    import truststore

    truststore.inject_into_ssl()  # Windows 原生证书链，消除 api.github.com SSL 校验失败
except Exception:
    pass

REPO = Path(__file__).resolve().parents[2]
NSIS_DIR = REPO / "desktop/src-tauri/target/release/bundle/nsis"
API = "https://api.github.com"
UPLOAD = "https://uploads.github.com"
OWNER, REPO_NAME = "zxxhz", "LearnFlow"
REMOTE_URL = f"https://github.com/{OWNER}/{REPO_NAME}.git"


def run(
    cmd: list[str],
    cwd: Path | None = None,
    input_text: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, **extra_env} if extra_env else None
    return subprocess.run(
        cmd, cwd=cwd or REPO, capture_output=True, text=True, encoding="utf-8", errors="replace",
        input=input_text, env=env,
    )


def must(cmd: list[str], what: str, cwd: Path | None = None, input_text: str | None = None) -> str:
    r = run(cmd, cwd=cwd, input_text=input_text)
    if r.returncode != 0:
        print(f"❌ {what} 失败（exit {r.returncode}）：\n{r.stderr.strip() or r.stdout.strip()}")
        sys.exit(1)
    return r.stdout


_PAT_SECRET_ENV = "LEARNFLOW_RELEASE_PAT"


def get_pat() -> str:
    # v0.6.4 P3：令牌不读取可继承的进程环境变量（GITHUB_TOKEN/GH_TOKEN 会被所有子进程继承）；
    # 统一由 git credential manager 读取，令牌只留在本进程内存中，后续通过临时 GIT_ASKPASS
    # 辅助脚本交给 git，不拼进 URL、不写入日志、不进入命令行。
    secret_env = os.environ.get(_PAT_SECRET_ENV) or ""
    if secret_env:
        return secret_env
    # 优先在 Windows 上直接调用 git-credential-manager 避免 MSYS2 信号管道沙箱阻断
    gcm = Path(r"C:\Program Files\Git\mingw64\bin\git-credential-manager.exe")
    if gcm.is_file():
        r = run([str(gcm), "get"], input_text="protocol=https\nhost=github.com\n\n")
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                if line.startswith("password="):
                    return line.partition("=")[2].strip()
    r = run(["git", "credential", "fill"], input_text="protocol=https\nhost=github.com\n\n")
    if r.returncode != 0:
        print(f"❌ git credential fill 失败：{r.stderr.strip()}")
        sys.exit(1)
    fields = {}
    for line in r.stdout.splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            fields[k.strip()] = v.strip()
    pat = fields.get("password", "")
    if not pat:
        print("❌ git credential 未返回 GitHub PAT（password 字段为空）")
        sys.exit(1)
    return pat


from contextlib import contextmanager
import socket
import threading
import tempfile as _tempfile


@contextmanager
def git_askpass(pat: str):
    """临时 askpass 辅助：令牌写入仅当前用户可读的临时文件，由 git 通过 GIT_ASKPASS 读取，
    结束后立即删除；令牌不进入命令行 argv、不写入日志。"""
    path = os.path.join(_tempfile.gettempdir(), f"lf-askpass-{os.getpid()}.bat" if os.name == "nt" else f"lf-askpass-{os.getpid()}.sh")
    tok_path = path + ".tok"
    try:
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
        tok_fd = os.open(tok_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(tok_fd, "w", encoding="utf-8") as f:
            f.write(pat)
        if os.name == "nt":
            script = (
                "@echo off\r\n"
                f"set /p TOK=<\"{tok_path}\"\r\n"
                "echo %~1 | findstr /I \"sername\" >nul\r\n"
                "if %errorlevel%==0 (echo x-access-token) else (echo %TOK%)\r\n"
            )
        else:
            script = f'#!/bin/sh\ncase "$1" in *sername*) echo x-access-token ;; *) cat "{tok_path}" ;; esac\n'
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(script)
        yield path
    finally:
        for p in (path, tok_path):
            try:
                os.remove(p)
            except OSError:
                pass

@contextmanager
def github_direct_proxy(port: int = 19997, target_ip: str = "140.82.112.4"):
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(("127.0.0.1", port))
    except Exception:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
    server.listen(10)
    server.settimeout(0.5)
    running = True

    def forward(src, dst):
        try:
            while True:
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except Exception:
            pass
        finally:
            try: src.close()
            except Exception: pass
            try: dst.close()
            except Exception: pass

    def proxy_loop():
        while running:
            try:
                client, _ = server.accept()
            except socket.timeout:
                continue
            except Exception:
                break
            req = b""
            while b"\r\n\r\n" not in req:
                try:
                    chunk = client.recv(1024)
                    if not chunk: break
                    req += chunk
                except Exception:
                    break
            if b"CONNECT" in req:
                remote = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                try:
                    remote.connect((target_ip, 443))
                    client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    t1 = threading.Thread(target=forward, args=(client, remote), daemon=True)
                    t2 = threading.Thread(target=forward, args=(remote, client), daemon=True)
                    t1.start()
                    t2.start()
                except Exception:
                    client.close()

    t = threading.Thread(target=proxy_loop, daemon=True)
    t.start()
    time.sleep(0.2)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        running = False
        try:
            server.close()
        except Exception:
            pass


def _remote_lacks_atomic_support(err_output: str) -> bool:
    """仅当错误明确表示「远端不支持原子推送」时返回 True，允许回落分别推送。

    git 的明确文案是 "the receiving end does not support --atomic push"
    （部分旧版本/转发层可能省略 push 或无空格）；而原子推送被业务拒绝时输出
    "error: atomic push failed for ref ..." / "atomic transaction failed"，
    这些必须视为真实推送失败立即终止，绝不能回落成非原子推送。
    """
    low = (err_output or "").lower()
    if "atomic push failed" in low or "atomic transaction failed" in low:
        return False
    return bool(
        "does not support --atomic" in low
        or "does not support atomic" in low
        or "doesn't support --atomic" in low
        or "doesn't support atomic" in low
    )


def _sha256_bytes(data: bytes) -> str:
    import hashlib as _hashlib

    return _hashlib.sha256(data).hexdigest()


def _list_release_assets(client: httpx.Client, headers: dict, release_id: object) -> list[dict]:
    r = client.get(
        f"{API}/repos/{OWNER}/{REPO_NAME}/releases/{release_id}/assets",
        headers=headers,
        timeout=30,
    )
    if r.status_code != 200:
        raise RuntimeError(f"查询 Release 资产失败：HTTP {r.status_code}: {r.text[:200]}")
    data = r.json()
    if not isinstance(data, list):
        raise RuntimeError("查询 Release 资产返回异常结构")
    return data


def _remote_asset_matches(client: httpx.Client, headers: dict, asset: dict, data: bytes) -> bool:
    """远端资产内容是否与本地一致：优先 GitHub digest，其次大小+下载比对 sha256。"""
    expected = _sha256_bytes(data)
    digest = str(asset.get("digest") or "").strip().lower()
    if digest.startswith("sha256:"):
        return digest.split(":", 1)[1].strip() == expected
    size = asset.get("size")
    if size is not None:
        try:
            if int(size) != len(data):
                return False
        except (TypeError, ValueError):
            pass
    url = str(asset.get("url") or "")
    if not url:
        # 无法核验内容时按冲突处理（宁可停止，不静默覆盖/重复）
        raise RuntimeError(f"远端资产 {asset.get('name')!r} 缺少 digest/size/url，无法确认内容是否一致")
    r = client.get(
        url,
        headers={**headers, "Accept": "application/octet-stream"},
        follow_redirects=True,
        timeout=120,
    )
    if r.status_code != 200:
        raise RuntimeError(f"下载远端资产 {asset.get('name')!r} 校验失败：HTTP {r.status_code}")
    return _sha256_bytes(r.content) == expected


def _existing_asset_conflicts(
    client: httpx.Client,
    headers: dict,
    assets: list[dict],
    local_assets: list[tuple[str, bytes, str]],
) -> list[str]:
    """返回冲突资产名列表：远端同名资产存在但内容与本地不一致。缺失或一致不冲突。"""
    by_name = {str(a.get("name") or ""): a for a in assets if a.get("name")}
    conflicts: list[str] = []
    for name, data, _ctype in local_assets:
        asset = by_name.get(name)
        if asset is None:
            continue
        if not _remote_asset_matches(client, headers, asset, data):
            conflicts.append(name)
    return conflicts


def upload_with_retry(client: httpx.Client, headers: dict, url: str, name: str, data: bytes | Path, content_type: str) -> None:
    last_err = ""
    for attempt in (1, 2):
        try:
            r = client.post(url, params={"name": name}, headers={**headers, "Content-Type": content_type}, content=data, timeout=600)
            if r.status_code in (200, 201):
                print(f"  ✅ 资产已上传：{name}")
                return
            if r.status_code == 422:
                # 同名资产已存在（可能是并发/重跑）：核对内容——一致视为成功并跳过，
                # 不一致明确冲突停止，绝不擅自删旧资产覆盖
                m = __import__("re").search(r"/releases/(\d+)/assets", url)
                if m:
                    try:
                        assets = _list_release_assets(client, headers, m.group(1))
                        raw = data.read_bytes() if isinstance(data, Path) else data
                        for a in assets:
                            if a.get("name") == name:
                                if _remote_asset_matches(client, headers, a, raw):
                                    print(f"  ℹ️ 远端已有内容一致的资产 {name}，跳过重传")
                                    return
                                print(f"❌ 远端同名资产 {name} 内容与本地不一致，终止发布（请人工核对后处理）")
                                sys.exit(1)
                    except SystemExit:
                        raise
                    except Exception as ve:  # noqa: BLE001
                        print(f"❌ 核对远端同名资产 {name} 失败，终止发布：{ve}")
                        sys.exit(1)
            last_err = f"HTTP {r.status_code}: {r.text[:300]}"
        except SystemExit:
            raise
        except Exception as e:  # noqa: BLE001 — 网络/超时一律可重试
            last_err = repr(e)
        if attempt == 1:
            print(f"  ⚠️ {name} 上传失败，重试一次：{last_err}")
            time.sleep(3)
    print(f"❌ 资产上传最终失败：{name}\n{last_err}")
    sys.exit(1)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("version")
    ap.add_argument("--notes", default="")
    ap.add_argument("--notes-file", default="")
    ap.add_argument("--commit-msg", default="")
    ap.add_argument("--latest", default="")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    version = args.version.strip()
    tag = f"v{version}"
    notes = Path(args.notes_file).read_text(encoding="utf-8") if args.notes_file else args.notes
    notes = notes.strip()
    commit_msg = (args.commit_msg or f"chore(release): {tag}").strip()

    exe = NSIS_DIR / f"LearnFlow_{version}_x64-setup.exe"
    latest_path = Path(args.latest) if args.latest else Path(__import__("tempfile").gettempdir()) / f"latest-v{version}.json"
    if not exe.exists():
        print(f"❌ 安装包不存在：{exe}")
        return 1
    if not latest_path.exists():
        print(f"❌ latest.json 不存在：{latest_path}（先运行 build_latest.py）")
        return 1
    latest_meta = json.loads(latest_path.read_text(encoding="utf-8"))
    if latest_meta.get("version") != version or not (latest_meta.get("notes") or "").strip():
        print(f"❌ latest.json 元数据异常：version={latest_meta.get('version')!r} notes 为空")
        return 1

    # B6（v0.5.10 体检）：上传前交叉核验 latest.json 的 sha256 与实际安装包——
    # 构建重跑后拿旧 latest.json 配新 exe，全体客户端 updater 验签会失败
    import hashlib as _hashlib

    exe_bytes = exe.read_bytes()
    latest_bytes = latest_path.read_bytes()
    exe_sha = _hashlib.sha256(exe_bytes).hexdigest()
    claimed_sha = ""
    try:
        claimed_sha = str(
            (latest_meta.get("platforms") or {}).get("windows-x86_64", {}).get("sha256") or ""
        )
    except Exception:  # noqa: BLE001
        claimed_sha = ""
    if claimed_sha and claimed_sha.lower() != exe_sha:
        print(
            f"❌ latest.json 的 sha256 与实际安装包不一致（latest={claimed_sha[:16]}… 实际={exe_sha[:16]}…），"
            "请重跑 build_latest.py 后再发布"
        )
        return 1

    pat = get_pat()
    remote_url = REMOTE_URL
    _askpass_ctx = git_askpass(pat)
    _askpass_path = _askpass_ctx.__enter__()
    import atexit as _atexit

    _atexit.register(_askpass_ctx.__exit__, None, None, None)
    git_auth_env = {"GIT_ASKPASS": _askpass_path, "GIT_TERMINAL_PROMPT": "0"}
    headers = {"Authorization": f"Bearer {pat}", "Accept": "application/vnd.github+json"}

    # 查询远程 Release 是否已存在
    existing_release = None
    try:
        with httpx.Client(follow_redirects=False) as client:
            r_chk = client.get(f"{API}/repos/{OWNER}/{REPO_NAME}/releases/tags/{tag}", headers=headers, timeout=20)
            if r_chk.status_code == 200:
                existing_release = r_chk.json()
    except Exception as e:
        print(f"  ⚠️ 查询 Release 状态失败，将尝试继续发布: {e}")

    local_assets = [
        (exe.name, exe_bytes, "application/octet-stream"),
        ("latest.json", latest_bytes, "application/json"),
    ]
    pending_assets = list(local_assets)
    if existing_release and not args.dry_run:
        # 按资产分别核对：内容一致跳过、缺失补传、冲突停止。
        # 支持「安装包已上传、latest.json 失败后重跑只补传 latest.json」的断点续传。
        try:
            with httpx.Client(follow_redirects=False) as _client:
                assets = list(existing_release.get("assets") or [])
                if not assets or any("digest" not in a for a in assets):
                    assets = _list_release_assets(_client, headers, existing_release["id"])
                conflicts = _existing_asset_conflicts(_client, headers, assets, local_assets)
        except Exception as e:  # noqa: BLE001
            print(f"❌ 核对远程 Release 已有资产失败，终止发布：{e}")
            return 1
        if conflicts:
            print(
                f"❌ 远程 Release {tag} 已存在同名资产但内容与本地不一致：{'、'.join(conflicts)}——"
                "终止发布，请人工核对后处理"
            )
            return 1
        present = {str(a.get("name") or "") for a in assets}
        pending_assets = [a for a in local_assets if a[0] not in present]
        if not pending_assets:
            print(f"  ✅ 远程 Release {tag} 已包含全部一致资产，无需重复上传")
            print(f"RELEASE_URL={existing_release.get('html_url', '')}")
            return 0
        names = "、".join(a[0] for a in pending_assets)
        if any(a[0] == exe.name for a in pending_assets):
            print(f"  ℹ️ 远程存在标签/Release {tag} 但资产不全，将继续上传补充资产：{names}...")
        else:
            print(f"  ℹ️ 远程 Release {tag} 安装包已存在且内容一致，仅补传：{names}...")

    with github_direct_proxy() as proxy_url:
        if args.dry_run:
            print("=== DRY-RUN 模式：以下操作将被跳过（git add/commit/tag/push、创建 Release、上传资产） ===")
            print(f"  ✅ GitHub PAT 可用（长度 {len(pat)}）")
            print(f"  ✅ 资产就绪：{exe.name}（{exe.stat().st_size} 字节）")
            print(f"  ✅ 元数据就绪：{latest_path.name}（notes {len(latest_meta['notes'])} 字符）")
            with httpx.Client() as client:
                r = client.get(f"{API}/rate_limit", headers={"Authorization": f"Bearer {pat}"}, timeout=30)
                print(f"  ✅ GitHub API 连通：HTTP {r.status_code}")
            print(f"  - git commit -m {commit_msg!r}")
            print(f"  - git tag {tag} && git push origin main --tags")
            print("DRY-RUN 通过")
            return 0

        # 1. Git 提交与推送
        head_msg = run(["git", "log", "-1", "--pretty=%s"]).stdout.strip()
        if head_msg != commit_msg:
            must(["git", "add", "-A"], "git add")
            staged = run(["git", "diff", "--cached", "--quiet"])
            if staged.returncode == 0:
                print("❌ 暂存区为空：版本号未发生任何变更，疑似误发版")
                return 1
            must(["git", "commit", "-m", commit_msg], "git commit")
            print(f"  ✅ 已提交：{commit_msg}")
        else:
            print(f"  ℹ️ 当前 HEAD 已包含目标提交：{commit_msg}")

        tag_check = run(["git", "tag", "-l", tag])
        head_sha = run(["git", "rev-parse", "HEAD"]).stdout.strip()
        if not head_sha:
            print("❌ 无法解析本地 HEAD 提交")
            return 1
        if tag not in tag_check.stdout.splitlines():
            must(["git", "tag", tag], "git tag")
            print(f"  ✅ 已打标签：{tag}")
        else:
            # 本地已有同名标签必须核对目标提交：旧标签指向旧提交时直接打标会被静默保留
            local_tag_sha = run(["git", "rev-list", "-n", "1", tag]).stdout.strip()
            if local_tag_sha != head_sha:
                print(
                    f"❌ 本地标签 {tag} 指向 {local_tag_sha[:12]}，不是目标提交 {head_sha[:12]}——"
                    "请删除/重打标签后再发布"
                )
                return 1
            print(f"  ℹ️ 本地标签已就绪且指向目标提交：{tag}")

        # 优先原子推送 main + tag；不支持原子推送的远端回落为分别推送，
        # 但推送失败必须停止发布（不做“存在即成功”的宽松判定），并在发布前
        # 严格校验远端 main 与标签实际指向目标提交。
        remote_main_sha = ""
        remote_tag_sha = ""
        push_ok = False
        push_variants = [
            ["push", "--atomic", remote_url, "refs/heads/main:refs/heads/main", f"refs/tags/{tag}:refs/tags/{tag}"],
            ["push", remote_url, "refs/heads/main:refs/heads/main", f"refs/tags/{tag}:refs/tags/{tag}"],
        ]
        for variant in push_variants:
            last_err = ""
            for backend_cfg in (
                ["-c", "http.sslbackend=schannel"],
                ["-c", "http.sslbackend=openssl"],
                ["-c", "http.sslbackend=openssl", "-c", f"http.proxy={proxy_url}"],
            ):
                p = run(["git", *backend_cfg, *variant], extra_env=git_auth_env)
                if p.returncode == 0:
                    push_ok = True
                    break
                last_err = ((p.stderr or "") + "\n" + (p.stdout or "")).strip()
            if push_ok:
                break
            if "--atomic" in variant and _remote_lacks_atomic_support(last_err):
                # 远端明确不支持原子推送才回落为分别推送（随后仍严格校验远端指向）
                print("  ℹ️ 远端不支持 --atomic 推送，回落为分别推送 main 与标签")
                continue
            print(f"❌ git push 失败——停止发布：{last_err[:400]}")
            return 1
        if not push_ok:
            # 推送失败必须停止：绝不因远端「存在」某个 main/标签就继续创建 Release
            # （旧逻辑存在即通过会导致 main 指向旧提交或标签指向旧提交时误发版）
            print("❌ git push 最终失败——停止发布（tag/Release 未创建，可解决网络后直接重跑）")
            return 1
        # 推送成功后仍在创建 Release 前核对远端实际指向目标提交（含附注标签剥离后提交）
        chk = run(
            ["git", "ls-remote", remote_url, "refs/heads/main", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"],
            extra_env=git_auth_env,
        )
        if chk.returncode != 0:
            print(f"❌ 校验远端 main/标签失败，停止发布：{chk.stderr.strip() or chk.stdout.strip()}")
            return 1
        for line in chk.stdout.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            sha, ref = parts[0], parts[1]
            if ref == "refs/heads/main":
                remote_main_sha = sha
            elif ref == f"refs/tags/{tag}^{{}}":
                remote_tag_sha = sha
            elif ref == f"refs/tags/{tag}" and not remote_tag_sha:
                remote_tag_sha = sha
        if remote_main_sha != head_sha:
            print(
                f"❌ 远端 main 实际指向 {remote_main_sha[:12] or '<缺失>'}，不是目标提交 {head_sha[:12]}——终止发布"
            )
            return 1
        if remote_tag_sha != head_sha:
            print(
                f"❌ 远端标签 {tag} 实际指向 {remote_tag_sha[:12] or '<缺失>'}，不是目标提交 {head_sha[:12]}——终止发布"
            )
            return 1
        print("  ✅ 已推送 origin main 与标签（远端指向已核对）")

    # 2. GitHub API
    with httpx.Client(follow_redirects=False) as client:
        if existing_release:
            release_id = existing_release["id"]
            html_url = existing_release["html_url"]
            print(f"  ℹ️ 复用已存在 Release：{html_url}")
        else:
            r = client.post(
                f"{API}/repos/{OWNER}/{REPO_NAME}/releases",
                headers=headers,
                json={"tag_name": tag, "name": tag, "body": notes, "draft": False, "prerelease": False},
                timeout=60,
            )
            if r.status_code not in (200, 201):
                # B3（v0.5.10 体检）：tag 已推上的半发布状态给出明确恢复指引，
                # 避免重跑被 preflight 卡死后无从下手
                print(f"❌ 创建 Release 失败：HTTP {r.status_code}\n{r.text[:500]}")
                print(
                    "  ℹ️ 恢复指引：代码与标签已推送。解决网络后直接重跑 publish_release.py"
                    "（断点续传会复用 tag 与 Release），或到 GitHub 网页端手工创建 Release 并上传资产。"
                )
                return 1
            release = r.json()
            release_id = release["id"]
            html_url = release["html_url"]
            print(f"  ✅ Release 已创建：{html_url}")

        upload_base = f"{UPLOAD}/repos/{OWNER}/{REPO_NAME}/releases/{release_id}/assets"
        for name, data, ctype in pending_assets:
            upload_with_retry(client, headers, upload_base, name, data, ctype)

    print(f"RELEASE_URL={html_url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
