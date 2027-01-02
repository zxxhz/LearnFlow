// 设置页：LLM 配置（OpenAI 兼容）+ 学习偏好 + 数据目录（PRD §5.7）
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api,
  exportRelayData,
  getRelayPairingStatus,
  getServerSystemVersion,
  updateRelayConfig,
} from "../../lib/api";
import type {
  AnnotationColor,
  AdhdMode,
  LLMConfig,
  Preferences,
  ReasoningEffort,
  RelayAiMode,
  SceneLLMConfig,
  SceneName,
  SettingsData,
} from "../../lib/types";
import DataSafetySection from "./DataSafetySection";
import CloudPairingCard from "./CloudPairingCard";
import DesktopRelayPairingCard from "./DesktopRelayPairingCard";
import ServerUpdateCard from "./ServerUpdateCard";
import { Button, ConfirmDialog, Input, Select, Spinner } from "../../components/ui";
import { clearAllUserBrowserStorage } from "../../lib/userStorage";
import { HL_COLOR_KEYS, HL_DEFAULTS, HL_LABELS } from "../reader/colors";
import RuntimeEnvSection from "./RuntimeEnvSection";
import DownloadMirrorsSection from "./DownloadMirrorsSection";
import { FontSizeControl } from "../../components/FontSizeControl";
import { LearnerProfileSection } from "./LearnerProfileSection";
import { showToast } from "../../lib/toast";
import { useCapabilities, useIsCloud } from "../../platform/CapabilitiesContext";
import { usePlatform } from "../../platform/PlatformContext";
import {
  baseUrlChangeRequiresKey,
  buildLlmSettingsPayload,
} from "../../lib/cloudSettings";


const PROVIDER_PRESETS: { label: string; base_url: string; model: string }[] = [
  { label: "智谱 GLM", base_url: "https://open.bigmodel.cn/api/paas/v4", model: "glm-4-flash" },
  { label: "DeepSeek", base_url: "https://api.deepseek.com/v1", model: "deepseek-chat" },
  { label: "OpenAI", base_url: "https://api.openai.com/v1", model: "gpt-4o-mini" },
  { label: "Moonshot", base_url: "https://api.moonshot.cn/v1", model: "moonshot-v1-8k" },
  { label: "Ollama 本地", base_url: "http://localhost:11434/v1", model: "qwen2.5:7b" },
];

const SCENE_META: { name: SceneName; label: string; hint: string }[] = [
  { name: "generation", label: "生成模型", hint: "章节生成、导入知识点提取——建议用便宜量大的模型" },
  { name: "chat", label: "答疑模型", hint: "划线提问对话——建议用响应快的模型" },
  { name: "task", label: "后台轻模型", hint: "画像演进等静默后台任务——留空自动用主模型，可指定轻量快速模型省 Token" },
  { name: "vision", label: "视觉模型", hint: "拍照解题、扫描 PDF 与图片转写——留空自动回落生成/答疑或主模型" },
];

const REASONING_EFFORT_OPTIONS: { value: ReasoningEffort; label: string }[] = [
  { value: "", label: "默认（不指定）" },
  { value: "low", label: "低（low）" },
  { value: "medium", label: "中（medium）" },
  { value: "high", label: "高（high）" },
];

const SCENE_REASONING_EFFORT_OPTIONS: { value: ReasoningEffort; label: string }[] = [
  { value: "", label: "继承主配置" },
  { value: "low", label: "低（low）" },
  { value: "medium", label: "中（medium）" },
  { value: "high", label: "高（high）" },
];

const AI_LOCATION_OPTIONS: { mode: RelayAiMode; label: string }[] = [
  { mode: "local", label: "桌面端（默认）" },
  { mode: "cloud", label: "服务端" },
];

const EMPTY_SCENE: SceneLLMConfig = { base_url: "", api_key: "", model: "", reasoning_effort: "" };

