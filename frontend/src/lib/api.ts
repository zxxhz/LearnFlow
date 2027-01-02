import { supportsLanToken } from "@platform-bridge";
// 统一 API 客户端：错误统一抛 Error(detail 中文消息)
import type {
  Anchor,
  Annotation,
  AnnotationColor,
  AnnotationCreated,
  CodeExecution,
  Course,
  CourseDetail,
  CourseGenerateResult,
  CourseListItem,
  CourseTaskResponse,
  DashboardSummary,
  RevisitEventOut,
  RevisitItemOut,
  RevisitPlanOut,
  RevisitSummaryOut,
  DocumentContent,
  DocumentMeta,
  Exercise,
  ExerciseAttempt,
  HighlightComparisonOut,
  SectionReviseRequest,
  SectionReviseResponse,
  ImportAnalysis,
  ImportSpec,
  KnowledgePoint,
  LLMConfig,
  LLMTestResult,
  Message,
  OutlineItem,
  Preferences,
  SceneLLMConfig,
  SceneName,
  SettingsData,
  InstallStatus,
  RuntimeComponentName,
  RuntimeStatus,
  UpdateCheckResult,
  MirrorsStatus,
  BackupItem,
  AccessInfo,
  AssistantContextType,
  AssistantSceneContext,
  AssistantSSEEvent,
  AssistantSessionInfo,
  Quiz,
  SearchHit,
  Bank,
  BankAiFillIn,
  BankAiFillOut,
  BankAiLinkIn,
  BankAiLinkOut,
  BankAnalysis,
  BankAttemptResult,
  BankChapterOption,
  BankCourse,
  BankLinkedCourseOption,
  BankExplainSSEEvent,
  BankExportData,
  BankHeatmapOut,
  BankKnowledgeReportOut,
  BankMarkIn,
  BankMarkOut,
  BankQuestionKnowledgePointOut,
  BankQuestionUpdateIn,
  BankQuestionUpdateOut,
  BankReplaceAnalyzeOut,
  BankRound,
  BankRoundMode,
  BankStats,
  BankWrongGroup,
  BankWrongQuestion,
  KnowledgePointTarget,
  InAppInstallSSEEvent,
  ParsedTextQuestionItem,
  PasteParseResponse,
  LearnerProfile,
  LearnerProfileUpdate,
  MindMapDetail,
  MindMapSummary,
  MindMapCreateInput,
  MindMapUpdateInput,
  MindMapGenerateInput,
  MindMapImportInput,
  MindMapAgentChatInput,
  MindMapAgentSSEEvent,
  MindMapNodeDetailSSEEvent,
  MindMapNodeQASSEEvent,
  SolveSSEEvent,
  TodayStudyHubOut,
  RelayConfig,
  RelayStatus,
  RelayTestResult,
  RelaySyncResult,
  RelayAiMode,
  RelayAiModeResult,
  PairingCodeResult,
  RelayDevice,
  RelayDeviceGrants,
  RelayDevicesResponse,
  RelayPairingStatus,
  SyncConflict,
  SyncRunResult,
  ServerSystemVersion,
  ServerLLMConfig,
  ServerLLMTestResult,
  UsageDailyOut,
} from "./types";
import { streamSSE, subscribeSSE } from "./sse";
import { isDesktopShell } from "@platform-bridge";
import { showToast } from "./toast";
import { getCachedJson, setCachedJson, cacheGeneration } from "./offlineCache";

const BASE = "/api";

/** 令牌失效（401）时广播：AuthGate 弹出重录入弹窗，用户粘贴新地址/令牌自救 */
export function notifyAuthExpired(): void {
  try {
    localStorage.removeItem("lf_access_token");
  } catch {
    /* ignore */
  }
  window.dispatchEvent(new CustomEvent("learnflow:auth-expired"));
}

export function getAccessToken(): string {
  if (!supportsLanToken) return "";
  if (typeof window === "undefined") return "";
  try {
    const fromStorage = localStorage.getItem("lf_access_token");
    if (fromStorage) return fromStorage;
    const params = new URLSearchParams(window.location.search);
    const token = params.get("token") || "";
    if (token) {
      localStorage.setItem("lf_access_token", token);
      // 清除 URL 中的 token 参数，防止长期留存在地址栏与历史记录中
      try {
        params.delete("token");
        const newSearch = params.toString();
        const newUrl = window.location.pathname + (newSearch ? `?${newSearch}` : "") + window.location.hash;
        window.history.replaceState(null, "", newUrl);
      } catch {
        /* ignore */
      }
    }
    return token;
  } catch {
    return "";
  }
}

/**
 * 跨端/跨浏览器通用文件保存器：
 * 1. 优先调用现代浏览器 / WebView2 原生「另存为」对话框（showSaveFilePicker），
 *    允许用户自主挑选目录（桌面、文档、U盘等）并确认文件名；
 * 2. 若用户在系统对话框点击取消，平滑中断，不报错、不抛异常；
 * 3. 若环境不支持或被安全策略限制，平滑降级至 <a> 标签触发系统默认下载，
 *    并通过全局 Toast 明确提示保存路径，且提供「打开下载目录」一键直达按钮。
 */
