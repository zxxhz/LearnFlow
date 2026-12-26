// 云端中转 AI 生效模式解析（供状态徽章与设置卡片共用）
// 后端新契约：effective_ai_mode: "local" | "cloud" | "unavailable"
//             + ai_available: boolean + ai_unavailable_reason?: string
// 不可用时必须展示原因，绝不能回退显示为 cloud。
import type {
  RelayAiMode,
  RelayConfig,
  RelayEffectiveAiMode,
  RelayStatus,
} from "./types";

export interface ResolvedRelayAiMode {
  mode: RelayEffectiveAiMode;
  configuredMode: RelayAiMode;
  available: boolean;
  unavailableReason?: string;
}

function firstString(...values: Array<unknown>): string | undefined {
  for (const value of values) {
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return undefined;
}

function firstBoolean(...values: Array<unknown>): boolean | undefined {
  for (const value of values) {
    if (typeof value === "boolean") return value;
  }
  return undefined;
}

export function resolveRelayAiMode(input: {
  config?: RelayConfig | null;
  status?: RelayStatus | null;
  preferredMode?: RelayAiMode;
  isRelayServer?: boolean;
}): ResolvedRelayAiMode {
  const { config, status } = input;
  const isRelayServer =
    input.isRelayServer ??
    Boolean(
      config?.is_relay_server ||
        status?.is_relay_server ||
        config?.service === "LearnFlow-Relay-Server" ||
        status?.service === "LearnFlow-Relay-Server"
    );

  const configuredMode: RelayAiMode =
    status?.ai_mode || config?.ai_mode || input.preferredMode || "auto";

  const workerOnline = firstBoolean(
    status?.worker_online,
    config?.worker_online,
    status?.tunnel?.worker_online
  );
  const serverLlmConfigured = firstBoolean(
    status?.server_llm_configured,
    config?.server_llm_configured,
    status?.ai?.server_llm_configured
  );

  const rawEffective = firstString(
    status?.effective_ai_mode,
    status?.ai?.effective_mode,
    config?.effective_ai_mode
  );
  const explicitAvailable = firstBoolean(
    status?.ai_available,
    status?.ai?.ai_available,
    config?.ai_available
  );
  const explicitReason = firstString(
    status?.ai_unavailable_reason,
    status?.ai?.ai_unavailable_reason,
    config?.ai_unavailable_reason
  );

  let mode: RelayEffectiveAiMode | undefined;
  let reason: string | undefined = explicitReason;

  // 1) 后端明确给出不可用信号：直接按不可用展示，绝不当作 cloud
  if (rawEffective === "unavailable" || explicitAvailable === false) {
    mode = "unavailable";
  } else if (rawEffective === "cloud" || rawEffective === "local") {
    mode = rawEffective;
  }

  // 2) 兼容未返回新字段的旧服务端：按节点/云端配置推导，本地离线不误报云端
  if (!mode) {
    if (isRelayServer) {
      if (configuredMode === "local") {
        if (workerOnline) {
          mode = "local";
        } else {
          mode = "unavailable";
          reason = reason || "本地节点未连接";
        }
      } else if (configuredMode === "cloud") {
        if (serverLlmConfigured === false) {
          mode = "unavailable";
          reason = reason || "云端大模型尚未配置";
        } else {
          mode = "cloud";
        }
      } else {
        // auto：优先本地，本地离线时回退云端；云端也未配置则不可用
        if (workerOnline) {
          mode = "local";
        } else if (serverLlmConfigured === true) {
          mode = "cloud";
        } else if (serverLlmConfigured === false) {
          mode = "unavailable";
          reason = reason || "本地节点未连接且云端大模型尚未配置";
        } else {
          mode = "cloud";
        }
      }
    } else {
      // 本地桌面客户端：沿用原有配置/连接推导（新后端会直接下发 effective 字段）
      if (configuredMode === "auto") {
        const connected =
          status?.status === "connected" || config?.status === "connected";
        mode = connected ? "local" : "cloud";
      } else {
        mode = configuredMode === "local" ? "local" : "cloud";
      }
    }
  }

  const available = mode !== "unavailable";
  if (!available && !reason) reason = "AI 服务当前不可用";
  return {
    mode,
    configuredMode,
    available,
    unavailableReason: available ? undefined : reason,
  };
}
