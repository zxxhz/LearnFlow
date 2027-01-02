// 应用部署基路径：由 Vite 的 BASE_URL 在构建期注入
// 服务端镜像构建使用 /app/；桌面端与根路径部署使用 /
export function normalizeAppBase(raw: string | undefined | null): string {
  let base = String(raw || "/").trim();
  if (!base || base === "." || base === "./") base = "/";
  if (!base.startsWith("/")) base = "/" + base;
  if (!base.endsWith("/")) base += "/";
  return base.replace(/\/{2,}/g, "/");
}

export const APP_BASE: string = (() => {
  const raw =
    typeof import.meta === "object" &&
    (import.meta as any).env &&
    (import.meta as any).env.BASE_URL
      ? String((import.meta as any).env.BASE_URL)
      : "/";
  return normalizeAppBase(raw);
})();

/** 拼接应用内静态资源/页面地址：appUrl("sw.js") → /app/sw.js 或 /sw.js */
export function appUrl(path = ""): string {
  return APP_BASE + String(path).replace(/^\/+/, "");
}

/** 路由 basename：仅由构建基路径决定，不用于推断部署环境 */
export function routerBasenameForBase(base: string = APP_BASE): string | undefined {
  const normalized = normalizeAppBase(base);
  return normalized === "/" ? undefined : normalized.replace(/\/$/, "");
}
