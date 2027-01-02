import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync, rmSync, statSync, writeFileSync } from "node:fs";
import { join, resolve, relative } from "node:path";

type BuildTarget = "desktop" | "web";

function collectOutputFiles(dir: string, skipNames: Set<string>, acc: string[] = []): string[] {
  for (const name of readdirSync(dir)) {
    if (skipNames.has(name)) continue;
    const full = join(dir, name);
    if (statSync(full).isDirectory()) collectOutputFiles(full, skipNames, acc);
    else acc.push(full);
  }
  return acc;
}

function readWebReleaseInfo(): { version: string; api_version: string; requires_server_api: { min: string; max: string } } {
  let version = "1.0.0";
  try {
    version = readFileSync(new URL("../web/VERSION", import.meta.url), "utf8").replace(/^\uFEFF/, "").trim() || version;
  } catch {
    /* 保持默认值 */
  }
  let apiVersion = "1.0";
  let requires = { min: "1.0", max: "1.0" };
  try {
    const compat = JSON.parse(readFileSync(new URL("../web/api-compat.json", import.meta.url), "utf8").replace(/^\uFEFF/, ""));
    apiVersion = String(compat?.api_version || apiVersion);
    requires = {
      min: String(compat?.requires_server_api?.min || requires.min),
      max: String(compat?.requires_server_api?.max || requires.max),
    };
  } catch {
    /* 保持默认值 */
  }
  return { version, api_version: apiVersion, requires_server_api: requires };
}

function webArtifactsPlugin(base: string, webInfo: ReturnType<typeof readWebReleaseInfo>) {
  let resolvedRoot = "";
  let resolvedOutDir = "dist";
  return {
    name: "learnflow-web-artifacts",
    apply: "build" as const,
    configResolved(config: any) {
      resolvedRoot = config.root;
      resolvedOutDir = config.build.outDir;
    },
    closeBundle() {
      const outDir = resolve(resolvedRoot, resolvedOutDir);
      if (!existsSync(outDir)) return;

      // Web 独立版本文件：部署脚本/更新检查通过 /app/version.json 校验实际运行版本
      writeFileSync(
        join(outDir, "version.json"),
        JSON.stringify(
          {
            component: "web",
            version: webInfo.version,
            api_version: webInfo.api_version,
            requires_server_api: webInfo.requires_server_api,
          },
          null,
          2
        ) + "\n",
        "utf8"
      );

      // 清单作用域固定为 Web 基路径（/app/）
      const manifestPath = join(outDir, "manifest.webmanifest");
      if (existsSync(manifestPath)) {
        try {
          const manifest = JSON.parse(readFileSync(manifestPath, "utf8"));
          manifest.start_url = base;
          manifest.scope = base;
          writeFileSync(manifestPath, JSON.stringify(manifest, null, 2) + "\n", "utf8");
        } catch {
          /* 保持原清单 */
        }
      }

      // 缓存版本绑定 Web 构建标识（产物内容摘要）
      const files = collectOutputFiles(outDir, new Set()).sort();
      const hash = createHash("sha256");
      for (const file of files) {
        hash.update(relative(outDir, file).replace(/\\/g, "/"));
        hash.update(readFileSync(file));
      }
      const buildId = hash.digest("hex").slice(0, 16);
      const swPath = join(outDir, "sw.js");
      if (existsSync(swPath)) {
        const source = readFileSync(swPath, "utf8");
        writeFileSync(swPath, source.replace(/__LF_WEB_BUILD__/g, buildId), "utf8");
      }
    },
  };
}

// 开发期：5173 端口，/api 代理到本地后端
// 构建期：默认桌面构建输出到 backend/app/static，基路径 "/"；
// Web 构建（--mode web / VITE_TARGET=web / 兼容 VITE_BASE=/app/）输出独立 dist，基路径 "/app/"。
function normalizeViteBase(raw: string | undefined): string {
  let base = String(raw || "/").trim();
  if (!base || base === "." || base === "./") return "/";
  if (!base.startsWith("/")) base = "/" + base;
  if (!base.endsWith("/")) base += "/";
  return base.replace(/\/{2,}/g, "/");
}

function resolveBuildTarget(mode: string, env: Record<string, string | undefined>): BuildTarget {
  const explicit = String(env.VITE_TARGET || "").trim().toLowerCase();
  if (explicit === "web" || explicit === "desktop") return explicit;
  if (mode === "web") return "web";
  if (mode === "desktop") return "desktop";
  // 兼容既有 Dockerfile 命令：VITE_BASE=/app/ npm run build -- --outDir dist
  if (env.VITE_BASE && normalizeViteBase(env.VITE_BASE) === "/app/") return "web";
  return "desktop";
}

function desktopArtifactsPlugin() {
  let resolvedRoot = "";
  let resolvedOutDir = "../backend/app/static";
  return {
    name: "learnflow-desktop-artifacts",
    apply: "build" as const,
    configResolved(config: any) {
      resolvedRoot = config.root;
      resolvedOutDir = config.build.outDir;
    },
    closeBundle() {
      const outDir = resolve(resolvedRoot, resolvedOutDir);
      const swPath = join(outDir, "sw.js");
      if (existsSync(swPath)) {
        rmSync(swPath, { force: true });
      }
    },
  };
}

function entryHtmlPlugin(entry: string) {
  return {
    name: "learnflow-entry-html",
    transformIndexHtml: {
      // 必须在 Vite 解析模块脚本之前选定入口。
      order: "pre" as const,
      handler(html: string) {
        return html.replace("/src/entries/desktop.tsx", entry);
      },
    },
  };
}

export default defineConfig(({ mode }) => {
  const env = ((globalThis as any).process?.env || {}) as Record<string, string | undefined>;
  const target = resolveBuildTarget(mode, env);
  const isWeb = target === "web";
  const base = normalizeViteBase(env.VITE_BASE || (isWeb ? "/app/" : "/"));
  const entry = isWeb ? "/src/entries/web.tsx" : "/src/entries/desktop.tsx";
  const rootDir = String((globalThis as any).process?.cwd?.() || ".")
    .replace(/\\/g, "/")
    .replace(/\/$/, "");
  const platformBridge = `${rootDir}/src/platform/${isWeb ? "bridge.web.ts" : "bridge.ts"}`;
  const webInfo = readWebReleaseInfo();

  return {
    base,
    define: {
      __LF_WEB_VERSION__: JSON.stringify(webInfo.version),
    },
    plugins: [
      react(),
      entryHtmlPlugin(entry),
      ...(isWeb ? [webArtifactsPlugin(base, webInfo)] : [desktopArtifactsPlugin()]),
    ],
    resolve: {
      alias: {
        "@platform-bridge": platformBridge,
      },
    },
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
      outDir: isWeb ? "dist" : "../backend/app/static",
      emptyOutDir: true,
    },
  };
});
