// 访问密钥失效（401）自救：云端模式经 /auth/verify 刷新 HttpOnly Cookie；
// 桌面局域网模式（无 /auth/verify）回退写入 localStorage。
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type ReactNode } from "react";
import { Button, Input, Modal } from "./ui";
import { getAccessToken } from "../lib/api";
import { invalidateCacheRequests, setOfflineCacheScope } from "../lib/offlineCache";
import {
  clearAllUserBrowserStorage,
  configureUserStorageMode,
  setUserStorageScope,
} from "../lib/userStorage";
import { usePlatform } from "../platform/PlatformContext";
import { CapabilitiesProvider } from "../platform/CapabilitiesContext";
import { buildSessionScopeKey } from "../platform/capabilities";
import type { CapabilitiesResponse } from "../lib/types";

const CLOUD_SCOPE_STORAGE_KEY = "learnflow-cloud-cache-scope";
const SUPPORTED_API_MAJOR = "1";

function isApiVersionCompatible(apiVersion: string | undefined): boolean {
  if (!apiVersion) return true;
  const major = String(apiVersion).trim().split(".")[0];
  return major === SUPPORTED_API_MAJOR;
}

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

export default function AuthGate({ children }: { children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const [err, setErr] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [activeScope, setActiveScope] = useState<string | null>(null);
  const { deployment, isDesktopShell } = usePlatform();
  const queryClient = useQueryClient();
  const isCloudDeployment = deployment === "cloud";

  useEffect(() => {
    configureUserStorageMode(isCloudDeployment);
  }, [isCloudDeployment]);

  useEffect(() => {
    const onExpired = () => {
      invalidateCacheRequests();
      setOpen(true);
      setErr("");
      setValue("");
      setSubmitting(false);
    };
    window.addEventListener("learnflow:auth-expired", onExpired);
    return () => window.removeEventListener("learnflow:auth-expired", onExpired);
  }, []);

  // 静态 Web 的首次访问没有服务端登录页。必须先取得能力身份（instance_id/user.id/session_gen），
  // 设置账号级离线缓存作用域后才挂载学习页面；切换会话先清旧缓存与 Query 缓存。
  const capabilitiesQuery = useQuery({
    queryKey: ["cloud-capabilities"],
    refetchOnWindowFocus: "always",
    retry: false,
    staleTime: 0,
    queryFn: async ({ signal }) => {
      const token = isCloudDeployment ? "" : getAccessToken();
      const response = await fetch("/api/capabilities", {
        headers: token ? { "x-access-token": token } : {},
        cache: "no-store",
        signal,
        credentials: "same-origin",
      });
      if (!response.ok) throw new Error("无法连接服务端");
      return (await response.json()) as CapabilitiesResponse;
    },
  });

  // 同源标签页共享会话 Cookie。其他标签页切换账号后不能沿用这里的查询和草稿。
  useEffect(() => {
    if (!isCloudDeployment) return;
    const onScopeChange = (event: StorageEvent) => {
      if (event.key === CLOUD_SCOPE_STORAGE_KEY && event.newValue !== activeScope) {
        invalidateCacheRequests();
        window.location.reload();
      }
    };
    window.addEventListener("storage", onScopeChange);
    return () => window.removeEventListener("storage", onScopeChange);
  }, [activeScope, isCloudDeployment]);

  const capabilities = capabilitiesQuery.data ?? null;
  const scopeKey = buildSessionScopeKey(capabilities);

  useEffect(() => {
    if (!isCloudDeployment || !scopeKey) return;
    let cancelled = false;
    void (async () => {
      let previous: string | null = null;
      try {
        previous = localStorage.getItem(CLOUD_SCOPE_STORAGE_KEY);
      } catch {
        /* 存储不可用 */
      }
      if (previous && previous !== scopeKey) {
        await clearAllUserBrowserStorage();
        queryClient.clear();
      }
      if (cancelled) return;
      setOfflineCacheScope(scopeKey);
      setUserStorageScope(scopeKey);
      try {
        localStorage.setItem(CLOUD_SCOPE_STORAGE_KEY, scopeKey);
      } catch {
        /* ignore */
      }
      setActiveScope(scopeKey);
    })();
    return () => {
      cancelled = true;
    };
  }, [isCloudDeployment, scopeKey, queryClient]);

  if (capabilities && !isApiVersionCompatible(capabilities.api_version)) {
    return (
      <main className="grid min-h-screen place-content-center gap-3 p-6 text-center">
        <h1 className="text-lg font-semibold text-gray-900 dark:text-gray-100">
          前后端版本不兼容
        </h1>
        <p className="max-w-md text-sm text-gray-600 dark:text-gray-400">
          当前服务端 API 版本为 {capabilities.api_version}（本前端要求 {SUPPORTED_API_MAJOR}.x）。
          请刷新页面或联系管理员升级匹配版本后再继续写入。
        </p>
        <div>
          <Button onClick={() => window.location.reload()}>重新检查</Button>
        </div>
      </main>
    );
  }

  if (isCloudDeployment) {
    if (capabilitiesQuery.isError) {
      return (
        <main className="grid min-h-screen place-content-center gap-4 text-center">
          <p>暂时无法连接学习服务，请稍后重试。</p>
          <Button onClick={() => void capabilitiesQuery.refetch()}>重新连接</Button>
        </main>
      );
    }
    if (capabilitiesQuery.isPending) {
      return <p role="status" className="p-6">正在检查登录状态…</p>;
    }
    if (scopeKey && activeScope !== scopeKey) {
      return <p role="status" className="p-6">正在初始化学习空间…</p>;
    }
    if (scopeKey && activeScope === scopeKey && !open) {
      return <CapabilitiesProvider key={scopeKey} capabilities={capabilities}>{children}</CapabilitiesProvider>;
    }
  } else if (!open) {
    if (!isDesktopShell && capabilitiesQuery.isPending) {
      return <p role="status" className="p-6">正在检查访问权限…</p>;
    }
    if (
      !isDesktopShell &&
      capabilities &&
      capabilities.auth_status !== "authenticated"
    ) {
      // 局域网 / 非桌面壳本地浏览器未认证时直接进入令牌录入弹窗，避免子页先刷 401
    } else {
      return <CapabilitiesProvider capabilities={capabilities}>{children}</CapabilitiesProvider>;
    }
  }

  const submit = async () => {
    if (submitting) return;
    const token = extractToken(value);
    if (!token) {
      setErr(
        isCloudDeployment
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
          localStorage.removeItem(CLOUD_SCOPE_STORAGE_KEY);
        } catch {
          /* ignore */
        }
        await clearAllUserBrowserStorage();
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
      if (!isCloudDeployment && (resp.status === 404 || resp.status === 405)) {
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
    <Modal open={true} onClose={() => !isCloudDeployment && setOpen(false)} title={isCloudDeployment ? "登录 LearnFlow" : "访问密钥已失效"} width="max-w-md">
      <p className="text-sm text-gray-600 dark:text-gray-400">
        {isCloudDeployment
          ? "请输入管理员分配的访问密钥，登录后继续学习。"
          : "局域网访问令牌已被更换或过期。请在运行 LearnFlow 的电脑上打开「设置 → 数据与安全」，复制最新访问地址（或令牌）粘贴到下方。"}
      </p>
      <div className="mt-3 flex items-center gap-2">
        <Input
          className="flex-1"
          type="password"
          autoFocus
          value={value}
          onChange={(e) => setValue(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void submit();
          }}
          placeholder={isCloudDeployment ? "粘贴 lfk_ 开头的访问密钥" : "粘贴完整访问地址（?token=…）或令牌"}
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
        {isCloudDeployment ? <a className="self-center text-sm" href="/">返回首页</a> : (
          <Button variant="secondary" onClick={() => setOpen(false)}>稍后</Button>
        )}
        <Button disabled={submitting} onClick={() => void submit()}>
          {submitting ? "验证中…" : "验证并刷新"}
        </Button>
      </div>
      {!isCloudDeployment && (
        <p className="mt-3 text-[11px] text-gray-400 dark:text-gray-500">
          当前缓存令牌：{getAccessToken() ? "已保存（已失效）" : "无"}
        </p>
      )}
    </Modal>
  );
}
