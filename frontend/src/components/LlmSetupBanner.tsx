// 未配置 LLM 时的前置引导条（复用 useLlmStatus，点击直达设置页）
import { useNavigate } from "react-router-dom";
import { useLlmStatus } from "../lib/useLlmStatus";
import { usePlatform } from "../platform/PlatformContext";
import { useCapabilities } from "../platform/CapabilitiesContext";

export default function LlmSetupBanner({
  featureName,
  note,
  className = "",
  onNavigate,
}: {
  featureName: string;
  note?: string;
  className?: string;
  onNavigate?: () => void;
}) {
  const navigate = useNavigate();
  const { isLoaded, isConfigured, reason } = useLlmStatus();
  const isCloud = usePlatform().deployment === "cloud";
  const scope = useCapabilities()?.access_scope ?? null;
  const canConfigure = isCloud || scope === "local_admin";

  if (!isLoaded || isConfigured) return null;

  if (!canConfigure) {
    return (
      <div
        className={`flex w-full flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/90 px-4 py-3 text-left text-sm text-amber-900 dark:border-amber-800/70 dark:bg-amber-950/30 dark:text-amber-200 ${className}`}
      >
        <span className="min-w-0 flex-1">
          {reason}，{featureName}暂不可用。{note ? ` ${note}` : ""}
        </span>
      </div>
    );
  }

  return (
    <button
      type="button"
      onClick={() => {
        onNavigate?.();
        navigate("/settings");
      }}
      className={`flex w-full flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-200 bg-amber-50/90 px-4 py-3 text-left text-sm text-amber-900 transition hover:bg-amber-100/80 dark:border-amber-800/70 dark:bg-amber-950/30 dark:text-amber-200 dark:hover:bg-amber-900/40 ${className}`}
    >
      <span className="min-w-0 flex-1">
        {reason}，{featureName}暂不可用。{note ? ` ${note}` : ""}
      </span>
      <span className="shrink-0 whitespace-nowrap text-xs font-semibold text-amber-800 dark:text-amber-300">
        去设置配置 →
      </span>
    </button>
  );
}
