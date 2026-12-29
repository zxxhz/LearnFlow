// 统一 LLM 配置可用性判断 Hook（复用现有 React Query 缓存，零额外请求）
import { useQuery } from "@tanstack/react-query";
import { api, getRelayConfig, getRelayStatus } from "./api";
import { resolveRelayAiMode } from "./relayAiMode";

export interface LlmStatus {
  isLoaded: boolean;
  isConfigured: boolean;
  isRelayServer: boolean;
  reason: string;
}

export function useLlmStatus(): LlmStatus {
  const { data: relayConfig, isFetched: relayFetched } = useQuery({
    queryKey: ["relay-config"],
    queryFn: getRelayConfig,
    staleTime: 30_000,
    retry: 1,
  });

  const isRelayServer = Boolean(
    relayConfig?.is_relay_server ||
      relayConfig?.service === "LearnFlow-Relay-Server"
  );

  const { data: relayStatus, isFetched: statusFetched } = useQuery({
    queryKey: ["relay-status"],
    queryFn: getRelayStatus,
    enabled: isRelayServer,
    staleTime: 15_000,
    retry: 1,
  });

  const { data: settings, isFetched: settingsFetched } = useQuery({
    queryKey: ["settings"],
    queryFn: api.settings.get,
    enabled: relayFetched && !isRelayServer,
    staleTime: 30_000,
  });

  if (!relayFetched) {
    return { isLoaded: false, isConfigured: true, isRelayServer: false, reason: "" };
  }

  if (isRelayServer) {
    const resolved = resolveRelayAiMode({
      config: relayConfig,
      status: relayStatus,
      isRelayServer,
    });
    return {
      isLoaded: statusFetched || relayConfig !== undefined,
      isConfigured: resolved.available,
      isRelayServer: true,
      reason: resolved.unavailableReason || "尚未配置云端大模型 API Key",
    };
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
