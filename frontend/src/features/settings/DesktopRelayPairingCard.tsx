// 桌面本机管理员设置：配对码 + 服务器地址配对、连接/授权状态、手动/自动同步、
// 换账号/服务器显式确认（不自动合入新账号）与同步冲突处理。
// 仅由桌面壳（local_admin）渲染；局域网/本机浏览器不展示、不调用这些管理接口。
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  claimRelayPairing,
  getRelayPairingStatus,
  refreshRelayPairing,
  runRelaySync,
  unpairRelayDevice,
  updateRelayConfig,
} from "../../lib/api";
import { apiErrorInfo } from "../../lib/apiError";
import type { RelayAiMode, RelayConfig, SyncRunResult } from "../../lib/types";
import { Badge, Button, ConfirmDialog, Input, Spinner } from "../../components/ui";
import { showToast } from "../../lib/toast";
import { formatSyncTime } from "../../lib/format";
import SyncConflictPanel from "./SyncConflictPanel";



const AI_MODE_OPTIONS: { mode: RelayAiMode; label: string; desc: string }[] = [
  { mode: "cloud", label: "云端模式", desc: "使用云端服务端模型" },
  { mode: "local", label: "本地节点", desc: "仅使用本机推理，离线不转云" },
  { mode: "auto", label: "智能自动", desc: "本地在线优先本地，否则云端" },
];

function normalizeUrl(url: string): string {
  return (url || "").trim().replace(/\/+$/, "");
}

function statusLabel(status?: string): { text: string; color: "gray" | "green" | "amber" | "red" } {
  switch (status) {
    case "connected":
      return { text: "已连接", color: "green" };
    case "connecting":
      return { text: "连接中 / 重试中", color: "amber" };
    case "error":
      return { text: "连接失败", color: "red" };
    default:
      return { text: "未连接", color: "gray" };
  }
}