export default function SettingsPage() {
  const queryClient = useQueryClient();
  const isCloud = useIsCloud();
  const platform = usePlatform();
  const capabilities = useCapabilities();
  const localAdmin = !isCloud && capabilities?.access_scope === "local_admin";
  const { data: settings, isLoading } = useQuery({ queryKey: ["settings"], queryFn: api.settings.get });

  const [llm, setLlm] = useState<LLMConfig>({ base_url: "", api_key: "", model: "", reasoning_effort: "" });
  const emptyScenes = () =>
    Object.fromEntries(SCENE_META.map(({ name }) => [name, { ...EMPTY_SCENE }])) as Record<SceneName, SceneLLMConfig>;
  const [scenes, setScenes] = useState<Record<SceneName, SceneLLMConfig>>(emptyScenes());
  const [prefs, setPrefs] = useState<Preferences>({
    chapter_length: 3000,
    exercises_per_kp: 3,
    highlight_colors: {},
    auto_highlight: false,
    adhd_mode: "off",
  });
  const [chapterLengthDraft, setChapterLengthDraft] = useState("3000");
  const [exercisesPerKpDraft, setExercisesPerKpDraft] = useState("3");

  const clampChapterLength = (raw: string): number => {
    const n = Number(raw);
    if (!Number.isFinite(n) || n <= 0) return 500;
    return Math.min(20000, Math.max(500, Math.round(n)));
  };
  const clampExercisesPerKp = (raw: string): number => {
    const n = Number(raw);
    if (!Number.isFinite(n) || n <= 0) return 1;
    return Math.min(4, Math.max(1, Math.round(n)));
  };

  const [ollamaModels, setOllamaModels] = useState<string[] | null>(null);
  const [saveMsg, setSaveMsg] = useState("");
  const [sceneOpen, setSceneOpen] = useState(false); // 场景模型默认折叠
  const [advancedOpen, setAdvancedOpen] = useState(false); // 高级同步/镜像设置默认折叠

  const llmConfigured = Boolean(
    settings?.llm?.base_url?.trim() &&
      settings?.llm?.model?.trim() &&
      (settings?.llm?.api_key?.trim() ||
        /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?(\/|$)/i.test(settings.llm.base_url.trim()))
  );

  useEffect(() => {
    if (settings) {
      setLlm({
        ...settings.llm,
        api_key: "", // key 留空 = 不修改
        reasoning_effort: settings.llm.reasoning_effort ?? "",
      });
      setScenes(
        Object.fromEntries(
          SCENE_META.map(({ name }) => [
            name,
            { ...EMPTY_SCENE, ...settings.scenes?.[name], api_key: "" },
          ]),
        ) as Record<SceneName, SceneLLMConfig>,
      );
      const nextPrefs = { auto_highlight: false, ...settings.preferences };
      setPrefs(nextPrefs);
      setChapterLengthDraft(String(nextPrefs.chapter_length ?? 3000));
      setExercisesPerKpDraft(String(nextPrefs.exercises_per_kp ?? 3));
    }
  }, [settings]);

  const saveLlm = useMutation({
    mutationFn: () => {
      if (
        baseUrlChangeRequiresKey(
          settings?.llm?.base_url,
          settings?.llm?.api_key,
          llm.base_url,
          llm.api_key
        )
      ) {
        throw new Error("更换服务地址（Base URL）后请重新填写对应的 API Key");
      }
      for (const { name, label } of SCENE_META) {
        if (
          baseUrlChangeRequiresKey(
            settings?.scenes?.[name]?.base_url,
            settings?.scenes?.[name]?.api_key,
            scenes[name].base_url,
            scenes[name].api_key
          )
        ) {
          throw new Error(`${label}更换服务地址后请重新填写对应的 API Key`);
        }
      }
      const payload = buildLlmSettingsPayload(llm, scenes);
      return api.settings.update(payload);
    },
    onSuccess: () => {
      setSaveErr("");
      setSaveMsg("LLM 配置已保存");
      // 密钥只写不回显：保存成功后清空输入框，占位符由刷新后的掩码回填
      setLlm((prev) => ({ ...prev, api_key: "" }));
      setScenes((prev) =>
        Object.fromEntries(
          SCENE_META.map(({ name }) => [name, { ...prev[name], api_key: "" }])
        ) as Record<SceneName, SceneLLMConfig>
      );
      queryClient.invalidateQueries({ queryKey: ["settings"] });
      if (isCloud) {
        // 保存模型配置后刷新 /api/capabilities，AI 建课/转写入口随能力即时开放
        queryClient.invalidateQueries({ queryKey: ["cloud-capabilities"] });
      }
      setTimeout(() => setSaveMsg(""), 2000);
    },
    onError: (e) => {
      setSaveErr(`LLM 配置保存失败：${(e as Error).message}`);
    },
  });

  const [saveErr, setSaveErr] = useState("");

  const savePrefs = useMutation({
    mutationFn: (override?: Preferences) => api.settings.update({ preferences: override ?? prefs }),
    onSuccess: () => {
      // 字号本地缓存在保存成功后才写入：失败时本地与服务端保持一致，不会"本地已变、服务端没存"
      try {
        if (prefs.course_font_size)
          localStorage.setItem("learnflow-course-font-size", String(prefs.course_font_size));
        if (prefs.drill_font_size)
          localStorage.setItem("learnflow-drill-font-size", String(prefs.drill_font_size));
      } catch {
        /* ignore */
      }
      setSaveErr("");
      setSaveMsg("偏好已保存");
      queryClient.invalidateQueries({ queryKey: ["settings"] });
      setTimeout(() => setSaveMsg(""), 2000);
    },
    onError: (e) => {
      // 保存失败必须可见，否则用户以为已保存（字号/ADHD/高亮色等静默丢失）
      setSaveErr(`偏好保存失败：${(e as Error).message}`);
    },
  });

  const [testResult, setTestResult] = useState<string>("");
  const [testing, setTesting] = useState(false);
  const [version, setVersion] = useState<string>("");
  const [updateResult, setUpdateResult] = useState<string>("");
  const [checkingUpdate, setCheckingUpdate] = useState(false);
  const [exportingFormat, setExportingFormat] = useState<"zip" | "json" | null>(null);
  const [logoutConfirmOpen, setLogoutConfirmOpen] = useState(false);

  const handleCloudExport = async (format: "zip" | "json") => {
    setExportingFormat(format);
    try {
      await exportRelayData(format);
      showToast(format === "zip" ? "已导出云端学习包（.zip）" : "已导出云端数据备份（.json）");
    } catch (e) {
      showToast(`导出失败：${(e as Error).message}`);
    } finally {
      setExportingFormat(null);
    }
  };

  const handleCloudLogout = async () => {
    try {
      await fetch("/auth/logout", { method: "POST", credentials: "same-origin" });
    } catch {
      /* ignore */
    }
    try {
      localStorage.removeItem("lf_access_token");
      localStorage.removeItem("learnflow-cloud-cache-scope");
    } catch {
      /* ignore */
    }
    await clearAllUserBrowserStorage();
    window.location.reload();
  };

  const checkUpdate = async (force: boolean) => {
    setCheckingUpdate(true);
    setUpdateResult("");
    try {
      if (isCloud) {
        // 云端 Server / Web 组件只读检查发布清单；在线一键更新已停用，由部署侧按清单执行
        const serverVer = await getServerSystemVersion();
        if (serverVer.has_update) {
          queryClient.setQueryData(["server-system-version"], serverVer);
          setUpdateResult(`服务端有新版本 ${serverVer.latest_version}（当前 ${serverVer.current_version}），请由部署侧按发布清单更新`);
        } else {
          const webLatest = serverVer.components?.web?.latest_version;
          setUpdateResult(
            webLatest
              ? `Server 已是最新版本（${serverVer.current_version}），Web 清单版本 ${webLatest}`
              : `服务端已是最新版本（${serverVer.current_version}）`
          );
        }
      } else {
        // 桌面/局域网模式：检查桌面客户端更新
        const r = await api.update.check(force);
        if (r.has_update) {
          // 更新全局缓存并通知 Layout 弹出更新弹窗（无视本会话已忽略）
          queryClient.setQueryData(["update-check"], r);
          window.dispatchEvent(new CustomEvent("learnflow:update-found", { detail: r }));
          setUpdateResult(`🎉 有新版本 ${r.latest}（当前 ${r.current}）`);
        } else {
          setUpdateResult(
            r.error ? `ℹ️ ${r.error}` : `✅ 已是最新版本（${r.current}）`
          );
        }
      }
    } catch (e) {
      setUpdateResult(`❌ ${(e as Error).message}`);
    } finally {
      setCheckingUpdate(false);
    }
  };

  useEffect(() => {
    if (isCloud) {
      getServerSystemVersion()
        .then((s) => setVersion(s.current_version))
        .catch(() => {});
    } else if (localAdmin) {
      api.update.version()
        .then((v) => setVersion(v.version))
        .catch(() => {});
    }
  }, [isCloud, localAdmin]);

  const { data: pairingData } = useQuery({
    queryKey: ["relay-pairing-status"],
    queryFn: getRelayPairingStatus,
    enabled: localAdmin,
    staleTime: 2_000,
    retry: 1,
  });
  const desktopAiMode: RelayAiMode =
    pairingData?.status?.ai_mode === "cloud" ? "cloud" : "local";
  const relayPaired = Boolean(pairingData?.status?.paired);
  const aiLocationMutation = useMutation({
    mutationFn: (mode: RelayAiMode) => updateRelayConfig({ ai_mode: mode }),
    onSuccess: (_cfg, mode) => {
      queryClient.invalidateQueries({ queryKey: ["relay-pairing-status"] });
      queryClient.invalidateQueries({ queryKey: ["relay-config"] });
      showToast(
        `AI 执行位置已切换为「${mode === "cloud" ? "服务端" : "桌面端（默认）"}」`
      );
    },
    onError: (e) => {
      showToast(`❌ 保存 AI 执行位置失败：${(e as Error).message}`);
    },
  });

  const testLlm = async () => {
    setTesting(true);
    setTestResult("");
    try {
      const r = await api.settings.testLlm({
        base_url: llm.base_url.trim(),
        model: llm.model.trim(),
        reasoning_effort: llm.reasoning_effort ?? "",
        ...(llm.api_key.trim() ? { api_key: llm.api_key.trim() } : {}),
      });
      setTestResult(
        r.ok
          ? `✅ 连接正常 · 模型回复「${r.model_reply}」· 延迟 ${r.latency_ms}ms`
          : `❌ ${r.error}`
      );
    } catch (e) {
      setTestResult(`❌ ${(e as Error).message}`);
    } finally {
      setTesting(false);
    }
  };

  if (isLoading) {
    return (
      <div className="flex justify-center py-24">
        <Spinner className="h-6 w-6" />
      </div>
    );
  }

  return (
    <div className="mx-auto max-w-5xl p-8">
      <h1 className="text-2xl font-bold text-gray-900 dark:text-gray-100">设置</h1>

      {/* 云端模式置顶：账号与数据导出、设备配对授权与同步冲突 */}
      {isCloud && (
        <>
          <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
            <div className="flex flex-wrap items-center justify-between gap-3">
              <div>
                <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">账号与数据导出</h2>
                <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
                  {capabilities?.user?.name
                    ? `当前登录：${capabilities.user.name}`
                    : "仅导出当前账号名下的课程正文、批注、思维导图与助教消息。"}
                </p>
                <p className="mt-1 text-xs text-gray-400 dark:text-gray-500">
                  云端可配置模型用于 AI 建课、章节生成、AI 助教、思维导图、数学绘图修复与拍照解题；网页端代码运行仍不可用。
                </p>
              </div>
              <Button variant="secondary" onClick={() => setLogoutConfirmOpen(true)}>
                退出登录
              </Button>
            </div>
            <div className="mt-4 flex flex-wrap items-center gap-2.5">
              <Button
                variant="secondary"
                disabled={exportingFormat !== null}
                onClick={() => void handleCloudExport("zip")}
              >
                {exportingFormat === "zip" ? (
                  <>
                    <Spinner className="h-3.5 w-3.5" /> 导出中…
                  </>
                ) : (
                  "导出学习包 (.zip)"
                )}
              </Button>
              <Button
                variant="secondary"
                disabled={exportingFormat !== null}
                onClick={() => void handleCloudExport("json")}
              >
                {exportingFormat === "json" ? (
                  <>
                    <Spinner className="h-3.5 w-3.5" /> 导出中…
                  </>
                ) : (
                  "导出 JSON 备份"
                )}
              </Button>
            </div>
            <p className="mt-2 text-xs text-gray-400 dark:text-gray-500">
              学习包包含全部纯 Markdown 讲义文件与完整 backup.json 数据快照。
            </p>
          </section>
          <ConfirmDialog
            open={logoutConfirmOpen}
            title="切换密钥 / 退出登录？"
            message="将清除当前浏览器的登录状态与本地只读缓存，下次进入需要重新输入访问密钥。"
            confirmText="退出登录"
            onCancel={() => setLogoutConfirmOpen(false)}
            onConfirm={() => {
              setLogoutConfirmOpen(false);
              void handleCloudLogout();
            }}
          />
          <CloudPairingCard />
        </>
      )}

      {/* LLM 服务：桌面端管理端与云端租户学习库均支持配置 */}
      {(isCloud || localAdmin) && (
      <section className="mt-6 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <div className="flex flex-wrap items-center gap-2">
          <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">LLM 服务（OpenAI 兼容）</h2>
          {llmConfigured ? (
            <span className="whitespace-nowrap rounded-full bg-emerald-50 px-2 py-0.5 text-xs font-medium text-emerald-700 dark:bg-emerald-950/50 dark:text-emerald-300">
              已配置
            </span>
          ) : (
            <span className="whitespace-nowrap rounded-full border border-amber-300 bg-amber-50 px-2 py-0.5 text-xs font-semibold text-amber-800 dark:border-amber-700 dark:bg-amber-950/50 dark:text-amber-200">
              未配置 · AI 功能暂不可用
            </span>
          )}
        </div>
        <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
          {isCloud
            ? "云端模型配置保存在当前账号的租户学习库中，API Key 加密保存且不会回显；留空表示不修改已保存密钥。"
            : "支持智谱 GLM、DeepSeek、OpenAI 等任何 OpenAI 兼容端点。API Key 留空表示不修改。"}
        </p>
        {localAdmin && (
          <div className="mt-3 rounded-lg border border-gray-100 dark:border-gray-800 bg-gray-50/70 dark:bg-gray-850/70 p-3">
            <div className="flex flex-wrap items-center gap-2">
              <span className="text-xs font-medium text-gray-700 dark:text-gray-300">
                AI 执行位置
              </span>
              <div
                className="inline-flex rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-0.5"
                role="group"
                aria-label="AI 执行位置"
              >
                {AI_LOCATION_OPTIONS.map((opt) => {
                  const active = desktopAiMode === opt.mode;
                  return (
                    <button
                      key={opt.mode}
                      type="button"
                      disabled={aiLocationMutation.isPending}
                      onClick={() => {
                        if (!active) aiLocationMutation.mutate(opt.mode);
                      }}
                      className={`rounded-md px-3 py-1 text-xs font-medium transition ${
                        active
                          ? "bg-brand-600 text-white"
                          : "text-gray-600 hover:text-gray-900 dark:text-gray-300 dark:hover:text-gray-100"
                      } disabled:opacity-60`}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>
              {aiLocationMutation.isPending && <Spinner className="h-3.5 w-3.5" />}
            </div>
            {desktopAiMode === "cloud" && (
              <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">
                {relayPaired
                  ? "使用已绑定服务器的云端模型；下方填写的推理强度会透传给服务端覆盖，留空则使用服务端配置。"
                  : "尚未绑定服务器，请到下方「高级与同步设置」填写访问密钥绑定。"}
              </p>
            )}
          </div>
        )}
        <div className="mt-4 space-y-3">
          <div className="flex flex-wrap items-center gap-1.5 text-xs">
            <span className="text-gray-500 dark:text-gray-400">快捷填入：</span>
            {(isCloud
              ? PROVIDER_PRESETS.filter((p) => !p.label.includes("Ollama"))
              : PROVIDER_PRESETS
            ).map((p) => (
              <button
                key={p.label}
                onClick={() => setLlm((prev) => ({ ...prev, base_url: p.base_url, model: p.model }))}
                className="rounded-full border border-gray-200 dark:border-gray-700 px-2.5 py-1 text-gray-600 dark:text-gray-400 hover:border-brand-500 hover:text-brand-600"
                title={`${p.base_url}（模型：${p.model}，可再手改）`}
              >
                {p.label}
              </button>
            ))}
            {!isCloud && (
              <button
                onClick={async () => {
                  try {
                    setOllamaModels(null);
                    const r = await api.settings.ollamaModels();
                    setOllamaModels(r.models);
                    if (r.models.length > 0) {
                      setLlm((prev) => ({ ...prev, base_url: "http://localhost:11434/v1", model: r.models[0] }));
                    }
                  } catch (e) {
                    showToast(`❌ ${(e as Error).message}`);
                  }
                }}
                className="rounded-full border border-gray-200 dark:border-gray-700 px-2.5 py-1 text-gray-600 dark:text-gray-400 hover:border-brand-500 hover:text-brand-600"
                title="查询本机 Ollama 已装模型并自动填入"
              >
                检测本机 Ollama
              </button>
            )}
            {ollamaModels && (
              <span className="text-gray-400 dark:text-gray-500">
                {ollamaModels.length > 0 ? `发现 ${ollamaModels.length} 个本地模型，已填入第一个` : "Ollama 在线但没有已安装的模型"}
              </span>
            )}
          </div>
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">Base URL</label>
            <Input
              value={llm.base_url}
              onChange={(e) => setLlm({ ...llm, base_url: e.target.value })}
              placeholder="https://open.bigmodel.cn/api/paas/v4 或 https://api.deepseek.com/v1"
            />
          </div>
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">API Key</label>
            <Input
              type="password"
              value={llm.api_key}
              onChange={(e) => setLlm({ ...llm, api_key: e.target.value })}
              placeholder={settings?.llm.api_key || "sk-…"}
            />
          </div>
          <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
            <div>
              <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">模型名</label>
              <Input
                value={llm.model}
                onChange={(e) => setLlm({ ...llm, model: e.target.value })}
                placeholder="glm-4-flash / deepseek-chat"
              />
            </div>
            <div>
              <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">推理强度</label>
              <Select
                aria-label="推理强度"
                value={llm.reasoning_effort ?? ""}
                onChange={(e) =>
                  setLlm({ ...llm, reasoning_effort: e.target.value as ReasoningEffort })
                }
              >
                {REASONING_EFFORT_OPTIONS.map((opt) => (
                  <option key={opt.value || "default"} value={opt.value}>
                    {opt.label}
                  </option>
                ))}
              </Select>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-3">
            <Button
              disabled={saveLlm.isPending}
              onClick={() => {
                setTestResult("");
                saveLlm.mutate();
              }}
            >
              {saveLlm.isPending ? "保存中…" : "保存"}
            </Button>
            <Button variant="secondary" disabled={testing} onClick={testLlm}>
              {testing ? (
                <>
                  <Spinner /> 测试中…
                </>
              ) : (
                "测试连接"
              )}
            </Button>
            {saveMsg.startsWith("LLM") && (
              <span className="text-sm text-green-600 dark:text-green-400">{saveMsg}</span>
            )}
            {saveErr.startsWith("LLM") && (
              <span className="text-sm text-red-600 dark:text-red-400">{saveErr}</span>
            )}
          </div>
          {testResult && (
            <p className={`text-sm ${testResult.startsWith("✅") ? "text-green-600 dark:text-green-400" : "text-red-600 dark:text-red-400"}`}>
              {testResult}
            </p>
          )}

          {/* 场景化模型（PRD §5.7：便宜模型做生成）——默认折叠，点开展开 */}
          <div className="border-t border-gray-100 dark:border-gray-800 pt-4">
            <button
              type="button"
              className="flex w-full items-center justify-between text-left"
              onClick={() => setSceneOpen((v) => !v)}
            >
              <span className="text-sm font-semibold text-gray-900 dark:text-gray-100">场景模型（留空 = 使用主配置）</span>
              <span className="text-xs text-gray-400 dark:text-gray-500">{sceneOpen ? "收起 ▾" : "展开 ▸"}</span>
            </button>
            {sceneOpen && (
            <div className="mt-3 space-y-4">
              {SCENE_META.map((s) => (
                <div key={s.name} className="rounded-lg border border-gray-100 dark:border-gray-800 bg-gray-50 dark:bg-gray-800/60 p-3">
                  <div className="text-sm font-medium text-gray-800 dark:text-gray-200">{s.label}</div>
                  <div className="mt-0.5 text-xs text-gray-400 dark:text-gray-500">{s.hint}</div>
                  <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <Input
                      value={scenes[s.name].base_url}
                      onChange={(e) =>
                        setScenes((prev) => ({
                          ...prev,
                          [s.name]: { ...prev[s.name], base_url: e.target.value },
                        }))
                      }
                      placeholder="Base URL（可空）"
                    />
                    <Input
                      type="password"
                      value={scenes[s.name].api_key}
                      onChange={(e) =>
                        setScenes((prev) => ({
                          ...prev,
                          [s.name]: { ...prev[s.name], api_key: e.target.value },
                        }))
                      }
                      placeholder={
                        settings?.scenes?.[s.name]?.api_key ||
                        "API Key（可空，用主配置的）"
                      }
                    />
                    <Input
                      value={scenes[s.name].model}
                      onChange={(e) =>
                        setScenes((prev) => ({
                          ...prev,
                          [s.name]: { ...prev[s.name], model: e.target.value },
                        }))
                      }
                      placeholder="模型名（可空）"
                    />
                    <Select
                      aria-label={`${s.label}推理强度`}
                      value={scenes[s.name].reasoning_effort ?? ""}
                      onChange={(e) =>
                        setScenes((prev) => ({
                          ...prev,
                          [s.name]: {
                            ...prev[s.name],
                            reasoning_effort: e.target.value as ReasoningEffort,
                          },
                        }))
                      }
                    >
                      {SCENE_REASONING_EFFORT_OPTIONS.map((opt) => (
                        <option key={opt.value || "inherit"} value={opt.value}>
                          {opt.label}
                        </option>
                      ))}
                    </Select>
                  </div>
                </div>
              ))}
            </div>
            )}
          </div>
        </div>
      </section>
      )}

      {/* 学习偏好 */}
      <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">学习偏好</h2>
        <div className="mt-4 grid grid-cols-2 gap-3 sm:grid-cols-3 lg:grid-cols-4">
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">每章篇幅（字）</label>
            <Input
              type="number"
              min={500}
              max={20000}
              step={500}
              value={chapterLengthDraft}
              onChange={(e) => setChapterLengthDraft(e.target.value)}
              onBlur={() => {
                const v = clampChapterLength(chapterLengthDraft);
                setChapterLengthDraft(String(v));
                setPrefs((prev) => ({ ...prev, chapter_length: v }));
              }}
            />
          </div>
          <div>
            <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">每知识点关卡数</label>
            <Input
              type="number"
              min={1}
              max={4}
              value={exercisesPerKpDraft}
              onChange={(e) => setExercisesPerKpDraft(e.target.value)}
              onBlur={() => {
                const v = clampExercisesPerKp(exercisesPerKpDraft);
                setExercisesPerKpDraft(String(v));
                setPrefs((prev) => ({ ...prev, exercises_per_kp: v }));
              }}
            />
          </div>
        </div>
        <div className="mt-3">
          <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">划线高亮颜色</label>
          <div className="flex flex-wrap items-center gap-4">
            {HL_COLOR_KEYS.map((k: AnnotationColor) => (
              <label key={k} className="flex items-center gap-1.5 text-xs text-gray-600 dark:text-gray-400">
                <input
                  type="color"
                  value={prefs.highlight_colors?.[k] || HL_DEFAULTS[k]}
                  onChange={(e) =>
                    setPrefs({
                      ...prefs,
                      highlight_colors: { ...prefs.highlight_colors, [k]: e.target.value },
                    })
                  }
                  className="h-7 w-9 cursor-pointer rounded border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-0.5"
                />
                {HL_LABELS[k]}
              </label>
            ))}
            <button
              type="button"
              onClick={() => setPrefs({ ...prefs, highlight_colors: {} })}
              className="text-xs text-gray-400 dark:text-gray-500 underline-offset-2 transition hover:text-gray-600 dark:hover:text-gray-300 hover:underline"
            >
              恢复默认
            </button>
          </div>
          <p className="mt-1 text-xs text-gray-400 dark:text-gray-500">影响阅读器划线底色与标注卡片色板，保存偏好后生效。</p>
        </div>
        <div className="mt-4 border-t border-gray-100 dark:border-gray-800 pt-4">
          <label className="flex items-center gap-2 text-sm text-gray-700 dark:text-gray-300 select-none cursor-pointer">
            <input
              type="checkbox"
              checked={prefs.auto_highlight ?? false}
              onChange={(e) => setPrefs({ ...prefs, auto_highlight: e.target.checked })}
              className="rounded border-gray-300 text-brand-600 focus:ring-brand-500"
            />
            <span>生成时自动划重点</span>
          </label>
          <p className="mt-1 text-xs text-gray-400 dark:text-gray-500">
            默认关闭。倡导学习者在阅读中自主主动圈划要点，并在章末与 AI 视野对照；若开启，生成章节时会自动预打高亮。
          </p>
        </div>
        <div className="mt-4 border-t border-gray-100 dark:border-gray-800 pt-4">
          <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">
            ADHD 模式
          </label>
          <div className="max-w-md">
            <Select
              value={prefs.adhd_mode ?? "off"}
              onChange={(e) => setPrefs({ ...prefs, adhd_mode: e.target.value as AdhdMode })}
            >
              <option value="off">关闭</option>
              <option value="a">A（段落交替底色 + 圆角）</option>
              <option value="b">B（鼠标移入聚焦高亮）</option>
            </Select>
            <p className="mt-1 text-xs text-gray-400 dark:text-gray-500">
              A 为开启后文章内每一段使用 12 种柔和护眼底色循环交替（段落周围带圆角边框，防串行效果显著）；B 为开启后鼠标移到段落区域即显示聚焦背景色，切换时具备流畅动效。
            </p>
            {/* 实时微缩预览 */}
            <div className="mt-2.5 rounded-lg border border-gray-100 dark:border-gray-800 bg-gray-50/60 dark:bg-gray-850 p-2.5 text-xs text-gray-600 dark:text-gray-400">
              <span className="text-[11px] text-gray-400 dark:text-gray-500">效果预览（含 12 色循环演示）：</span>
              <div className="mt-1.5 space-y-1.5">
                <div
                  className={`px-3 py-1.5 ${
                    prefs.adhd_mode === "a"
                      ? "adhd-para adhd-color-0"
                      : prefs.adhd_mode === "b"
                      ? "adhd-para adhd-mode-b"
                      : "rounded bg-white dark:bg-gray-800"
                  }`}
                >
                  第 1 段示例：注意力集中，通过视觉提示锚定阅读进度。
                </div>
                <div
                  className={`px-3 py-1.5 ${
                    prefs.adhd_mode === "a"
                      ? "adhd-para adhd-color-1"
                      : prefs.adhd_mode === "b"
                      ? "adhd-para adhd-mode-b"
                      : "rounded bg-white dark:bg-gray-800"
                  }`}
                >
                  第 2 段示例：{prefs.adhd_mode === "b" ? "将鼠标移动到这里试试聚焦动效" : "交替柔和底色防止阅读串行。"}
                </div>
                <div
                  className={`px-3 py-1.5 ${
                    prefs.adhd_mode === "a"
                      ? "adhd-para adhd-color-6"
                      : prefs.adhd_mode === "b"
                      ? "adhd-para adhd-mode-b"
                      : "rounded bg-white dark:bg-gray-800"
                  }`}
                >
                  第 3 段示例：色彩丰富舒适，兼顾对比度与暗黑模式护眼。
                </div>
              </div>
            </div>
          </div>
        </div>

        {/* 字号调节设置（课程阅读与题库刷题独立控制） */}
        <div className="mt-4 border-t border-gray-100 dark:border-gray-800 pt-4">
          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">
                课程阅读字号
              </label>
              <div className="flex items-center gap-2">
                <FontSizeControl
                  value={prefs.course_font_size ?? 16}
                  onChange={(val) => {
                    setPrefs({ ...prefs, course_font_size: val });
                  }}
                  defaultValue={16}
                  label="课程"
                />
                <span className="text-xs text-gray-400 dark:text-gray-500">默认 16px</span>
              </div>
              <p className="mt-1 text-xs text-gray-400 dark:text-gray-500">
                影响课程阅读页面正文、数学公式、大纲标题与代码块大小。
              </p>
              {/* 课程微缩预览 */}
              <div
                className="mt-2 rounded-lg border border-gray-100 dark:border-gray-800 bg-gray-50/60 dark:bg-gray-850 p-2.5 transition-all text-gray-800 dark:text-gray-200"
                style={{ fontSize: `${prefs.course_font_size ?? 16}px` }}
              >
                <div className="font-semibold text-[1.15em] mb-1">预览：章节段落与公式</div>
                <div className="leading-relaxed">
                  欧拉公式{" "}
                  <span className="font-serif italic font-semibold">
                    e<sup>πi</sup> + 1 = 0
                  </span>{" "}
                  与微积分定理。
                </div>
              </div>
            </div>

            <div>
              <label className="mb-1 block text-sm font-medium text-gray-700 dark:text-gray-300">
                题库刷题字号
              </label>
              <div className="flex items-center gap-2">
                <FontSizeControl
                  value={prefs.drill_font_size ?? 15}
                  onChange={(val) => {
                    setPrefs({ ...prefs, drill_font_size: val });
                  }}
                  defaultValue={15}
                  label="刷题"
                />
                <span className="text-xs text-gray-400 dark:text-gray-500">默认 15px</span>
              </div>
              <p className="mt-1 text-xs text-gray-400 dark:text-gray-500">
                影响题库练习与错题小结中的题干、选项、答案与 AI 深度解析。
              </p>
              {/* 刷题微缩预览 */}
              <div
                className="mt-2 rounded-lg border border-gray-100 dark:border-gray-800 bg-gray-50/60 dark:bg-gray-850 p-2.5 transition-all text-gray-800 dark:text-gray-200"
                style={{ fontSize: `${prefs.drill_font_size ?? 15}px` }}
              >
                <div className="font-medium text-[1.05em] mb-1">第 1 题：求解函数极限与导数。</div>
                <div className="flex items-center gap-2 text-[0.95em] text-gray-600 dark:text-gray-400">
                  <span className="rounded bg-brand-600 text-white px-1.5 py-0.5 text-[0.8em] font-bold">A</span>
                  <span>极限存在且为 1</span>
                </div>
              </div>
            </div>
          </div>
        </div>

        <div className="mt-4 flex items-center gap-3">
          <Button
            disabled={savePrefs.isPending}
            onClick={() => {
              const chapterLen = clampChapterLength(chapterLengthDraft);
              const exPerKp = clampExercisesPerKp(exercisesPerKpDraft);
              setChapterLengthDraft(String(chapterLen));
              setExercisesPerKpDraft(String(exPerKp));
              const nextPrefs: Preferences = {
                ...prefs,
                chapter_length: chapterLen,
                exercises_per_kp: exPerKp,
              };
              setPrefs(nextPrefs);
              savePrefs.mutate(nextPrefs);
            }}
          >
            {savePrefs.isPending ? "保存中…" : "保存偏好"}
          </Button>
          {/* 就近反馈：成功/失败提示紧贴按钮，不再只出现在页面顶部 */}
          {saveMsg.startsWith("偏好") && (
            <span className="text-sm text-green-600 dark:text-green-400">{saveMsg}</span>
          )}
          {saveErr.startsWith("偏好") && (
            <span className="text-sm text-red-600 dark:text-red-400">{saveErr}</span>
          )}
        </div>
      </section>

      {/* 学习者画像与认知档案（云端与桌面共用画像接口） */}
      <LearnerProfileSection />

      {/* 代码运行环境（仅桌面管理端展示） */}
      {localAdmin && <RuntimeEnvSection />}

      {/* 数据与安全：备份 / 恢复 / 局域网访问令牌（仅桌面管理端展示） */}
      {localAdmin && <DataSafetySection />}

      {/* 高级与同步设置（设备配对/同步 / 服务端更新 / 下载源镜像）默认折叠，减少普通学习者信息噪音 */}
      {localAdmin && (
        <div className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900">
          <button
            type="button"
            onClick={() => setAdvancedOpen((v) => !v)}
            className="flex w-full items-center justify-between px-6 py-4 text-left transition hover:bg-gray-50/70 dark:hover:bg-gray-800/40 rounded-xl"
          >
            <div>
              <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">
                高级与同步设置
              </h2>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                设备配对与同步、远程服务更新与下载源测速（仅本地单机学习时无需配置）
              </p>
            </div>
            <span className="shrink-0 whitespace-nowrap text-xs font-medium text-brand-600 dark:text-brand-400">
              {advancedOpen ? "收起 ▲" : "展开 ▼"}
            </span>
          </button>
          {advancedOpen && (
            <div className="border-t border-gray-100 px-4 pb-4 dark:border-gray-800">
              {platform.isDesktopShell ? (
                <DesktopRelayPairingCard />
              ) : (
                <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
                  <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">
                    设备配对与同步
                  </h2>
                  <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">
                    设备配对、同步授权与同步控制仅可在运行 LearnFlow 的本机桌面客户端（本机管理端）中配置。
                    当前浏览器访问属于局域网/本机普通访问，继续保留局域网访问边界，不提供管理操作。
                  </p>
                </section>
              )}
              <ServerUpdateCard />
              <DownloadMirrorsSection />
            </div>
          )}
        </div>
      )}

      {/* 数据（仅桌面管理端展示；云端服务端数据目录在 VPS 上，打开本地目录无意义） */}
      {localAdmin && (
        <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
          <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">数据</h2>
          <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
            所有数据保存在本地 <code className="rounded bg-gray-100 dark:bg-gray-800 px-1">backend/data/</code>{" "}
            目录（SQLite + 纯 Markdown 文档）。复制该目录即可备份；文档可用 git 管理。
          </p>
          <Button
            className="mt-3"
            variant="secondary"
            onClick={() => api.settings.openDataDir().catch((e) => showToast(`❌ ${e.message}`))}
          >
            打开数据目录
          </Button>
        </section>
      )}

      {/* 云端模式：只读展示 Server/Web 组件版本检查与发布说明（不提供应用内一键更新） */}
      {isCloud && (
        <div className="mt-4">
          <ServerUpdateCard />
        </div>
      )}

      {/* 关于 */}
      <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">
          关于 LearnFlow{" "}
          {version && <span className="ml-1 text-sm font-normal text-gray-400 dark:text-gray-500">v{version}</span>}
        </h2>
        {platform.isDesktopShell && !localAdmin && (
          <div className="mt-3 text-sm text-gray-600 dark:text-gray-400" role="status">
            <p>未能确认桌面管理权限，检查更新、备份等功能暂不可用。请保存当前内容后重新验证。</p>
            <Button className="mt-2" variant="secondary" onClick={() => window.location.reload()}>
              重新加载并验证
            </Button>
          </div>
        )}
        {localAdmin && (
          <>
            <div className="mt-3 flex items-center gap-3">
              <Button variant="secondary" disabled={checkingUpdate} onClick={() => checkUpdate(true)}>
                {checkingUpdate ? (
                  <>
                    <Spinner /> 检查中…
                  </>
                ) : (
                  "检查更新"
                )}
              </Button>
              {updateResult && <span className="text-sm text-gray-600 dark:text-gray-400">{updateResult}</span>}
            </div>
            <p className="mt-2 text-xs text-gray-400 dark:text-gray-500">
              打开应用时会自动检查一次（静默，失败不影响使用）；仓库发布 GitHub Release 后生效。
            </p>
          </>
        )}

        {/* 云端学习服务版本更新由部署侧按发布清单执行，应用内不触发更新请求 */}
        {isCloud && (
          <p className="mt-4 border-t border-gray-100 dark:border-gray-800 pt-4 text-xs text-gray-400 dark:text-gray-500">
            云端组件更新由部署侧按发布清单执行；应用内仅提供只读检查更新与发布说明。
          </p>
        )}
      </section>
    </div>
  );
}
