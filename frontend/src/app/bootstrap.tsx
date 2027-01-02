import React from "react";
import ReactDOM from "react-dom/client";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter } from "react-router-dom";
import App from "../App";
import "katex/dist/katex.min.css";
import "../styles/index.css";
import { applyTheme, getTheme } from "../lib/theme";
import { APP_BASE, routerBasenameForBase } from "../lib/basePath";
import { bootstrapDesktopAdminAuth, isDesktopShell } from "@platform-bridge";
import { resolveAppPlatform, type Deployment } from "../platform/environment";
import { PlatformProvider } from "../platform/PlatformContext";

export interface StartAppOptions {
  deployment: Deployment;
}

/** 局域网访问：若 URL 携带 token，自动持久化便于后续 API 请求携带 */
function captureLanTokenFromUrl(): void {
  if (typeof window === "undefined") return;
  const urlParams = new URLSearchParams(window.location.search);
  const token = urlParams.get("token");
  if (!token) return;
  let stored = false;
  try {
    localStorage.setItem("lf_access_token", token);
    stored = true;
  } catch {
    /* 存储不可用 */
  }
  // 令牌已入 localStorage 后从地址栏抹掉 query，避免 token 残留在
  // URL / 浏览器历史 / PWA 导航缓存键中被复制外泄；
  // 存储写入失败时保留 URL（getAccessToken 仍会从 query 兜底读取，首跳鉴权不受影响）
  if (stored) {
    try {
      window.history.replaceState(null, "", window.location.pathname + window.location.hash);
    } catch {
      /* ignore */
    }
  }
}

export function startApp(options: StartAppOptions): void {
  // 主题在首帧前应用，避免闪白/闪黑
  applyTheme(getTheme());

  const hostname =
    typeof window !== "undefined" ? window.location.hostname : "";
  const platform = resolveAppPlatform({
    deployment: options.deployment,
    basePath: APP_BASE,
    isTauriShell: isDesktopShell(),
    hostname,
  });

  if (options.deployment === "local") captureLanTokenFromUrl();

  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: 1, refetchOnWindowFocus: false, staleTime: 15_000 },
    },
  });

  const mount = () => {
    ReactDOM.createRoot(document.getElementById("root")!).render(
      <React.StrictMode>
        <PlatformProvider platform={platform}>
          <QueryClientProvider client={queryClient}>
            <BrowserRouter
              basename={routerBasenameForBase(APP_BASE)}
              future={{ v7_startTransition: true, v7_relativeSplatPath: true }}
            >
              <App />
            </BrowserRouter>
          </QueryClientProvider>
        </PlatformProvider>
      </React.StrictMode>
    );
  };

  if (platform.isDesktopShell) {
    // 桌面壳：先用本机管理令牌换取 HttpOnly 管理会话 Cookie，再挂载应用
    void bootstrapDesktopAdminAuth()
      .catch(() => false)
      .finally(mount);
  } else {
    mount();
  }
}
