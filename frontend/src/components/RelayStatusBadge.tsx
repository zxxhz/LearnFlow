// 轻量本地桌面配对/连接状态指示器 (RelayStatusBadge)
// 仅用于 local_admin 桌面管理端；云端与普通浏览器不渲染、不请求。
import { useCapabilities } from "../platform/CapabilitiesContext";
import { useNavigate } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { getRelayConfig, getRelayStatus } from "../lib/api";
import type { RelayConfig, RelayStatus } from "../lib/types";

interface RelayStatusBadgeProps {
  className?: string;
  showWhenDisabled?: boolean;
}

export default function RelayStatusBadge({
  className = "",
  showWhenDisabled = false,
}: RelayStatusBadgeProps) {
  const navigate = useNavigate();
  const admin = useCapabilities()?.access_scope === "local_admin";

  const { data: config } = useQuery<RelayConfig>({
    queryKey: ["relay-config"],
    queryFn: getRelayConfig,
    enabled: admin,
    staleTime: 15_000,
    retry: 1,
  });

  const { data: status } = useQuery<RelayStatus>({
    queryKey: ["relay-status"],
    queryFn: getRelayStatus,
    enabled: admin && Boolean(config?.enabled),
    refetchInterval: (query) => {
      const state = query.state.data?.status;
      return state === "connecting" ? 3_000 : 10_000;
    },
    staleTime: 5_000,
    retry: 1,
  });

  if (!admin) return null;
  const isEnabled = config?.enabled ?? false;
  const connState = !isEnabled ? "disabled" : (status?.status || config?.status || "connecting");
  const latency = status?.latency_ms ?? config?.latency_ms;
  const serverUrl = status?.server_url || config?.server_url || "";
  const errorMessage = status?.last_error || config?.last_error;

  const handleClick = () => {
    navigate("/settings");
  };

  if (!isEnabled && !showWhenDisabled) {
    return null;
  }

  if (!isEnabled) {
    return (
      <button
        type="button"
        onClick={handleClick}
        className={`inline-flex items-center gap-1.5 rounded-full border border-gray-200 dark:border-gray-700 bg-gray-50/80 dark:bg-gray-800/80 px-2.5 py-0.5 text-xs text-gray-500 dark:text-gray-400 hover:bg-gray-100 dark:hover:bg-gray-700 transition ${className}`}
        title="云端配对未启用，点击前往设置开启"
      >
        <span className="h-1.5 w-1.5 rounded-full bg-gray-400" />
        <span className="hidden sm:inline">未配对云端</span>
      </button>
    );
  }

  if (connState === "connected") {
    return (
      <button
        type="button"
        onClick={handleClick}
        className={`inline-flex items-center gap-1.5 rounded-full border border-green-200 dark:border-green-800/60 bg-green-50/90 dark:bg-green-950/40 px-2.5 py-0.5 text-xs font-medium text-green-700 dark:text-green-300 hover:bg-green-100 dark:hover:bg-green-900/50 transition cursor-pointer shadow-xs ${className}`}
        title={`已连接云端服务${serverUrl ? ` (${serverUrl})` : ""}${latency != null ? `，延迟 ${latency}ms` : ""}。点击管理配对与同步`}
      >
        <span className="relative flex h-2 w-2">
          <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-green-400 opacity-75"></span>
          <span className="relative inline-flex rounded-full h-2 w-2 bg-green-500"></span>
        </span>
        <span>☁️ 已连云端</span>
        {latency != null && (
          <span className="hidden md:inline font-mono text-[10px] text-green-600 dark:text-green-400 font-normal">
            {latency}ms
          </span>
        )}
      </button>
    );
  }

  if (connState === "connecting") {
    return (
      <button
        type="button"
        onClick={handleClick}
        className={`inline-flex items-center gap-1.5 rounded-full border border-amber-200 dark:border-amber-800/60 bg-amber-50/90 dark:bg-amber-950/40 px-2.5 py-0.5 text-xs font-medium text-amber-700 dark:text-amber-300 hover:bg-amber-100 dark:hover:bg-amber-900/50 transition cursor-pointer ${className}`}
        title={`正在连接云端服务${serverUrl ? ` (${serverUrl})` : ""}，点击查看详情`}
      >
        <span className="h-2 w-2 rounded-full bg-amber-500 animate-pulse" />
        <span>连接云端中…</span>
      </button>
    );
  }

  return (
    <button
      type="button"
      onClick={handleClick}
      className={`inline-flex items-center gap-1.5 rounded-full border border-red-200 dark:border-red-800/60 bg-red-50/90 dark:bg-red-950/40 px-2.5 py-0.5 text-xs font-medium text-red-700 dark:text-red-300 hover:bg-red-100 dark:hover:bg-red-900/50 transition cursor-pointer ${className}`}
      title={`云端连接失败${errorMessage ? `: ${errorMessage}` : ""}。点击前往设置排查`}
    >
      <span className="h-2 w-2 rounded-full bg-red-500" />
      <span>云端断开</span>
    </button>
  );
}
