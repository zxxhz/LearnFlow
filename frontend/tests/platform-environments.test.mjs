import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { resolveAppPlatform } from "../src/platform/environment.ts";
import { buildSessionScopeKey, cloudFeatureEnabled } from "../src/platform/capabilities.ts";
import { routerBasenameForBase } from "../src/lib/basePath.ts";
import {
  baseUrlChangeRequiresKey,
  buildLlmSettingsPayload,
  cleanSecretDraft,
} from "../src/lib/cloudSettings.ts";
import viteConfig from "../vite.config.ts";

test("访问端识别不依赖 URL 前缀，也不授予浏览器桌面桥", () => {
  for (const [deployment, hostname, isTauriShell, expected] of [
    ["local", "127.0.0.1", true, "desktop_shell"],
    ["local", "[::1]", false, "local_browser"],
    ["local", "192.168.1.20", false, "lan_browser"],
    ["cloud", "localhost", true, "cloud_browser"],
  ]) {
    const platform = resolveAppPlatform({ deployment, hostname, isTauriShell, basePath: "/" });
    assert.equal(platform.clientKind, expected);
    assert.equal(platform.hasDesktopBridge, expected === "desktop_shell");
  }
});

test("云端会话作用域键绑定 instance_id / user.id / session_gen / access_scope", () => {
  const cap = {
    deployment: "cloud",
    api_version: "1.0",
    instance_id: "inst_a",
    auth_status: "authenticated",
    authenticated: true,
    access_scope: "cloud_user",
    user: { id: "u1", name: "A", session_gen: 3 },
    features: {
      course_import: "ready",
      course_generate: "needs_model",
      code_execution: "disabled",
      local_worker: "disconnected",
    },
  };
  const key = buildSessionScopeKey(cap);
  assert.equal(key, JSON.stringify(["inst_a", "u1", 3, "cloud_user"]));
  assert.notEqual(
    buildSessionScopeKey({ ...cap, user: { ...cap.user, session_gen: 4 } }),
    key
  );
  assert.notEqual(buildSessionScopeKey({ ...cap, instance_id: "inst_b" }), key);
  assert.notEqual(buildSessionScopeKey({ ...cap, user: { ...cap.user, id: "u2" } }), key);
  assert.equal(buildSessionScopeKey({ ...cap, auth_status: "anonymous", authenticated: false, user: null }), null);
  assert.equal(cloudFeatureEnabled(cap, "course_import"), true);
  assert.equal(cloudFeatureEnabled(cap, "course_generate"), false);
  assert.equal(cloudFeatureEnabled(cap, "code_execution", ["ready"]), false);
});

test("云端模型设置不回显/不覆盖已保存密钥，换地址必须重填密钥", () => {
  assert.equal(cleanSecretDraft(""), undefined);
  assert.equal(cleanSecretDraft("   "), undefined);
  assert.equal(cleanSecretDraft("sk-****5678"), undefined);
  assert.equal(cleanSecretDraft(" sk-new-123 "), "sk-new-123");

  const payload = buildLlmSettingsPayload(
    { base_url: " https://api.example/v1 ", model: " model-a ", api_key: "" },
    {
      generation: { base_url: "", model: "", api_key: "sk-****5678" },
      chat: { base_url: "https://chat.example/v1", model: "chat-model", api_key: "sk-chat-new" },
      task: { base_url: "", model: "", api_key: "" },
    }
  );
  assert.equal(payload.llm.base_url, "https://api.example/v1");
  assert.equal(payload.llm.model, "model-a");
  assert.equal("api_key" in payload.llm, false);
  assert.equal("api_key" in payload.scenes.generation, false);
  assert.equal(payload.scenes.chat.api_key, "sk-chat-new");
  assert.equal("api_key" in payload.scenes.task, false);

  assert.equal(
    baseUrlChangeRequiresKey("https://api.example/v1", "sk-****5678", "https://new.example/v1", ""),
    true
  );
  assert.equal(
    baseUrlChangeRequiresKey("https://api.example/v1", "sk-****5678", "https://new.example/v1", "sk-new"),
    false
  );
  assert.equal(
    baseUrlChangeRequiresKey("https://api.example/v1", "sk-****5678", "https://api.example/v1/", ""),
    false
  );
  assert.equal(
    baseUrlChangeRequiresKey("https://api.example/v1", "", "https://new.example/v1", ""),
    false
  );
});

test("Web Service Worker 缓存名带构建标识、仅清理本应用前缀并直通私有路径", () => {
  const sw = readFileSync(new URL("../public/sw.js", import.meta.url), "utf8");
  assert.match(sw, /CACHE_PREFIX\s*=\s*"learnflow-web-"/);
  assert.match(sw, /__LF_WEB_BUILD__/);
  assert.match(sw, /name\.startsWith\(CACHE_PREFIX\)\s*&&\s*name !== CACHE_NAME/);
  for (const prefix of ["/api/", "/auth/", "/admin/", "/ws/"]) {
    assert.ok(sw.includes(JSON.stringify(prefix)), `缺少直通前缀 ${prefix}`);
  }
  assert.ok(sw.includes("isCacheableStatic"));
});

test("Vite 解析 HTML 之前选择入口和平台桥，只有 Web 注册 SW", (t) => {
  const template = readFileSync(new URL("../index.html", import.meta.url), "utf8");
  const { VITE_TARGET, VITE_BASE } = process.env;
  t.after(() => {
    for (const [key, value] of Object.entries({ VITE_TARGET, VITE_BASE })) {
      if (value === undefined) delete process.env[key];
      else process.env[key] = value;
    }
  });
  delete process.env.VITE_TARGET;
  for (const [mode, legacyBase, web] of [
    ["production", "", false], ["desktop", "", false],
    ["web", "", true], ["production", "/app/", true],
  ]) {
    process.env.VITE_BASE = legacyBase;
    const config = viteConfig({ mode, command: "build" });
    assert.equal(config.build.outDir, web ? "dist" : "../backend/app/static");
    assert.equal(routerBasenameForBase(config.base), web ? "/app" : undefined);
    const hook = config.plugins.find(p => p.name === "learnflow-entry-html").transformIndexHtml;
    assert.equal(hook.order, "pre");
    const entry = web ? "web.tsx" : "desktop.tsx";
    assert.ok(hook.handler(template).includes("/src/entries/" + entry));
    const source = readFileSync(new URL("../src/entries/" + entry, import.meta.url), "utf8");
    assert.equal(source.includes("registerCloudServiceWorker"), web);
    const bridge = readFileSync(config.resolve.alias["@platform-bridge"], "utf8");
    assert.equal(bridge.includes("@tauri-apps/"), !web);
  }
});
