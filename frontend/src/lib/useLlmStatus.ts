// 统一 LLM 配置可用性判断 Hook（按 deployment 与 access_scope 区分，零越权请求）
import { useQuery } from "@tanstack/react-query";
import { api } from "./api";
import { usePlatform } from "../platform/PlatformContext";
import { useCapabilities } from "../platform/CapabilitiesContext";

export interface LlmStatus {
  isLoaded: boolean;
  isConfigured: boolean;
  isRelayServer: boolean;
  reason: string;
}

export function useLlmStatus(): LlmStatus {
  const platform = usePlatform();
  const isCloud = platform.deployment === "cloud";
  const capabilities = useCapabilities();
  const scope = capabilities?.access_scope ?? null;
  const isLocalAdmin = !isCloud && scope === "local_admin";
  const isLocalNonAdmin = !isCloud && (scope === "local_browser" || scope === "lan_client");

  const { data: settings, isFetched: settingsFetched } = useQuery({
    queryKey: ["settings"],
    queryFn: api.settings.get,
    enabled: isLocalAdmin,
    staleTime: 30_000,
  });

  if (isCloud) {
    // 云端模型配置严格由能力接口的 course_generate === "ready" 反映；设置页保存后刷新能力
    const state = capabilities?.features?.course_generate;
    return {
      isLoaded: capabilities !== null,
      isConfigured: state === "ready",
      isRelayServer: false,
      reason: "尚未配置云端模型（Base URL / API Key / 模型名）",
    };
  }

  if (isLocalNonAdmin) {
    // 局域网 / 本机普通浏览器不调用管理接口（relay/config 或明文 settings），直接读能力状态
    const state = capabilities?.features?.course_generate;
    return {
      isLoaded: true,
      isConfigured: state === "ready",
      isRelayServer: false,
      reason: "本机尚未配置大模型，请在桌面客户端设置中配置",
    };
  }

  if (!isLocalAdmin) {
    // 桌面端 capabilities 尚未返回前的瞬态：不提前弹未配置横幅
    return { isLoaded: false, isConfigured: true, isRelayServer: false, reason: "" };
  }

  const llm = settings?.llm;
  const baseUrl = (llm?.base_url || "").trim();
  const model = (llm?.model || "").trim();
  const apiKey = (llm?.api_key || "").trim();
  const isLocalHost = /^https?:\/\/(localhost|127\.0\.0\.1)(:\d+)?(\/|$)/i.test(baseUrl);
  const configured = Boolean(baseUrl && model && (apiKey || isLocalHost));

  return {
    isLoaded: settingsFetched,
    isConfigured: configured,
    isRelayServer: false,
    reason: "尚未配置大模型 API Key（或本地模型地址与名称）",
  };
}