export default function DesktopRelayPairingCard() {
  const qc = useQueryClient();
  const [serverUrl, setServerUrl] = useState("");
  const [pairingCode, setPairingCode] = useState("");
  const [deviceName, setDeviceName] = useState("");
  const [confirmClaim, setConfirmClaim] = useState<{
    pairing_code: string;
    server_url: string;
    device_name?: string;
  } | null>(null);
  const [confirmUnpair, setConfirmUnpair] = useState(false);
  const [pendingSyncConfirm, setPendingSyncConfirm] = useState(false);
  const [actionError, setActionError] = useState("");
  const [switchNotice, setSwitchNotice] = useState("");
  const [syncResult, setSyncResult] = useState<SyncRunResult | null>(null);
  const [syncError, setSyncError] = useState("");

  const {
    data: pairingData,
    isLoading,
    isFetching,
    refetch,
    error: statusError,
  } = useQuery({
    queryKey: ["relay-pairing-status"],
    queryFn: getRelayPairingStatus,
    refetchInterval: 4_000,
    staleTime: 2_000,
    retry: 1,
  });

  const cfg: RelayConfig | undefined = pairingData?.status;
  const paired = Boolean(cfg?.paired);
  const grants = {
    sync: Boolean(cfg?.grants?.sync),
    inference: Boolean(cfg?.grants?.inference),
  };
  const conn = statusLabel(cfg?.status);
  const identityId = pairingData?.device_identity?.device_id || cfg?.device_id || "";

  useEffect(() => {
    if (!cfg) return;
    setServerUrl((prev) => {
      if (prev) return prev;
      return cfg.server_url || "";
    });
    setDeviceName((prev) => prev || cfg.device_name || "");
  }, [cfg]);

  const claimMutation = useMutation({
    mutationFn: (vars: { pairing_code: string; server_url: string; device_name?: string }) =>
      claimRelayPairing(vars),
    onSuccess: (result, vars) => {
      setActionError("");
      setConfirmClaim(null);
      setPairingCode("");
      const prevPaired = Boolean(cfg?.paired);
      const prevAccount = cfg?.account?.id || "";
      const prevServer = normalizeUrl(cfg?.server_url || "");
      const nextAccount = result.account?.id || "";
      const nextServer = normalizeUrl(result.server_url || vars.server_url);
      if (
        prevPaired &&
        ((prevAccount && nextAccount && prevAccount !== nextAccount) ||
          (prevServer && nextServer && prevServer !== nextServer))
      ) {
        setSwitchNotice(
          "已切换到新的账号或服务器。本机学习数据不会自动合入新账号：请在下方手动同步时明确确认；如原账号还有未处理冲突，需先切回原账号处理。"
        );
      } else {
        setSwitchNotice("");
      }
      qc.invalidateQueries({ queryKey: ["relay-pairing-status"] });
      qc.invalidateQueries({ queryKey: ["relay-config"] });
      qc.invalidateQueries({ queryKey: ["relay-status"] });
      showToast(
        "✅ 配对成功。模型推理与数据同步授权默认关闭，请到 Web 设置页分别开启后再同步"
      );
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setConfirmClaim(null);
      setActionError(info.message);
      showToast(`❌ 配对失败：${info.message}`);
    },
  });

  const refreshMutation = useMutation({
    mutationFn: refreshRelayPairing,
    onSuccess: (result) => {
      setActionError("");
      qc.invalidateQueries({ queryKey: ["relay-pairing-status"] });
      qc.invalidateQueries({ queryKey: ["relay-config"] });
      if (result.refresh && result.refresh.paired === false) {
        const detail = result.refresh.detail || "配对已失效（可能已被撤销或账号代次变化）";
        setActionError(detail);
        showToast(`⚠️ ${detail}`);
      } else {
        showToast("已刷新配对与授权状态");
      }
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setActionError(info.message);
      showToast(`❌ 刷新状态失败：${info.message}`);
    },
  });

  const unpairMutation = useMutation({
    mutationFn: async () => {
      const result = await unpairRelayDevice();
      // 解除配对后停止连接，避免留下“未配对但仍在重连”的错误状态
      try {
        await updateRelayConfig({ enabled: false });
      } catch {
        /* 停止失败不影响本地解除结果 */
      }
      return result;
    },
    onSuccess: () => {
      setActionError("");
      setConfirmUnpair(false);
      setSwitchNotice("");
      setSyncResult(null);
      setSyncError("");
      qc.invalidateQueries({ queryKey: ["relay-pairing-status"] });
      qc.invalidateQueries({ queryKey: ["relay-config"] });
      qc.invalidateQueries({ queryKey: ["relay-status"] });
      showToast("已解除本机配对（云端设备记录仍在，如需彻底撤销请在 Web 设置页操作）");
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setConfirmUnpair(false);
      setActionError(info.message);
      showToast(`❌ 解除配对失败：${info.message}`);
    },
  });

  const autoSyncMutation = useMutation({
    mutationFn: (enabled: boolean) => updateRelayConfig({ auto_sync: enabled }),
    onSuccess: (_cfg, enabled) => {
      setActionError("");
      qc.invalidateQueries({ queryKey: ["relay-pairing-status"] });
      qc.invalidateQueries({ queryKey: ["relay-config"] });
      showToast(enabled ? "已开启自动同步" : "已关闭自动同步（仍可手动同步）");
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setActionError(info.message);
      showToast(`❌ 更新自动同步失败：${info.message}`);
    },
  });

  const aiModeMutation = useMutation({
    mutationFn: (mode: RelayAiMode) => updateRelayConfig({ ai_mode: mode }),
    onSuccess: (_cfg, mode) => {
      setActionError("");
      qc.invalidateQueries({ queryKey: ["relay-pairing-status"] });
      qc.invalidateQueries({ queryKey: ["relay-config"] });
      showToast(`本机 AI 模式已切换为 ${AI_MODE_OPTIONS.find((m) => m.mode === mode)?.label || mode}`);
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setActionError(info.message);
      showToast(`❌ 保存 AI 模式失败：${info.message}`);
    },
  });

  const syncMutation = useMutation({
    mutationFn: (vars: { confirmAccountChange: boolean }) =>
      runRelaySync("both", vars.confirmAccountChange),
    onSuccess: (result) => {
      setSyncError("");
      setSyncResult(result);
      setPendingSyncConfirm(false);
      const counts = result.counts || {};
      showToast(
        `✅ 双向同步完成：写入 ${counts.written ?? 0}，删除 ${counts.deleted ?? 0}，冲突 ${counts.conflicts ?? 0}，已解决 ${counts.resolutions ?? 0}`
      );
      qc.invalidateQueries({ queryKey: ["relay-pairing-status"] });
      qc.invalidateQueries({ queryKey: ["relay-config"] });
      qc.invalidateQueries({ queryKey: ["relay-status"] });
      qc.invalidateQueries({ queryKey: ["sync-conflicts"] });
      qc.invalidateQueries({ queryKey: ["courses"] });
      qc.invalidateQueries({ queryKey: ["banks"] });
    },
    onError: (err, vars) => {
      const info = apiErrorInfo(err);
      if (info.code === "SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM" && !vars.confirmAccountChange) {
        setPendingSyncConfirm(true);
        return;
      }
      if (info.code === "SYNC_UNRESOLVED_CONFLICTS") {
        setSyncError(info.message);
        showToast(`⚠️ ${info.message}`);
        qc.invalidateQueries({ queryKey: ["sync-conflicts"] });
        return;
      }
      setSyncError(info.message);
      showToast(`❌ 同步失败：${info.message}`);
    },
  });

  const beginClaim = () => {
    setActionError("");
    const code = pairingCode.trim();
    const url = serverUrl.trim();
    if (!code) {
      setActionError("请输入配对码");
      return;
    }
    if (!url) {
      setActionError("请输入服务器地址");
      return;
    }
    const payload = {
      pairing_code: code,
      server_url: url,
      ...(deviceName.trim() ? { device_name: deviceName.trim() } : {}),
    };
    if (paired) {
      setConfirmClaim(payload);
    } else {
      claimMutation.mutate(payload);
    }
  };

  const beginSync = () => {
    setSyncError("");
    syncMutation.mutate({ confirmAccountChange: false });
  };

  if (isLoading) {
    return (
      <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <div className="flex items-center gap-2 text-sm text-gray-500 dark:text-gray-400">
          <Spinner className="h-4 w-4" /> 正在读取配对与连接状态…
        </div>
      </section>
    );
  }

  if (statusError && !pairingData) {
    const info = apiErrorInfo(statusError);
    return (
      <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100">设备配对与同步</h2>
        <p className="mt-2 text-xs text-red-600 dark:text-red-400">
          读取本机配对状态失败：{info.message}
        </p>
        <Button variant="secondary" className="mt-3 text-xs" onClick={() => void refetch()}>
          重试
        </Button>
      </section>
    );
  }

  const syncDisabledReason = !paired
    ? "请先完成配对"
    : !grants.sync
    ? "设备尚未获得数据同步授权，请到 Web 设置页开启"
    : cfg?.status !== "connected"
    ? "尚未连接到云端服务器"
    : cfg?.sync_protocol !== "lf-sync/1"
    ? "尚未协商同步协议 lf-sync/1"
    : "";

  return (
    <>
      <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100 flex items-center gap-2">
              <span>☁️</span> 设备配对与同步
            </h2>
            <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
              使用 Web 设置页签发的一次性配对码绑定本机；配对后需在 Web 端分别开启模型推理与数据同步授权。
              本机不保存账号访问密钥，设备密钥仅保存在本机固定设备身份文件中。
            </p>
          </div>
          <Badge color={conn.color}>{conn.text}</Badge>
        </div>

        {actionError && (
          <div className="mt-3 rounded-lg border border-red-200 dark:border-red-900/60 bg-red-50 dark:bg-red-950/30 p-2.5 text-xs text-red-700 dark:text-red-300">
            {actionError}
          </div>
        )}
        {switchNotice && (
          <div className="mt-3 rounded-lg border border-amber-200 dark:border-amber-900/60 bg-amber-50 dark:bg-amber-950/30 p-2.5 text-xs text-amber-800 dark:text-amber-300">
            ⚠️ {switchNotice}
          </div>
        )}

        {/* 连接与配对状态 */}
        <div className="mt-4 grid grid-cols-1 gap-3 rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50/70 dark:bg-gray-850/80 p-4 sm:grid-cols-2 lg:grid-cols-4">
          <div>
            <div className="text-[11px] text-gray-400 dark:text-gray-500">配对账号</div>
            <div className="mt-0.5 text-sm font-medium text-gray-800 dark:text-gray-200">
              {paired ? cfg?.account?.name || cfg?.account?.id || "已配对" : "未配对"}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-gray-400 dark:text-gray-500">服务器地址</div>
            <div className="mt-0.5 truncate text-sm font-medium text-gray-800 dark:text-gray-200" title={cfg?.server_url || ""}>
              {cfg?.server_url || "—"}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-gray-400 dark:text-gray-500">本机固定设备</div>
            <div className="mt-0.5 truncate text-xs font-mono text-gray-700 dark:text-gray-300" title={identityId}>
              {cfg?.device_name ? `${cfg.device_name} · ` : ""}
              {identityId || "—"}
            </div>
          </div>
          <div>
            <div className="text-[11px] text-gray-400 dark:text-gray-500">上次同步时间</div>
            <div className="mt-0.5 text-sm font-medium text-gray-800 dark:text-gray-200">
              {cfg?.last_sync_at ? formatSyncTime(cfg.last_sync_at) : "尚未同步"}
            </div>
          </div>
          <div className="sm:col-span-2 lg:col-span-4 flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-gray-500 dark:text-gray-400">
            <span>
              设备代次：{paired ? cfg?.device_gen ?? 0 : "—"}
              {cfg?.paired_at ? ` · 配对时间 ${formatSyncTime(cfg.paired_at)}` : ""}
            </span>
            <span>
              模型推理授权：
              {paired ? (
                grants.inference ? (
                  <span className="font-medium text-green-600 dark:text-green-400">已开启</span>
                ) : (
                  <span className="font-medium text-amber-600 dark:text-amber-400">未开启</span>
                )
              ) : (
                "—"
              )}
            </span>
            <span>
              数据同步授权：
              {paired ? (
                grants.sync ? (
                  <span className="font-medium text-green-600 dark:text-green-400">已开启</span>
                ) : (
                  <span className="font-medium text-amber-600 dark:text-amber-400">未开启</span>
                )
              ) : (
                "—"
              )}
            </span>
            {cfg?.latency_ms != null && <span>延迟：{cfg.latency_ms} ms</span>}
            {cfg?.sync_protocol && <span>同步协议：{cfg.sync_protocol}</span>}
            {cfg?.node_protocol && <span>节点协议：{cfg.node_protocol}</span>}
          </div>
        </div>
        {cfg?.last_error && (
          <div className="mt-3 rounded-lg border border-red-200 dark:border-red-900/60 bg-red-50 dark:bg-red-950/30 p-2.5 text-xs text-red-700 dark:text-red-300">
            连接错误：{cfg.last_error}
          </div>
        )}
        {paired && !grants.sync && (
          <div className="mt-3 rounded-lg border border-amber-200 dark:border-amber-900/60 bg-amber-50 dark:bg-amber-950/30 p-2.5 text-xs text-amber-800 dark:text-amber-300">
            本机已配对但尚未获得数据同步授权：请到 Web 设置页「配对设备与授权」中开启本设备的「数据同步授权」，
            然后点击下方「刷新授权状态」。
          </div>
        )}

        {/* 配对表单 */}
        <div className="mt-4 rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50/70 dark:bg-gray-850/80 p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                {paired ? "重新配对 / 更换账号或服务器" : "使用配对码配对"}
              </div>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                在 Web 设置页生成一次性配对码，填写服务器地址后配对；重新配对会重置本机授权状态，
                不会自动把本机数据合入新账号。
              </p>
            </div>
            <div className="flex items-center gap-2">
              {isFetching && <Spinner className="h-3.5 w-3.5" />}
              <Button
                variant="secondary"
                className="text-xs"
                disabled={refreshMutation.isPending}
                onClick={() => refreshMutation.mutate()}
              >
                {refreshMutation.isPending ? "刷新中…" : "刷新授权状态"}
              </Button>
              {paired && (
                <Button
                  variant="secondary"
                  className="text-xs"
                  disabled={unpairMutation.isPending}
                  onClick={() => setConfirmUnpair(true)}
                >
                  解除本机配对
                </Button>
              )}
            </div>
          </div>
          <div className="grid grid-cols-1 gap-3 md:grid-cols-3">
            <div>
              <label className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-300">
                服务器地址 <span className="text-red-500">*</span>
              </label>
              <Input
                type="text"
                value={serverUrl}
                onChange={(e) => setServerUrl(e.target.value)}
                placeholder="https://hub.example.com 或 http://1.2.3.4:8421"
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-300">
                一次性配对码 <span className="text-red-500">*</span>
              </label>
              <Input
                type="text"
                value={pairingCode}
                onChange={(e) => setPairingCode(e.target.value)}
                placeholder="lfp_…"
                autoComplete="off"
              />
            </div>
            <div>
              <label className="mb-1 block text-xs font-medium text-gray-700 dark:text-gray-300">
                设备名称（可选）
              </label>
              <Input
                type="text"
                value={deviceName}
                onChange={(e) => setDeviceName(e.target.value)}
                placeholder="例如：书房电脑"
                maxLength={120}
              />
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button
              disabled={claimMutation.isPending || !pairingCode.trim() || !serverUrl.trim()}
              onClick={beginClaim}
            >
              {claimMutation.isPending ? (
                <>
                  <Spinner className="h-3.5 w-3.5" /> 配对中…
                </>
              ) : paired ? (
                "重新配对"
              ) : (
                "配对"
              )}
            </Button>
            <span className="text-[11px] text-gray-400 dark:text-gray-500">
              配对成功后授权默认关闭，请到 Web 设置页开启对应授权。
            </span>
          </div>
        </div>

        {/* 自动 / 手动同步 */}
        <div className="mt-4 rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50/70 dark:bg-gray-850/80 p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <div className="text-sm font-semibold text-gray-900 dark:text-gray-100">数据同步</div>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                使用 lf-sync/1 三方合并协议：仅一侧变化自动快进，双方冲突保留两份待处理；
                不覆盖未同步修改。切换账号或服务器后不会自动合入新账号。
              </p>
              <p className="mt-0.5 text-[11px] text-gray-400 dark:text-gray-500">
                同步 18 个学习域（课程/正文/批注/练习/题库/会话/画像等）；不同步设置与模型密钥、设备凭据、
                思维导图、助教待确认记录、代码执行记录、学习时长/用量统计及导入原件附件。
              </p>
            </div>
            <label className="flex shrink-0 items-center gap-2 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-3 py-2 text-xs text-gray-700 dark:text-gray-300">
              <input
                type="checkbox"
                className="h-4 w-4 rounded border-gray-300 text-brand-600 focus:ring-brand-500"
                checked={Boolean(cfg?.auto_sync)}
                disabled={autoSyncMutation.isPending}
                onChange={(e) => autoSyncMutation.mutate(e.target.checked)}
              />
              自动同步
            </label>
          </div>

          {syncDisabledReason && (
            <div className="rounded-lg border border-amber-200 dark:border-amber-900/60 bg-amber-50 dark:bg-amber-950/30 p-2.5 text-xs text-amber-800 dark:text-amber-300">
              {syncDisabledReason}
            </div>
          )}
          {syncError && (
            <div className="rounded-lg border border-red-200 dark:border-red-900/60 bg-red-50 dark:bg-red-950/30 p-2.5 text-xs text-red-700 dark:text-red-300">
              {syncError}
            </div>
          )}
          {syncResult && (
            <div className="rounded-lg border border-green-200 dark:border-green-900/60 bg-green-50 dark:bg-green-950/30 p-2.5 text-xs text-green-700 dark:text-green-300">
              上次同步结果：写入 {syncResult.counts?.written ?? 0} · 删除{" "}
              {syncResult.counts?.deleted ?? 0} · 新增冲突{" "}
              {syncResult.counts?.conflicts ?? 0} · 已处理{" "}
              {syncResult.counts?.resolutions ?? 0}
              {syncResult.cursor ? ` · 游标 ${syncResult.cursor}` : ""}
            </div>
          )}

          <Button
            className="w-full text-xs"
            disabled={Boolean(syncDisabledReason) || syncMutation.isPending}
            onClick={beginSync}
          >
            {syncMutation.isPending ? <><Spinner className="h-3.5 w-3.5" /> 同步中…</> : "双向同步"}
          </Button>
        </div>

        {/* 本机 AI 偏好（保留旧设置入口，与 Web 账号级 AI 模式互不替代） */}
        <div className="mt-4 rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50/70 dark:bg-gray-850/80 p-4">
          <div className="text-sm font-semibold text-gray-900 dark:text-gray-100">本机 AI 偏好</div>
          <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
            仅保存本机配置；云端账号的 AI 执行模式（cloud/local/auto）以 Web 设置页保存的租户设置为准。
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            {AI_MODE_OPTIONS.map((opt) => {
              const active = (cfg?.ai_mode || "cloud") === opt.mode;
              return (
                <button
                  key={opt.mode}
                  type="button"
                  disabled={aiModeMutation.isPending}
                  onClick={() => {
                    if (!active) aiModeMutation.mutate(opt.mode);
                  }}
                  title={opt.desc}
                  className={`rounded-lg border px-3 py-1.5 text-xs transition ${
                    active
                      ? "border-brand-500 bg-brand-50 text-brand-700 dark:border-brand-500 dark:bg-brand-950/40 dark:text-brand-300"
                      : "border-gray-200 bg-white text-gray-600 hover:border-gray-300 dark:border-gray-700 dark:bg-gray-900 dark:text-gray-300"
                  } disabled:opacity-60`}
                >
                  {opt.label}
                </button>
              );
            })}
          </div>
        </div>
      </section>

      {paired && (
        <SyncConflictPanel
          localLabel="本机版本"
          remoteLabel="云端版本"
          title="本机同步冲突"
          description="本机与云端同时修改同一内容时保留两份。请对照本机版本与云端版本，选择保留其中一份或编辑合并正文后提交；处理结果会先在本机生效，下次同步自动上传。"
        />
      )}

      <ConfirmDialog
        open={confirmClaim !== null}
        title="确认重新配对"
        message="重新配对会切换本机当前绑定的账号或服务器，并重置模型推理/数据同步授权。本机学习数据不会自动合入新账号；后续手动同步时仍需再次确认，如原账号还有未处理冲突需先切回原账号处理。确定继续？"
        confirmText="确认重新配对"
        onCancel={() => setConfirmClaim(null)}
        onConfirm={() => {
          if (confirmClaim) claimMutation.mutate(confirmClaim);
        }}
      />
      <ConfirmDialog
        open={confirmUnpair}
        title="解除本机配对"
        message="解除后本机将停止连接云端，模型推理与数据同步授权在本机失效；固定设备身份保留。云端设备记录不会自动撤销，如需彻底撤销请在 Web 设置页操作。确定解除？"
        confirmText="解除配对"
        onCancel={() => setConfirmUnpair(false)}
        onConfirm={() => unpairMutation.mutate()}
      />
      <ConfirmDialog
        open={pendingSyncConfirm}
        title="同步账号或服务器已更换"
        message="本机同步元数据仍绑定旧账号/服务器。继续会清空旧账号在本机的同步基准、游标与冲突记录（如有未解决冲突会被阻止），并把本机当前学习数据合入新账号。系统不会自动合入新账号，必须由你明确确认。确定继续？"
        confirmText="确认切换并同步"
        onCancel={() => setPendingSyncConfirm(false)}
        onConfirm={() => {
          if (pendingSyncConfirm) {
            setPendingSyncConfirm(false);
            syncMutation.mutate({ confirmAccountChange: true });
          }
        }}
      />
    </>
  );
}
