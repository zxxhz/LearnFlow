// 云端组件版本检查与发布说明卡片（只读检查；在线一键更新已停用，更新由部署侧按发布清单执行）
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { getServerSystemVersion } from "../../lib/api";
import type { ServerSystemVersion } from "../../lib/types";
import { Button, Spinner } from "../../components/ui";
import { showToast } from "../../lib/toast";
import { WEB_VERSION, isNewerSemver } from "../../lib/webVersion";

function formatVersion(value: string | undefined): string {
  const raw = String(value || "").trim();
  if (!raw) return "未知";
  return `v${raw.replace(/^v/, "")}`;
}

function ComponentStatus({ name, info, currentOverride }: { name: string; info?: ServerSystemVersion["web"]; currentOverride?: string }) {
  if (!info) return null;
  const current = info.current_version || currentOverride || "";
  const latest = info.latest_version || current;
  const hasUpdate = current ? isNewerSemver(latest, current) : Boolean(info.has_update);
  return (
    <div className="rounded-lg border border-gray-100 dark:border-gray-800 bg-gray-50 dark:bg-gray-800/40 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="text-sm font-semibold text-gray-800 dark:text-gray-200">{name}</div>
        {hasUpdate ? (
          <span className="inline-flex items-center rounded-md bg-amber-50 dark:bg-amber-950/60 px-1.5 py-0.5 text-xs font-medium text-amber-700 dark:text-amber-300 border border-amber-200 dark:border-amber-800">
            可升级至 {formatVersion(latest)}
          </span>
        ) : (
          <span className="inline-flex items-center rounded-md bg-green-50 dark:bg-green-950/60 px-1.5 py-0.5 text-xs font-medium text-green-700 dark:text-green-300 border border-green-200 dark:border-green-800">
            已是最新
          </span>
        )}
      </div>
      <div className="mt-2 grid grid-cols-1 sm:grid-cols-2 gap-2 text-xs text-gray-600 dark:text-gray-400">
        <div>当前运行：{current ? formatVersion(current) : "未探测到"}</div>
        <div>清单版本：{formatVersion(latest)}</div>
        {info.api_version && <div>API 版本：{info.api_version}</div>}
        {info.digest && <div className="truncate" title={info.digest}>镜像摘要：{info.digest.slice(0, 19)}…</div>}
        {info.order && info.order.length > 0 && <div>更新顺序：{info.order.join(" → ")}</div>}
      </div>
      {info.check_error && (
        <div className="mt-2 text-xs text-amber-700 dark:text-amber-300">检查失败：{info.check_error}</div>
      )}
      {info.release_notes && (
        <pre className="mt-2 max-h-40 overflow-y-auto whitespace-pre-wrap rounded border border-gray-200 dark:border-gray-700 bg-white/70 dark:bg-gray-900/40 p-2 text-xs text-gray-700 dark:text-gray-300">
          {info.release_notes}
        </pre>
      )}
    </div>
  );
}

