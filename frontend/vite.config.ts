import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// 开发期：5173 端口，/api 代理到本地后端
// 构建期：产物直接输出到 backend/app/static，由 FastAPI 托管（PRD §7.1）
// 服务端镜像可通过 VITE_BASE=/app/ 指定子路径部署（公开首页 / 让位给空白备案页）；
// 桌面端构建保持默认基路径 "/"。
function normalizeViteBase(raw: string | undefined): string {
  let base = String(raw || "/").trim();
  if (!base || base === "." || base === "./") return "/";
  if (!base.startsWith("/")) base = "/" + base;
  if (!base.endsWith("/")) base += "/";
  return base.replace(/\/{2,}/g, "/");
}

export default defineConfig({
  base: normalizeViteBase((globalThis as any).process?.env?.VITE_BASE || "/"),
  plugins: [react()],
  server: {
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8420",
        changeOrigin: true,
        headers: {
          origin: "http://127.0.0.1:8420",
        },
        configure: (proxy) => {
          proxy.on("proxyReq", (proxyReq) => {
            proxyReq.setHeader("Origin", "http://127.0.0.1:8420");
          });
        },
      },
    },
  },
  build: {
    outDir: "../backend/app/static",
    emptyOutDir: true,
  },
});
