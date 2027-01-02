// Web 独立版本（构建期由 frontend/vite.config.ts 从 web/VERSION 注入）
export const WEB_VERSION: string =
  typeof __LF_WEB_VERSION__ !== "undefined" && __LF_WEB_VERSION__ ? __LF_WEB_VERSION__ : "0.0.0";

/** 简单比较 x.y.z，返回 candidate 是否比 current 新 */
export function isNewerSemver(candidate: string, current: string): boolean {
  const parse = (value: string) => {
    const clean = String(value || "").trim().replace(/^v/, "");
    const parts = clean.split(".").map((p) => Number.parseInt(p, 10));
    if (parts.length !== 3 || parts.some((n) => Number.isNaN(n))) return null;
    return parts as [number, number, number];
  };
  const a = parse(candidate);
  const b = parse(current);
  if (!a || !b) return false;
  if (a[0] !== b[0]) return a[0] > b[0];
  if (a[1] !== b[1]) return a[1] > b[1];
  return a[2] > b[2];
}
