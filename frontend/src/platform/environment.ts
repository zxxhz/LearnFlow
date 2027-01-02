// 访问端环境契约（仅表达部署/运行环境，不推断或授予身份权限）
export type Deployment = "local" | "cloud";
export type Runtime = "tauri" | "browser";
export type ClientKind = "desktop_shell" | "local_browser" | "lan_browser" | "cloud_browser";

export interface AppPlatform {
  deployment: Deployment;
  runtime: Runtime;
  clientKind: ClientKind;
  basePath: string;
  isDesktopShell: boolean;
  hasDesktopBridge: boolean;
}

export interface ResolvePlatformInput {
  deployment: Deployment;
  basePath: string;
  isTauriShell?: boolean;
  hostname?: string;
}

export function detectTauriShell(win?: { __TAURI_INTERNALS__?: unknown } | null): boolean {
  return Boolean(win && "__TAURI_INTERNALS__" in win);
}

export function isLoopbackHostname(hostname: string | undefined | null): boolean {
  const host = String(hostname || "")
    .trim()
    .toLowerCase()
    .replace(/^\[|\]$/g, "");
  return host === "localhost" || host === "127.0.0.1" || host === "::1";
}

export function resolveAppPlatform(input: ResolvePlatformInput): AppPlatform {
  const deployment = input.deployment;
  // 云端入口永远不启用桌面桥，即使运行环境里意外存在 Tauri 注入
  const isDesktopShell = deployment === "local" && Boolean(input.isTauriShell);
  const runtime: Runtime = isDesktopShell ? "tauri" : "browser";
  const clientKind: ClientKind =
    deployment === "cloud"
      ? "cloud_browser"
      : isDesktopShell
      ? "desktop_shell"
      : isLoopbackHostname(input.hostname)
      ? "local_browser"
      : "lan_browser";
  return {
    deployment,
    runtime,
    clientKind,
    basePath: input.basePath,
    isDesktopShell,
    hasDesktopBridge: isDesktopShell,
  };
}
