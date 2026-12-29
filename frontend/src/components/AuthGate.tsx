// 访问密钥失效（401）自救：云端模式经 /auth/verify 刷新 HttpOnly Cookie；
// 桌面局域网模式（无 /auth/verify）回退写入 localStorage。
import { useEffect, useState } from "react";
import { Button, Input, Modal } from "./ui";
import { getAccessToken } from "../lib/api";
import { APP_BASE } from "../lib/basePath";
import { clearOfflineCache } from "../lib/offlineCache";

function extractToken(input: string): string | null {
  const t = input.trim();
  if (!t) return null;
  // 直接粘贴令牌（与服务端 _KEY_RE 保持一致：支持 . _ ~ -）
  if (/^[A-Za-z0-9._~-]{16,128}$/.test(t)) return t;
  // 粘贴完整地址 http://host:port/?token=xxx
  try {
    const u = new URL(t);
    const token = u.searchParams.get("token");
    if (token) return token;
  } catch {
    /* 非完整地址 */
  }
  const m = t.match(/token=([A-Za-z0-9._~-]+)/);
  return m ? m[1] : null;
}

export default function AuthGate() {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const [err, setErr] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const isCloudSubpath = APP_BASE !== "/";

  useEffect(() => {
    const onExpired = () => {
      setOpen(true);
      setErr("");
      setValue("");
      setSubmitting(false);
    };
    window.addEventListener("learnflow:auth-expired", onExpired);
    return () => window.removeEventListener("learnflow:auth-expired", onExpired);
  }, []);

  if (!open) return null;

  const submit = async () => {
    if (submitting) return;
    const token = extractToken(value);
    if (!token) {
      setErr(
        isCloudSubpath
          ? "未能识别访问密钥，请粘贴管理员分配的完整密钥"
          : "未能识别令牌：请粘贴完整访问地址（含 ?token=…）或令牌本身"
      );
      return;
    }
    setErr("");
    setSubmitting(true);
    try {
      const resp = await fetch("/auth/verify", {
        method: "POST",
        headers: { "x-server-token": token },
        credentials: "same-origin",
      });
      if (resp.ok) {
        try {
          localStorage.removeItem("lf_access_token");
        } catch {
          /* ignore */
        }
        await clearOfflineCache();
        setOpen(false);
        window.location.reload();
        return;
      }
      if (resp.status === 429) {
        setErr("尝试次数过多，请稍后再试");
        return;
      }
      if (resp.status === 401) {
        setErr("访问密钥错误或已失效");
        return;
      }
      if (resp.status === 404 || resp.status === 405) {
        // 本地桌面局域网服务无 /auth/verify，回退旧缓存模式
        try {
          localStorage.setItem("lf_access_token", token);
        } catch {
          /* ignore */
        }
        setOpen(false);
        window.location.reload();
        return;
      }
      setErr(`验证失败（HTTP ${resp.status}）`);
    } catch {
      setErr("网络请求失败，请检查服务端是否在线");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal open={open} onClose={() => setOpen(false)} title="访问密钥已失效" width="max-w-md">
      <p className="text-sm text-gray-600 dark:text-gray-400">
        {isCloudSubpath
          ? "当前访问密钥已失效或已被重置。请粘贴管理员分配的新访问密钥重新验证。"
          : "局域网访问令牌已被更换或过期。请在运行 LearnFlow 的电脑上打开「设置 → 局域网访问」，复制最新访问地址（或令牌）粘贴到下方。"}
      </p>
      <div className="mt-3 flex items-center gap-2">
        <Input
          className="flex-1"
          autoFocus
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void submit();
          }}
          placeholder={isCloudSubpath ? "粘贴 lfk_ 开头的访问密钥" : "http://192.168.x.x:8420/?token=… 或直接粘贴令牌"}
          aria-label="新的访问密钥或地址"
        />
        <Button
          variant="secondary"
          type="button"
          className="shrink-0"
          onClick={async () => {
            if (!navigator.clipboard?.readText) {
              setErr("当前浏览器不支持快捷粘贴，请手动粘贴");
              return;
            }
            try {
              const txt = (await navigator.clipboard.readText()).trim();
              if (!txt) {
                setErr("剪贴板为空");
                return;
              }
              setErr("");
              setValue(txt);
            } catch {
              setErr("未能读取剪贴板权限，请手动粘贴");
            }
          }}
        >
          粘贴
        </Button>
      </div>
      {err && <p className="mt-2 text-xs text-red-600 dark:text-red-400">{err}</p>}
      <div className="mt-4 flex justify-end gap-2">
        <Button variant="secondary" onClick={() => setOpen(false)}>
          稍后
        </Button>
        <Button disabled={submitting} onClick={() => void submit()}>
          {submitting ? "验证中…" : "验证并刷新"}
        </Button>
      </div>
      {!isCloudSubpath && (
        <p className="mt-3 text-[11px] text-gray-400 dark:text-gray-500">
          当前缓存令牌：{getAccessToken() ? "已保存（已失效）" : "无"}
        </p>
      )}
    </Modal>
  );
}