export async function saveBlobAs(
  blob: Blob,
  suggestedName: string
): Promise<{ ok: boolean; cancelled?: boolean; name: string }> {
  // 清洗 Windows 非法文件名字符（\ / : * ? " < > | 与控制符）：导图标题等未经
  // 服务端净化的来源含这些字符会让 showSaveFilePicker 抛 TypeError 静默降级
  const name =
    (suggestedName || "export").replace(/[\\/:*?"<>|\x00-\x1f]/g, "_").trim() || "export";
  const ext = name.includes(".") ? name.split(".").pop()?.toLowerCase() || "" : "";

  // 1. 原生「另存为」对话框（File System Access API）
  if (typeof window !== "undefined" && "showSaveFilePicker" in window) {
    try {
      // WebView2/Chromium 只接受裸 MIME 类型：后端 media_type 带 charset 时
      // blob.type 形如 "text/markdown;charset=utf-8"，原样作 accept 键会抛
      // TypeError（Invalid type）并静默降级，必须取分号前的 essence
      const mime =
        (blob.type || "").split(";")[0].trim() ||
        (ext === "md"
          ? "text/markdown"
          : ext === "html"
          ? "text/html"
          : ext === "json"
          ? "application/json"
          : "application/octet-stream");

      const types = ext
        ? [
            {
              description: `${ext.toUpperCase()} 文件`,
              accept: { [mime]: [`.${ext}`] },
            },
          ]
        : undefined;

      const handle = await (window as any).showSaveFilePicker({
        suggestedName: name,
        types,
      });

      const writable = await handle.createWritable();
      await writable.write(blob);
      await writable.close();

      const finalName = handle.name || name;
      showToast(`✅ 导出成功：已保存为「${finalName}」`);
      return { ok: true, name: finalName };
    } catch (err: any) {
      if (err.name === "AbortError") {
        // 用户主动在系统弹窗中点击“取消”，直接安静退出
        return { ok: false, cancelled: true, name };
      }
      console.warn("showSaveFilePicker 降级至 <a> 标签下载:", err);
    }
  }

  // 2. 降级方案：创建隐藏 <a> 标签触发系统默认下载
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  // v0.5.8 体检 P2：FileSaver.js 同款宽限——a.click() 对 blob URL 的消费在部分
  // 引擎/慢设备上是异步取流，立即 revoke 会让下载静默失败（0 字节）；延迟回收宁晚勿早
  setTimeout(() => URL.revokeObjectURL(url), 10_000);

  if (isDesktopShell()) {
    showToast(`✅ 导出成功：已保存至系统“下载”目录（${name}）`, {
      action: {
        label: "打开下载目录",
        onClick: () => {
          api.settings.openDownloadsDir().catch(() => {});
        },
      },
    });
  } else {
    showToast(`✅ 导出成功：已开始下载（${name}）`);
  }

  return { ok: true, name };
}

/** 触发下载后端导出的文件（Content-Disposition 命名），调用 saveBlobAs 允许用户选择路径 */
export async function downloadFile(path: string): Promise<void> {
  const token = getAccessToken();
  const headers: Record<string, string> = {};
  if (token) headers["x-access-token"] = token;
  const res = await fetch(BASE + path, { headers });
  if (!res.ok) {
    if (res.status === 401) {
      // 与 request() 同一自救口径：令牌失效时清缓存并广播，AuthGate 引导重录入
      notifyAuthExpired();
    }
    let detail = `下载失败（HTTP ${res.status}）`;
    try {
      const j = await res.json();
      if (j?.detail) detail = typeof j.detail === "string" ? j.detail : detail;
    } catch {
      /* 非 JSON 错误体 */
    }
    throw new Error(detail);
  }
  const dispo = res.headers.get("content-disposition") || "";
  const m = dispo.match(/filename\*=UTF-8''([^;]+)/);
  const plain = dispo.match(/filename="?([^";]+)"?/i);
  const name = m
    ? decodeURIComponent(m[1])
    : plain
    ? plain[1].trim()
    : "export";
  const blob = await res.blob();
  await saveBlobAs(blob, name);
}

/** 以与 request() 相同的令牌鉴权与 401 自救口径获取纯文本响应（如导出 HTML） */
async function requestText(path: string): Promise<string> {
  const token = getAccessToken();
  const headers: Record<string, string> = {};
  if (token) headers["x-access-token"] = token;
  const res = await fetch(BASE + path, { headers });
  if (!res.ok) {
    if (res.status === 401) notifyAuthExpired();
    let detail = `请求失败（HTTP ${res.status}）`;
    try {
      const j = await res.json();
      if (j?.detail) detail = typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
    } catch {
      /* 非 JSON 错误体 */
    }
    throw new ApiError(detail, res.status);
  }
  return res.text();
}

export class ApiError extends Error {
  constructor(
    message: string,
    public status: number,
    public data?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

function isHttpStatus(err: unknown, code: number): boolean {
  if (err instanceof ApiError) return err.status === code;
  return err instanceof Error && err.message.includes(String(code));
}

async function request<T>(path: string, opts: RequestInit = {}): Promise<T> {
  const isForm = typeof FormData !== "undefined" && opts.body instanceof FormData;
  const token = getAccessToken();
  const baseHeaders: Record<string, string> = {};
  if (!isForm) {
    baseHeaders["Content-Type"] = "application/json";
  }
  if (token) {
    baseHeaders["x-access-token"] = token;
  }
  const res = await fetch(BASE + path, {
    ...opts,
    headers: { ...baseHeaders, ...opts.headers },
  });
  if (!res.ok) {
    let detail = `请求失败（HTTP ${res.status}）`;
    let payload: unknown = undefined;
    try {
      const j = await res.json();
      payload = j;
      if (j?.detail) {
        detail =
          typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail);
      }
    } catch {
      /* ignore */
    }
    if (res.status === 401) {
      // 令牌失效（如局域网令牌被轮换）：清缓存并广播，AuthGate 引导用户粘贴新令牌
      notifyAuthExpired();
    }
    throw new ApiError(detail, res.status, payload);
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}

function jsonBody(body: unknown): RequestInit {
  return { body: JSON.stringify(body) };
}

function idempotencyHeaders(requestKey?: string): Record<string, string> {
  return requestKey ? { "Idempotency-Key": requestKey } : {};
}

/** 只读 GET 网络优先 + 断网 IndexedDB 回落（绝不吞掉 401/403/4xx 业务错误）。 */
async function requestWithOfflineCache<T>(path: string, cacheKey: string): Promise<T> {
  const started = cacheGeneration();
  function checkSession() {
    if (started !== cacheGeneration()) throw new DOMException("学习会话已切换", "AbortError");
  }
  try {
    const data = await request<T>(path);
    checkSession();
    void setCachedJson(cacheKey, data);
    return data;
  } catch (err) {
    if (err instanceof ApiError) throw err;
    const isNetworkErr =
      (typeof navigator !== "undefined" && !navigator.onLine) ||
      err instanceof TypeError;
    if (isNetworkErr) {
      checkSession();
      const cached = await getCachedJson<T>(cacheKey);
      checkSession();
      if (cached !== null) {
        if (typeof window !== "undefined") {
          window.dispatchEvent(new CustomEvent("learnflow:offline-hit", { detail: { path } }));
        }
        return cached;
      }
    }
    throw err;
  }
}

// ===== 云端自建中转 (Cloud Relay) API 调用 =====

export async function getRelayConfig(): Promise<RelayConfig> {
  return request<RelayConfig>("/relay/config");
}

export async function updateRelayConfig(config: Partial<RelayConfig>): Promise<RelayConfig> {
  const rawToken = config.token ?? (config as { server_token?: string }).server_token;
  const payload: Record<string, unknown> = { ...config };
  delete payload.token;
  delete payload.server_token;
  if (rawToken !== undefined && rawToken !== "") {
    payload.server_token = rawToken;
  }
  return request<RelayConfig>("/relay/config", {
    method: "POST",
    ...jsonBody(payload),
  });
}

export async function testRelayConnection(
  serverUrl: string,
  token?: string
): Promise<{ ok: boolean; message: string; latency_ms?: number }> {
  const payload: Record<string, unknown> = { server_url: serverUrl };
  const trimmedToken = token?.trim();
  if (trimmedToken) {
    payload.server_token = trimmedToken;
    payload.token = trimmedToken;
  }
  return request<{ ok: boolean; message: string; latency_ms?: number }>("/relay/test-connection", {
    method: "POST",
    ...jsonBody(payload),
  });
}

export async function triggerRelaySync(): Promise<RelaySyncResult> {
  return request<RelaySyncResult>("/relay/sync/now", {
    method: "POST",
  });
}

export async function getRelayStatus(): Promise<RelayStatus> {
  return request<RelayStatus>("/relay/status");
}

export async function getServerSystemVersion(): Promise<ServerSystemVersion> {
  return request<ServerSystemVersion>("/relay/system/version");
}

// ===== 批次 5：配对、设备授权、新同步协议与冲突处理 =====
// 云端 Web（账号侧）与桌面本机管理员（设备侧）共用冲突接口路径；
// 其余设备管理/配对接口按平台分别调用，均沿用现有 /api/relay 路由。

export async function createPairingCode(ttlSeconds = 600): Promise<PairingCodeResult> {
  return request<PairingCodeResult>("/relay/pairing/codes", {
    method: "POST",
    ...jsonBody({ ttl_seconds: ttlSeconds }),
  });
}

export async function listRelayDevices(): Promise<RelayDevicesResponse> {
  return request<RelayDevicesResponse>("/relay/devices");
}

export async function updateRelayDeviceGrants(
  deviceId: string,
  grants: Partial<RelayDeviceGrants>
): Promise<{ ok: boolean; device: RelayDevice; account?: { id: string; name: string } }> {
  return request<{ ok: boolean; device: RelayDevice; account?: { id: string; name: string } }>(
    `/relay/devices/${encodeURIComponent(deviceId)}/grants`,
    { method: "POST", ...jsonBody(grants) }
  );
}

export async function revokeRelayDevice(
  deviceId: string
): Promise<{ ok: boolean; device: RelayDevice; account?: { id: string; name: string } }> {
  return request<{ ok: boolean; device: RelayDevice; account?: { id: string; name: string } }>(
    `/relay/devices/${encodeURIComponent(deviceId)}/revoke`,
    { method: "POST" }
  );
}

export async function getRelayPairingStatus(): Promise<RelayPairingStatus> {
  return request<RelayPairingStatus>("/relay/pairing/status");
}

export async function claimRelayPairing(body: {
  pairing_code: string;
  server_url?: string;
  device_name?: string;
}): Promise<RelayConfig & { ok: boolean; pairing?: Record<string, unknown> }> {
  return request<RelayConfig & { ok: boolean; pairing?: Record<string, unknown> }>(
    "/relay/pairing/claim",
    { method: "POST", ...jsonBody(body) }
  );
}

export async function refreshRelayPairing(): Promise<
  RelayConfig & { refresh?: { ok?: boolean; paired?: boolean; code?: string; detail?: string } }
> {
  return request<
    RelayConfig & { refresh?: { ok?: boolean; paired?: boolean; code?: string; detail?: string } }
  >("/relay/pairing/refresh", { method: "POST" });
}

export async function unpairRelayDevice(): Promise<
  RelayConfig & { unpair?: { ok?: boolean; paired?: boolean; detail?: string } }
> {
  return request<RelayConfig & { unpair?: { ok?: boolean; paired?: boolean; detail?: string } }>(
    "/relay/pairing/unpair",
    { method: "POST" }
  );
}

export async function runRelaySync(
  action: "both",
  confirmAccountChange = false
): Promise<SyncRunResult> {
  const query = confirmAccountChange ? "?confirm_account_change=true" : "";
  const path = `/relay/sync/${action}`;
  return request<SyncRunResult>(`${path}${query}`, { method: "POST" });
}

export async function listSyncConflicts(includeResolved = false): Promise<{
  ok: boolean;
  conflicts: SyncConflict[];
}> {
  const query = includeResolved ? "?include_resolved=true" : "";
  return request<{ ok: boolean; conflicts: SyncConflict[] }>(`/relay/sync/conflicts${query}`);
}

export async function resolveSyncConflict(
  conflictId: string,
  choice: "local" | "remote" | "merged",
  payload?: Record<string, unknown>
): Promise<{ ok: boolean; conflict: SyncConflict & Record<string, unknown> }> {
  return request<{ ok: boolean; conflict: SyncConflict & Record<string, unknown> }>(
    `/relay/sync/conflicts/${encodeURIComponent(conflictId)}/resolve`,
    { method: "POST", ...jsonBody({ choice, ...(payload ? { payload } : {}) }) }
  );
}

export async function getRelayMe(): Promise<{ ok: boolean; user: RelayConfig["current_user"] }> {
  return request<{ ok: boolean; user: RelayConfig["current_user"] }>("/relay/me");
}

export async function exportRelayData(format: "zip" | "json" = "zip"): Promise<void> {
  await downloadFile(`/relay/export?format=${format}`);
}

export const api = {
  settings: {
    get: () => request<SettingsData>("/settings"),
    update: (body: {
      llm?: Partial<LLMConfig>;
      scenes?: Partial<Record<SceneName, Partial<SceneLLMConfig>>>;
      preferences?: Partial<Preferences>;
    }) => request<SettingsData>("/settings", { method: "PUT", ...jsonBody(body) }),
    testLlm: (draft?: { base_url?: string; api_key?: string; model?: string }) =>
      request<LLMTestResult>("/settings/llm/test", {
        method: "POST",
        ...(draft ? jsonBody(draft) : {}),
      }),
    openDataDir: () =>
      request<{ ok: boolean }>("/settings/open-data-dir", { method: "POST" }),
    openDownloadsDir: () =>
      request<{ ok: boolean; path?: string }>("/settings/open-downloads-dir", { method: "POST" }),
    ollamaModels: () => request<{ models: string[] }>("/llm/ollama/models"),
    mirrors: {
      getStatus: () => request<MirrorsStatus>("/settings/mirrors"),
      speedTest: () => request<MirrorsStatus>("/settings/mirrors/test", { method: "POST" }),
      select: (body: { mode: "auto" | "manual"; selected_id: string }) =>
        request<MirrorsStatus>("/settings/mirrors/select", { method: "POST", ...jsonBody(body) }),
      addCustom: (body: { name: string; prefix: string; desc?: string }) =>
        request<MirrorsStatus>("/settings/mirrors/custom", { method: "POST", ...jsonBody(body) }),
      updateCustom: (id: string, body: { name: string; prefix: string; desc?: string }) =>
        request<MirrorsStatus>(`/settings/mirrors/custom/${encodeURIComponent(id)}`, { method: "PUT", ...jsonBody(body) }),
      deleteCustom: (id: string) =>
        request<MirrorsStatus>(`/settings/mirrors/custom/${encodeURIComponent(id)}`, { method: "DELETE" }),
    },
  },
  math: {
    render: (body: { expressions: string; x_min?: number; x_max?: number }) =>
      request<{ svg: string }>("/math/render", { method: "POST", ...jsonBody(body) }),
    // 绘图失败后的一键 AI 自修：返回修正后的表达式与重绘 SVG
    fix: (body: { expressions: string; error: string; x_min?: number; x_max?: number }) =>
      request<{ expressions: string; svg: string }>("/math/fix", { method: "POST", ...jsonBody(body) }),
  },
  update: {
    version: () => request<{ version: string }>("/version"),
    check: (force = false) =>
      request<UpdateCheckResult>(`/update/check${force ? "?force=1" : ""}`, {
        method: "POST",
      }),
    inAppInstallSSE: (
      version: string,
      url: string | undefined,
      onEvent: (payload: InAppInstallSSEEvent) => void,
      signal?: AbortSignal
    ) => {
      const params = new URLSearchParams({ target_version: version });
      if (url) params.set("url", url);
      // 后端已改为 POST 且强制同源（本端点会下载并执行安装包，重副作用）
      return subscribeSSE(`/update/in-app-install?${params.toString()}`, onEvent, signal, {
        method: "POST",
      });
    },
  },
  runtime: {
    status: () => request<RuntimeStatus>("/runtime/status"),
    installStatus: () => request<InstallStatus>("/runtime/install/status"),
    install: (component: RuntimeComponentName) =>
      request<InstallStatus>("/runtime/install", {
        method: "POST",
        ...jsonBody({ component }),
      }),
  },
  courses: {
    create: (
      body: {
        topic: string;
        level?: string | null;
        scope?: string | null;
        chapter_count?: number | null;
      },
      requestKey?: string
    ) => request<{ course: Course; outline: OutlineItem[] }>("/courses", {
      method: "POST",
      headers: idempotencyHeaders(requestKey),
      ...jsonBody(body),
    }),
    createManual: (
      body: {
        title: string;
        topic?: string | null;
        level?: string | null;
        scope?: string | null;
        chapters: { title: string; markdown: string }[];
      },
      requestKey?: string
    ) => request<CourseDetail>("/courses/manual", {
      method: "POST",
      headers: idempotencyHeaders(requestKey),
      ...jsonBody(body),
    }),
    addDocument: (
      id: string,
      body: { title: string; markdown: string },
      requestKey?: string
    ) => request<DocumentMeta>(`/courses/${id}/documents`, {
      method: "POST",
      headers: idempotencyHeaders(requestKey),
      ...jsonBody(body),
    }),
    saveOutline: (id: string, outline: OutlineItem[], requestKey?: string) =>
      request<Course>(`/courses/${id}/outline`, {
        method: "PUT",
        headers: idempotencyHeaders(requestKey),
        ...jsonBody({ outline }),
      }),
    rename: (id: string, title: string) =>
      request<Course>(`/courses/${id}`, {
        method: "PATCH",
        ...jsonBody({ title }),
      }),
    generate: (
      id: string,
      options?: { auto_highlight?: boolean; confirm_retry?: boolean; confirm_interrupted?: boolean },
      requestKey?: string
    ) =>
      request<CourseGenerateResult>(`/courses/${id}/generate`, {
        method: "POST",
        headers: idempotencyHeaders(requestKey),
        ...(options ? jsonBody(options) : {}),
      }),
    task: (id: string) => request<CourseTaskResponse>(`/courses/${id}/task`),
    list: () => requestWithOfflineCache<CourseListItem[]>("/courses", "courses:list"),
    get: (id: string) => requestWithOfflineCache<CourseDetail>(`/courses/${id}`, `courses:${id}`),
    exportMd: (id: string) => downloadFile(`/courses/${id}/export.md`),
    exportHtml: (id: string) => downloadFile(`/courses/${id}/export.html`),
    exportNotesMd: (id: string) => downloadFile(`/courses/${id}/export-notes.md`),
    ask: (id: string, question: string, onDelta: (text: string) => void, onDone: (err?: string) => void) => {
      const ctrl = new AbortController();
      // 复用 streamSSE：自动附带 x-access-token（局域网令牌鉴权必需），并保证 onDone 仅回调一次
      let finished = false;
      const finish = (err?: string) => {
        if (finished) return;
        finished = true;
        onDone(err);
      };
      streamSSE<{ type: string; text?: string; detail?: string }>(
        `/courses/${id}/ask`,
        { question },
        (ev) => {
          if (ev.type === "delta") onDelta(ev.text ?? "");
          else if (ev.type === "error") finish(ev.detail);
          else if (ev.type === "done") finish();
        },
        ctrl.signal
      )
        .then(() => finish())
        .catch((e) => {
          if ((e as Error).name !== "AbortError") finish((e as Error).message);
        });
      return () => ctrl.abort();
    },
    update: (id: string, body: { auto_create_cards?: boolean }) =>
      request<Course>(`/courses/${id}`, { method: "PATCH", ...jsonBody(body) }),
    importAnalyze: (files: File[]) => {
      const fd = new FormData();
      files.forEach((f) => fd.append("files", f));
      return request<ImportAnalysis>("/courses/import/analyze", {
        method: "POST",
        body: fd,
      });
    },
    photoTranscribe: (images: File[], hint: string) => {
      const fd = new FormData();
      images.forEach((f) => fd.append("images", f));
      if (hint.trim()) fd.append("hint", hint.trim());
      return request<{ content: string }>("/courses/import/photo-transcribe", {
        method: "POST",
        body: fd,
      });
    },
    pdfTranscribe: (files: File[], hint: string) => {
      const fd = new FormData();
      files.forEach((f) => fd.append("files", f));
      if (hint.trim()) fd.append("hint", hint.trim());
      return request<{ content: string }>("/courses/import/pdf-transcribe", {
        method: "POST",
        body: fd,
      });
    },
    importConfirm: (importId: string, spec: ImportSpec, requestKey?: string) =>
      request<Course>("/courses/import", {
        method: "POST",
        headers: idempotencyHeaders(requestKey),
        ...jsonBody({ import_id: importId, spec }),
      }),
    delete: (id: string) =>
      request<void>(`/courses/${id}`, { method: "DELETE" }),
  },
  documents: {
    getContent: (id: string) =>
      requestWithOfflineCache<DocumentContent>(`/documents/${id}/content`, `doc:${id}`),
    updateContent: (
      id: string,
      body: { markdown: string; base_revision: number },
      requestKey?: string
    ) => request<DocumentContent>(`/documents/${id}/content`, {
      method: "PUT",
      headers: idempotencyHeaders(requestKey),
      ...jsonBody(body),
    }),
    regenerate: (
      id: string,
      instruction?: string,
      auto_highlight?: boolean,
      options?: {
        confirm_retry?: boolean;
        confirm_interrupted?: boolean;
        requestKey?: string;
      }
    ) =>
      request<{ ok: boolean; task_id?: string; status?: string }>(`/documents/${id}/regenerate`, {
        method: "POST",
        headers: idempotencyHeaders(options?.requestKey),
        ...jsonBody({
          instruction: instruction ?? null,
          ...(auto_highlight !== undefined ? { auto_highlight } : {}),
          ...(options?.confirm_retry ? { confirm_retry: true } : {}),
          ...(options?.confirm_interrupted ? { confirm_interrupted: true } : {}),
        }),
      }),
    executions: (id: string) =>
      request<CodeExecution[]>(`/documents/${id}/executions`),
    compareHighlights: (id: string) =>
      request<HighlightComparisonOut>(`/documents/${id}/compare-highlights`),
    reviseSection: (documentId: string, sectionId: string, body: SectionReviseRequest) =>
      request<SectionReviseResponse>(`/documents/${documentId}/sections/${sectionId}/revise`, {
        method: "POST",
        ...jsonBody(body),
      }),
  },
  executions: {
    run: (body: { document_id: string; section_id: string; language: string; code: string }) =>
      request<CodeExecution>("/executions", { method: "POST", ...jsonBody(body) }),
  },
  exercises: {
    generate: (body: { knowledge_point_id: string; language: string; count?: number }) =>
      request<Exercise[]>("/exercises/generate", { method: "POST", ...jsonBody(body) }),
    list: (documentId: string) =>
      request<Exercise[]>(`/exercises?document_id=${documentId}`),
    wrongbook: () => requestWithOfflineCache<Exercise[]>("/exercises/wrongbook", "exercises:wrongbook"),
    submit: (
      id: string,
      content: string,
      is_doubtful?: boolean,
      revisit?: { used_hint?: boolean; used_answer?: boolean; used_history?: boolean; revisit_mode?: boolean }
    ) =>
      request<ExerciseAttempt>(`/exercises/${id}/submit`, {
        method: "POST",
        ...jsonBody({
          content,
          is_doubtful: is_doubtful ?? false,
          used_hint: revisit?.used_hint ?? false,
          used_answer: revisit?.used_answer ?? false,
          used_history: revisit?.used_history ?? false,
          revisit_mode: revisit?.revisit_mode ?? false,
        }),
      }),
    toggleHardBone: (id: string) =>
      request<{ ok: boolean; is_hard_bone: boolean }>(`/exercises/${id}/hard-bone`, { method: "POST" }),
    generateBridge: (id: string) =>
      request<Exercise[]>(`/exercises/${id}/bridge`, { method: "POST" }),
    remove: (id: string) => request<{ ok: boolean }>(`/exercises/${id}`, { method: "DELETE" }),
  },
  revisit: {
    assist: (id: string, kind: "hint" | "answer" | "favorite") =>
      request<{ ok: boolean; in_pool?: boolean; status?: string; next_date?: string }>(`/revisit/exercises/${id}/assist`, {
        method: "POST",
        ...jsonBody({ kind }),
      }),
    add: (id: string) =>
      request<{ ok: boolean; status: string; next_date: string }>(`/revisit/exercises/${id}/add`, { method: "POST" }),
    skip: (id: string) =>
      request<{ ok: boolean; skipped_date: string }>(`/revisit/exercises/${id}/skip`, { method: "POST" }),
    history: (id: string) =>
      request<{ items: RevisitEventOut[]; plan: RevisitPlanOut | null }>(`/revisit/exercises/${id}/history`),
    summary: () => request<RevisitSummaryOut>("/revisit/summary"),
    today: (limit?: number) =>
      request<{ items: RevisitItemOut[]; due_total: number; daily_limit: number; remaining: number }>(
        `/revisit/today${limit ? `?limit=${limit}` : ""}`
      ),
  },
  quizzes: {
    generate: (body: { document_id: string; kp_ids: string[]; language: string; per_kp?: number }) =>
      request<Quiz>("/quizzes/generate", { method: "POST", ...jsonBody(body) }),
    list: (documentId: string) => request<Quiz[]>(`/quizzes?document_id=${documentId}`),
    remove: (id: string) => request<{ ok: boolean }>(`/quizzes/${id}`, { method: "DELETE" }),
  },
  search: (q: string) => request<{ query: string; results: SearchHit[] }>(`/search?q=${encodeURIComponent(q)}`),
  banks: {
    analyze: (file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      return request<BankAnalysis>("/banks/import/analyze", { method: "POST", body: fd });
    },
    import: (file: File, name?: string, documentId?: string, bankCourseId?: string) => {
      const fd = new FormData();
      fd.append("file", file);
      if (name) fd.append("name", name);
      if (documentId) fd.append("document_id", documentId);
      if (bankCourseId) fd.append("bank_course_id", bankCourseId);
      return request<Bank>("/banks/import", { method: "POST", body: fd });
    },
    importBundles: (
      file: File,
      documentId?: string,
      bankCourseId?: string,
      newCourseName?: string,
    ) => {
      const fd = new FormData();
      fd.append("file", file);
      if (documentId) fd.append("document_id", documentId);
      if (bankCourseId) fd.append("bank_course_id", bankCourseId);
      if (newCourseName) fd.append("new_course_name", newCourseName);
      return request<{ ok: boolean; banks: Bank[]; skipped_total: number; bank_course_id?: string }>(
        "/banks/import-bundles",
        {
          method: "POST",
          body: fd,
        },
      );
    },
    courseOptions: () => request<BankLinkedCourseOption[]>("/banks/course-options"),
    listCourses: (linkedCourseId?: string) => {
      const path =
        linkedCourseId !== undefined
          ? `/banks/courses?linked_course_id=${encodeURIComponent(linkedCourseId)}`
          : "/banks/courses";
      return requestWithOfflineCache<BankCourse[]>(path, `banks:courses:${linkedCourseId ?? "all"}`);
    },
    getCourse: (courseId: string) =>
      requestWithOfflineCache<BankCourse>(
        `/banks/courses/${encodeURIComponent(courseId)}`,
        `banks:course:${courseId}`
      ),
    create: (body: { name: string; bank_course_id?: string }) =>
      request<Bank>("/banks", {
        method: "POST",
        ...jsonBody(body),
      }),
    createCourse: (body: { name: string; description?: string; linked_course_id?: string }) =>
      request<BankCourse>("/banks/courses", {
        method: "POST",
        ...jsonBody(body),
      }),
    updateCourse: (
      courseId: string,
      body: { name?: string; description?: string; linked_course_id?: string },
    ) =>
      request<BankCourse>(`/banks/courses/${encodeURIComponent(courseId)}`, {
        method: "PATCH",
        ...jsonBody(body),
      }),
    deleteCourse: (courseId: string, deleteBanks = false) =>
      request<{ ok: boolean }>(
        `/banks/courses/${encodeURIComponent(courseId)}?delete_banks=${deleteBanks ? "true" : "false"}`,
        { method: "DELETE" },
      ),
    reorderCourse: (courseId: string, bankIds: string[]) =>
      request<BankCourse>(`/banks/courses/${encodeURIComponent(courseId)}/reorder`, {
        method: "PUT",
        ...jsonBody({ bank_ids: bankIds }),
      }),
    courseStats: (courseId: string) =>
      request<BankStats>(`/banks/courses/${encodeURIComponent(courseId)}/stats`),
    courseRound: (
      courseId: string,
      mode: BankRoundMode,
      size: number,
      bankIds?: string[],
    ) =>
      request<BankRound>(`/banks/courses/${encodeURIComponent(courseId)}/round`, {
        method: "POST",
        ...jsonBody({ mode, size, ...(bankIds && bankIds.length > 0 ? { bank_ids: bankIds } : {}) }),
      }),
    courseWrong: (courseId: string, group?: BankWrongGroup) =>
      request<BankWrongQuestion[]>(
        `/banks/courses/${encodeURIComponent(courseId)}/wrong${group ? `?group=${encodeURIComponent(group)}` : ""}`,
      ),
    courseQuestionImages: (courseId: string, questionIds: string[]) =>
      request<{ images: Record<string, string[]> }>(
        `/banks/courses/${encodeURIComponent(courseId)}/question-images`,
        {
          method: "POST",
          ...jsonBody({ question_ids: questionIds }),
        },
      ),
    chapterOptions: () => request<BankChapterOption[]>("/banks/chapter-options"),
    pasteParse: (text: string) =>
      request<PasteParseResponse>("/banks/paste-parse", { method: "POST", ...jsonBody({ text }) }),
    pasteImport: (
      name: string,
      questions: ParsedTextQuestionItem[],
      documentId?: string,
      bankCourseId?: string,
    ) =>
      request<Bank>("/banks/paste-import", {
        method: "POST",
        ...jsonBody({
          name,
          questions,
          ...(documentId ? { document_id: documentId } : {}),
          ...(bankCourseId ? { bank_course_id: bankCourseId } : {}),
        }),
      }),
    addQuestions: (bankId: string, questions: ParsedTextQuestionItem[]) =>
      request<{ ok: boolean; added: number; question_count: number }>(
        `/banks/${bankId}/questions`,
        { method: "POST", ...jsonBody({ questions }) },
      ),
    importFileToBank: (bankId: string, file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      return request<{ ok: boolean; added: number; question_count: number }>(
        `/banks/${bankId}/import-file`,
        { method: "POST", body: fd },
      );
    },
    /** 题干配图上传压缩：最多 5 张、单张 ≤ 5MB，返回 1600px 内 JPEG data URL 数组 */
    compressImages: (files: File[]) => {
      const fd = new FormData();
      files.forEach((f) => fd.append("files", f));
      return request<{ images: string[] }>("/banks/images/compress", { method: "POST", body: fd });
    },
    replaceAnalyze: (bankId: string, file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      return request<BankReplaceAnalyzeOut>(`/banks/${bankId}/replace-analyze`, {
        method: "POST",
        body: fd,
      });
    },
    replace: (bankId: string, file: File) => {
      const fd = new FormData();
      fd.append("file", file);
      return request<Bank>(`/banks/${bankId}/replace`, {
        method: "POST",
        body: fd,
      });
    },
    list: (
      documentIdOrParams?: string | { document_id?: string; bank_course_id?: string },
      bankCourseId?: string
    ) => {
      const sp = new URLSearchParams();
      if (documentIdOrParams && typeof documentIdOrParams === "object") {
        if (documentIdOrParams.document_id) sp.set("document_id", documentIdOrParams.document_id);
        if (documentIdOrParams.bank_course_id !== undefined) {
          sp.set("bank_course_id", documentIdOrParams.bank_course_id);
        }
      } else {
        if (documentIdOrParams) sp.set("document_id", documentIdOrParams);
        if (bankCourseId !== undefined) sp.set("bank_course_id", bankCourseId);
      }
      const qs = sp.toString();
      const path = qs ? `/banks?${qs}` : "/banks";
      return requestWithOfflineCache<Bank[]>(path, `banks:list:${qs || "all"}`);
    },
    stats: (id: string) => request<BankStats>(`/banks/${id}/stats`),
    questionImages: (id: string, questionIds: string[]) =>
      request<{ images: Record<string, string[]> }>(`/banks/${encodeURIComponent(id)}/question-images`, {
        method: "POST",
        ...jsonBody({ question_ids: questionIds }),
      }),
    round: (id: string, mode: BankRoundMode, size: number) =>
      request<BankRound>(`/banks/${id}/round`, {
        method: "POST",
        ...jsonBody({ mode, size }),
      }),
    attempt: (
      questionId: string,
      content: string[],
      isDoubtful?: boolean,
      attemptId?: string,
      selfPassed?: boolean,
    ) =>
      request<BankAttemptResult>("/banks/attempts", {
        method: "POST",
        ...jsonBody({
          question_id: questionId,
          content,
          is_doubtful: isDoubtful ?? false,
          ...(attemptId ? { attempt_id: attemptId } : {}),
          ...(selfPassed !== undefined ? { self_passed: selfPassed } : {}),
        }),
      }),
    getAttempt: (attemptId: string, questionId?: string) =>
      request<BankAttemptResult>(
        `/banks/attempts/${encodeURIComponent(attemptId)}${
          questionId ? `?question_id=${encodeURIComponent(questionId)}` : ""
        }`,
      ),
    revokeAttempt: (attemptId: string) =>
      request<{ ok: boolean; question_id: string }>(`/banks/attempts/${attemptId}/revoke`, {
        method: "POST",
      }),
    wrong: (id: string, group?: BankWrongGroup) =>
      request<BankWrongQuestion[]>(
        `/banks/${id}/wrong${group ? `?group=${encodeURIComponent(group)}` : ""}`,
      ),
    markQuestion: (questionId: string, body: BankMarkIn) =>
      request<BankMarkOut>(`/banks/questions/${questionId}/mark`, {
        method: "PATCH",
        ...jsonBody(body),
      }),
    /** 所有可关联知识点目标（供错题手动关联 / 编辑题目下拉） */
    knowledgeTargets: (scope: { bank_course_id: string } | { question_id: string }) =>
      request<KnowledgePointTarget[]>(`/banks/knowledge-point-targets?${new URLSearchParams(scope)}`),
    /** 关联/解除关联知识点：传空串表示解除关联 */
    setKnowledgePoint: (questionId: string, knowledgePointId: string) =>
      request<BankQuestionKnowledgePointOut>(`/banks/questions/${questionId}/knowledge-point`, {
        method: "PATCH",
        ...jsonBody({ knowledge_point_id: knowledgePointId }),
      }),
    /** 本题库按已关联知识点聚合的薄弱报告 */
    knowledgeReport: (bankId: string) =>
      request<BankKnowledgeReportOut>(`/banks/${bankId}/knowledge-report`),
    /** AI 自动关联知识点（scope 缺省作用于未关联错题） */
    aiLinkKnowledgePoints: (bankId: string, body: BankAiLinkIn = {}) =>
      request<BankAiLinkOut>(`/banks/${bankId}/ai-link-knowledge-points`, {
        method: "POST",
        ...jsonBody(body),
      }),
    aiFill: (id: string, body: BankAiFillIn = {}) =>
      request<BankAiFillOut>(`/banks/${id}/ai-fill`, {
        method: "POST",
        ...jsonBody(body),
      }),
    /** 导出 JSON 结构化数据（供打印视图渲染，不触发下载） */
    getExportData: (id: string) => request<BankExportData>(`/banks/${id}/export?format=json`),
    /** 下载题库 JSON 文件（Content-Disposition 命名，带令牌鉴权） */
    exportJson: (id: string) => downloadFile(`/banks/${id}/export?format=json`),
    /** 下载独立可打印 HTML 文件 */
    exportHtml: (id: string) => downloadFile(`/banks/${id}/export?format=html`),
    /** 获取独立可打印 HTML 文本（带令牌鉴权） */
    fetchExportHtml: (id: string) => requestText(`/banks/${id}/export?format=html`),
    rename: (id: string, name: string) =>
      request<Bank>(`/banks/${id}`, {
        method: "PATCH",
        ...jsonBody({ name }),
      }),
    update: (
      id: string,
      body: {
        name?: string;
        ai_prompt?: string;
        document_id?: string;
        bank_course_id?: string;
        chapter_order?: number;
        sort_order?: number;
      },
    ) =>
      request<Bank>(`/banks/${id}`, {
        method: "PATCH",
        ...jsonBody(body),
      }),
    reorder: (body: {
      items: { kind: "course" | "bank"; id: string }[];
      course_chapters?: Record<string, string[]>;
    }) =>
      request<{ ok: boolean }>("/banks/reorder", {
        method: "PUT",
        ...jsonBody(body),
      }),
    updateQuestion: (questionId: string, body: BankQuestionUpdateIn) =>
      request<BankQuestionUpdateOut>(`/banks/questions/${questionId}`, {
        method: "PATCH",
        ...jsonBody(body),
      }),
    getDefaultPrompt: () => request<{ default_prompt: string }>("/banks/default-prompt"),
    polishPrompt: (prompt: string, bank_name?: string) =>
      request<{ polished_prompt: string }>("/banks/polish-prompt", {
        method: "POST",
        ...jsonBody({ prompt, bank_name }),
      }),
    explainSSE: (
      questionId: string,
      picked: string[],
      onEvent: (payload: BankExplainSSEEvent) => void,
      signal?: AbortSignal
    ) => streamSSE<BankExplainSSEEvent>(`/banks/questions/${questionId}/ai-explain`, { picked }, onEvent, signal),
    remove: (id: string) => request<{ ok: boolean }>(`/banks/${id}`, { method: "DELETE" }),
  },
  study: {
    ping: (seconds: number) => request<{ ok: boolean }>("/study/ping", { method: "POST", ...jsonBody({ seconds }) }),
    today: () => request<TodayStudyHubOut>("/study/today"),
  },
  system: {
    accessInfo: () => request<AccessInfo>("/system/access-info"),
    setLanAccess: (enabled: boolean) =>
      request<AccessInfo>(`/system/lan-access?enabled=${enabled}`, { method: "POST" }),
    rotateToken: () => request<AccessInfo>("/system/access-token/rotate", { method: "POST" }),
    backup: () =>
      request<{ name: string; size: number }>("/system/backup", { method: "POST" }),
    backups: () => request<BackupItem[]>("/system/backups"),
    restore: (name: string) =>
      request<{ ok: boolean; message: string }>(`/system/backups/${name}/restore`, { method: "POST" }),
    deleteBackup: (name: string) => request<{ ok: boolean }>(`/system/backups/${name}`, { method: "DELETE" }),
    openUrl: (url: string) =>
      request<{ ok: boolean }>("/system/open-url", { method: "POST", ...jsonBody({ url }) }),
  },
  annotations: {
    listForDoc: (docId: string) =>
      request<Annotation[]>(`/documents/${docId}/annotations`),
    create: (
      docId: string,
      body: Anchor & { color: AnnotationColor; note?: string | null },
      requestKey?: string
    ) =>
      request<AnnotationCreated>(`/documents/${docId}/annotations`, {
        method: "POST",
        headers: idempotencyHeaders(requestKey),
        ...jsonBody(body),
      }),
    update: (
      id: string,
      body: {
        color?: AnnotationColor;
        note?: string | null;
        status?: string;
        anchor?: Anchor;
      },
      requestKey?: string
    ) => request<Annotation>(`/annotations/${id}`, {
      method: "PATCH",
      headers: idempotencyHeaders(requestKey),
      ...jsonBody(body),
    }),
    remove: (id: string, requestKey?: string) =>
      request<void>(`/annotations/${id}`, {
        method: "DELETE",
        headers: idempotencyHeaders(requestKey),
      }),
    conversation: (id: string) =>
      request<{ conversation_id: string }>(`/annotations/${id}/conversation`),
  },
  conversations: {
    messages: (id: string) =>
      request<Message[]>(`/conversations/${id}/messages`),
  },
  assistant: {
    session: (body: { context_type: AssistantContextType; context_id: string }) =>
      request<AssistantSessionInfo>("/assistant/session", { method: "POST", ...jsonBody(body) }),
    messages: (id: string) =>
      request<Message[]>(`/conversations/${id}/messages`),
    streamSSE: (
      conversationId: string,
      body: { content: string; scene?: AssistantSceneContext },
      onEvent: (ev: AssistantSSEEvent) => void,
      signal?: AbortSignal
    ) =>
      streamSSE<AssistantSSEEvent>(
        `/conversations/${conversationId}/messages/stream`,
        body,
        onEvent,
        signal
      ),
    /** 清空助教会话全部消息 */
    clearMessages: (conversationId: string) =>
      request<{ ok: boolean; deleted?: number }>(`/conversations/${conversationId}/messages`, {
        method: "DELETE",
      }),
    /** 落学员对敏感工具的授权决定（remember 仅 run_sandbox_code 生效） */
    confirmTool: (
      conversationId: string,
      body: { approve: boolean; remember?: boolean; confirm_seq: number }
    ) =>
      request<{ ok: boolean }>(`/conversations/${conversationId}/tool-confirm`, {
        method: "POST",
        ...jsonBody(body),
      }),
  },
  knowledgePoints: {
    forDoc: (docId: string) =>
      request<KnowledgePoint[]>(`/documents/${docId}/knowledge-points`),
  },
  dashboard: {
    summary: () => request<DashboardSummary>("/dashboard/summary"),
    bankHeatmap: (weeks = 32) =>
      request<BankHeatmapOut>(`/dashboard/bank-heatmap?weeks=${weeks}`),
    usageDaily: (days = 30) =>
      request<UsageDailyOut>(`/dashboard/usage-daily?days=${days}`),
  },
  solve: {
    photoSSE: (
      images: File[],
      hint: string,
      onEvent: (ev: SolveSSEEvent) => void,
      signal?: AbortSignal
    ) => {
      const fd = new FormData();
      images.forEach((f) => fd.append("images", f));
      if (hint.trim()) fd.append("hint", hint.trim());
      return streamSSE<SolveSSEEvent>("/solve/photo", fd, onEvent, signal);
    },
  },
  profile: {
    get: () => request<LearnerProfile>("/study/profile"),
    update: (data: LearnerProfileUpdate) =>
      request<LearnerProfile>("/study/profile", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(data),
      }),
    deleteMisconception: (id: string) =>
      request<{ ok: boolean }>(`/study/profile/misconceptions/${id}`, {
        method: "DELETE",
      }),
    reset: () =>
      request<LearnerProfile>("/study/profile/reset", {
        method: "POST",
      }),
  },
  mindmaps: {
    list: () => request<MindMapSummary[]>("/mindmaps"),
    get: (id: string) => request<MindMapDetail>(`/mindmaps/${id}`),
    create: (body: MindMapCreateInput) =>
      request<MindMapDetail>("/mindmaps", { method: "POST", ...jsonBody(body) }),
    update: (id: string, body: MindMapUpdateInput) =>
      request<MindMapDetail>(`/mindmaps/${id}`, { method: "PUT", ...jsonBody(body) }),
    delete: (id: string) =>
      request<{ ok: boolean }>(`/mindmaps/${id}`, { method: "DELETE" }),
    import: (body: MindMapImportInput) =>
      request<MindMapDetail>("/mindmaps/import", { method: "POST", ...jsonBody(body) }),
    generate: (body: MindMapGenerateInput) =>
      request<MindMapDetail>("/mindmaps/generate", { method: "POST", ...jsonBody(body) }),
    exportMarkdown: (id: string) =>
      request<{ title: string; markdown: string }>(`/mindmaps/${id}/export`),
    agentSSE: (
      id: string,
      body: MindMapAgentChatInput,
      onEvent: (ev: MindMapAgentSSEEvent) => void,
      signal?: AbortSignal
    ) => streamSSE<MindMapAgentSSEEvent>(`/mindmaps/${id}/agent`, body, onEvent, signal),
    confirmAgentTool: (
      id: string,
      body: { approve: boolean; confirm_seq: number }
    ) =>
      request<{ ok: boolean }>(`/mindmaps/${id}/agent/confirm`, {
        method: "POST",
        ...jsonBody(body),
      }),
    nodeDetailSSE: (
      id: string,
      nodeId: string,
      body: { instruction?: string },
      onEvent: (ev: MindMapNodeDetailSSEEvent) => void,
      signal?: AbortSignal
    ) => streamSSE<MindMapNodeDetailSSEEvent>(`/mindmaps/${id}/nodes/${nodeId}/detail`, body, onEvent, signal),
    nodeQASSE: (
      id: string,
      nodeId: string,
      body: { question: string; history?: Array<{ role: "user" | "assistant"; content: string }> },
      onEvent: (ev: MindMapNodeQASSEEvent) => void,
      signal?: AbortSignal
    ) => streamSSE<MindMapNodeQASSEEvent>(`/mindmaps/${id}/nodes/${nodeId}/qa`, body, onEvent, signal),
  },
  relay: {
    getConfig: getRelayConfig,
    updateConfig: updateRelayConfig,
    testConnection: testRelayConnection,
    triggerSync: triggerRelaySync,
    getStatus: getRelayStatus,
    getServerVersion: getServerSystemVersion,
    createPairingCode,
    listDevices: listRelayDevices,
    updateDeviceGrants: updateRelayDeviceGrants,
    revokeDevice: revokeRelayDevice,
    getPairingStatus: getRelayPairingStatus,
    claimPairing: claimRelayPairing,
    refreshPairing: refreshRelayPairing,
    unpairDevice: unpairRelayDevice,
    runSync: runRelaySync,
    listConflicts: listSyncConflicts,
    resolveConflict: resolveSyncConflict,
  },
};