export default function ServerUpdateCard({ embedded = false }: { embedded?: boolean }) {
  const [copied, setCopied] = useState(false);
  const {
    data: versionInfo,
    isLoading,
    isError,
    refetch,
    isFetching,
  } = useQuery<ServerSystemVersion>({
    queryKey: ["server-system-version"],
    queryFn: getServerSystemVersion,
    staleTime: 60_000,
    retry: 1,
  });

  if (isError) {
    return null;
  }

  const rawCurrentVersion = (versionInfo?.current_version || "").trim();
  const isDisconnected =
    !rawCurrentVersion ||
    rawCurrentVersion === "未连接" ||
    rawCurrentVersion === "无法连接" ||
    rawCurrentVersion === "未知" ||
    Boolean(versionInfo?.check_error && !versionInfo?.components?.server?.latest_version);
  const serverInfo = versionInfo?.components?.server;
  const webInfo = versionInfo?.components?.web || versionInfo?.web;
  const hasServerUpdate = !isDisconnected && Boolean(versionInfo?.has_update || (serverInfo && isNewerSemver(serverInfo.latest_version, rawCurrentVersion)));
  const hasWebUpdate = Boolean(webInfo && isNewerSemver(webInfo.latest_version, WEB_VERSION));
  const notes = versionInfo?.release_notes || serverInfo?.release_notes || "";
  const deployCommand =
    versionInfo?.deploy_command || "python scripts/deploy_components.py update --manifest updates/version.json";

  const copyCommand = async () => {
    try {
      await navigator.clipboard.writeText(deployCommand);
      setCopied(true);
      showToast("部署命令已复制");
      setTimeout(() => setCopied(false), 1800);
    } catch {
      showToast("复制失败，请手动复制命令");
    }
  };

  return (
    <section
      className={
        embedded
          ? ""
          : "mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6 shadow-sm"
      }
    >
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-2">
          <span className="text-xl">🚀</span>
          <div>
            <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100 flex items-center gap-2">
              云端组件版本与更新说明
              {versionInfo?.in_container && (
                <span className="inline-flex items-center rounded-full bg-blue-50 dark:bg-blue-950/60 px-2 py-0.5 text-xs font-medium text-blue-700 dark:text-blue-300 border border-blue-200 dark:border-blue-800">
                  Docker 容器
                </span>
              )}
            </h2>
            <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
              只读检查 Server / Web 发布清单与说明；更新由部署侧按固定镜像 digest 和清单顺序执行，应用内一键更新已停用。
            </p>
          </div>
        </div>
        <Button
          variant="secondary"
          disabled={isFetching}
          onClick={() => refetch()}
          className="text-xs px-3 py-1.5"
        >
          {isFetching ? (
            <>
              <Spinner /> 检查中…
            </>
          ) : (
            "检查更新"
          )}
        </Button>
      </div>

      {isLoading ? (
        <div className="mt-4 flex items-center gap-2 text-sm text-gray-500">
          <Spinner /> 正在读取发布清单…
        </div>
      ) : versionInfo ? (
        <div className="mt-4 space-y-3">
          <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 rounded-lg border border-gray-100 dark:border-gray-800 bg-gray-50 dark:bg-gray-800/40 p-3">
            <div>
              <div className="text-xs text-gray-400 dark:text-gray-500">当前 Server 版本</div>
              <div className="text-sm font-semibold text-gray-800 dark:text-gray-200 mt-0.5">
                {isDisconnected ? "未连接" : formatVersion(rawCurrentVersion)}
              </div>
            </div>
            <div>
              <div className="text-xs text-gray-400 dark:text-gray-500">清单 Server 版本</div>
              <div className="text-sm font-semibold text-gray-800 dark:text-gray-200 mt-0.5">
                {formatVersion(versionInfo.latest_version)}
              </div>
            </div>
            <div>
              <div className="text-xs text-gray-400 dark:text-gray-500">当前 Web 构建版本</div>
              <div className="text-sm font-semibold text-gray-800 dark:text-gray-200 mt-0.5">
                {formatVersion(WEB_VERSION)}
              </div>
            </div>
          </div>

          {(hasServerUpdate || hasWebUpdate) && (
            <div className="rounded-lg border border-amber-200 dark:border-amber-900/60 bg-amber-50/60 dark:bg-amber-950/20 p-4">
              <div className="text-sm font-semibold text-amber-900 dark:text-amber-200">
                发现可升级组件，请由部署侧按发布清单执行更新
              </div>
              <div className="mt-1 text-xs text-amber-700/90 dark:text-amber-300/80">
                仅更新兼容的单个组件时不会重启其它组件；Web 独立更新不重启 Server；需联动时按清单顺序逐步校验健康与版本，失败即停。
              </div>
            </div>
          )}

          <div className="grid grid-cols-1 lg:grid-cols-2 gap-3">
            <ComponentStatus name="Server" info={serverInfo || (versionInfo as any)} currentOverride={rawCurrentVersion} />
            <ComponentStatus name="Web" info={webInfo} currentOverride={WEB_VERSION} />
          </div>

          {notes && !serverInfo?.release_notes && (
            <div className="rounded-lg border border-gray-200 dark:border-gray-700 bg-white/60 dark:bg-gray-900/40 p-3">
              <div className="text-xs font-semibold text-gray-500 dark:text-gray-400">更新说明</div>
              <pre className="mt-1 whitespace-pre-wrap text-xs text-gray-700 dark:text-gray-300">{notes}</pre>
            </div>
          )}

          <details className="rounded-lg border border-gray-200 dark:border-gray-700 bg-gray-50/60 dark:bg-gray-800/30 p-3">
            <summary className="cursor-pointer select-none text-xs font-semibold text-gray-600 dark:text-gray-300">
              运维部署指引（管理员查看）
            </summary>
            <p className="mt-2 text-xs text-gray-500 dark:text-gray-400">
              {versionInfo.update_instructions ||
                "在线一键更新已停用。请由部署侧按发布清单执行部署脚本，按固定 digest 和清单顺序更新并校验健康与版本。"}
            </p>
            <div className="mt-2 flex flex-wrap items-center gap-2">
              <code className="rounded bg-gray-100 dark:bg-gray-800 px-2 py-1 text-xs text-gray-700 dark:text-gray-300 break-all">
                {deployCommand}
              </code>
              <Button variant="secondary" className="text-xs px-2.5 py-1" onClick={copyCommand}>
                {copied ? "已复制" : "复制命令"}
              </Button>
              {versionInfo.manifest_url && (
                <a
                  href={versionInfo.manifest_url}
                  target="_blank"
                  rel="noreferrer"
                  className="text-xs text-brand-600 dark:text-brand-400 hover:underline"
                >
                  查看发布清单 ↗
                </a>
              )}
            </div>
            {versionInfo.update_order && versionInfo.update_order.length > 0 && (
              <div className="mt-2 text-xs text-gray-500 dark:text-gray-400">
                清单更新顺序：{versionInfo.update_order.join(" → ")}
              </div>
            )}
          </details>

          {versionInfo.check_error && (
            <div className="text-xs text-amber-700 dark:text-amber-300 px-1">
              检查更新失败：{versionInfo.check_error}
            </div>
          )}
          {!hasServerUpdate && !hasWebUpdate && !versionInfo.check_error && (
            <div className="text-xs text-gray-500 dark:text-gray-400 px-1">
              当前 Server 与 Web 均已是清单中的最新版本。
            </div>
          )}
        </div>
      ) : null}
    </section>
  );
}
