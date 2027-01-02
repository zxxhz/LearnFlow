// 云端 Web 设置页：一次性配对码、设备列表、同步/推理分开授权与撤销、AI 模式选择。
// 全部走云端租户接口，不依赖桌面客户端在线；桌面离线时 Web 仍可正常使用。
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  api,
  createPairingCode,
  listRelayDevices,
  revokeRelayDevice,
  updateRelayDeviceGrants,
} from "../../lib/api";
import { apiErrorInfo } from "../../lib/apiError";
import type {
  PairingCodeResult,
  RelayAiMode,
  RelayDevice,
  RelayDeviceGrants,
} from "../../lib/types";
import { Badge, Button, ConfirmDialog, Select, Spinner } from "../../components/ui";
import { showToast } from "../../lib/toast";
import { formatSyncTime } from "../../lib/format";
import SyncConflictPanel from "./SyncConflictPanel";

const AI_MODE_META: {
  mode: RelayAiMode;
  icon: string;
  title: string;
  desc: string;
  hint: string;
}[] = [
  {
    mode: "cloud",
    icon: "☁️",
    title: "云端模式（默认）",
    desc: "所有 AI 请求只调用当前账号配置的云端大模型；本地电脑关机或未配对也可使用。",
    hint: "独立可用 · 需配置云端模型 API",
  },
  {
    mode: "local",
    icon: "💻",
    title: "本地节点",
    desc: "只调用已配对、已授予模型推理授权且在线的本机桌面节点；节点离线会直接提示不可用，绝不改发云端。",
    hint: "隐私优先 · 需本机在线且开启推理授权",
  },
  {
    mode: "auto",
    icon: "🔄",
    title: "智能自动",
    desc: "本地推理节点在线时优先本地；否则使用已配置的云端模型。本地调用中断不会静默改发云端。",
    hint: "优先本地 · 离线回退云端",
  },
];

function copyText(text: string): Promise<boolean> {
  return (async () => {
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch {
      /* 回退 execCommand */
    }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      const ok = document.execCommand("copy");
      ta.remove();
      return ok;
    } catch {
      return false;
    }
  })();
}

function deviceGrants(device: RelayDevice): RelayDeviceGrants {
  return {
    sync: Boolean(device.grants?.sync ?? device.sync_granted),
    inference: Boolean(device.grants?.inference ?? device.inference_granted),
  };
}

function formatRemaining(seconds: number): string {
  const m = Math.floor(seconds / 60);
  const s = seconds % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

export default function CloudPairingCard() {
  const qc = useQueryClient();
  const [ttl, setTtl] = useState(600);
  const [pairing, setPairing] = useState<PairingCodeResult | null>(null);
  const [nowTick, setNowTick] = useState(() => Date.now());
  const [revokeTarget, setRevokeTarget] = useState<RelayDevice | null>(null);
  const [actionError, setActionError] = useState("");

  const { data: settings } = useQuery({
    queryKey: ["settings"],
    queryFn: api.settings.get,
    staleTime: 15_000,
  });
  const {
    data: devicesData,
    isLoading: devicesLoading,
    isFetching: devicesFetching,
    refetch: refetchDevices,
    error: devicesError,
  } = useQuery({
    queryKey: ["relay-devices"],
    queryFn: listRelayDevices,
    staleTime: 5_000,
    refetchInterval: 12_000,
    retry: 1,
  });

  useEffect(() => {
    if (!pairing) return;
    const timer = window.setInterval(() => setNowTick(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [pairing]);

  const expiresMs = pairing ? new Date(pairing.expires_at).getTime() : 0;
  const remainingSeconds = pairing
    ? Math.max(0, Math.floor((expiresMs - nowTick) / 1000))
    : 0;

  const createCodeMutation = useMutation({
    mutationFn: (ttlSeconds: number) => createPairingCode(ttlSeconds),
    onSuccess: (result) => {
      setActionError("");
      setPairing(result);
      setNowTick(Date.now());
      showToast("已生成一次性配对码（仅显示本次，请尽快在桌面端输入）");
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setActionError(info.message);
      showToast(`❌ 生成配对码失败：${info.message}`);
    },
  });

  const grantsMutation = useMutation({
    mutationFn: (vars: { deviceId: string; field: "sync" | "inference"; value: boolean }) =>
      updateRelayDeviceGrants(vars.deviceId, { [vars.field]: vars.value }),
    onSuccess: (_result, vars) => {
      setActionError("");
      qc.invalidateQueries({ queryKey: ["relay-devices"] });
      showToast(
        `${vars.field === "inference" ? "模型推理" : "数据同步"}授权已${vars.value ? "开启" : "关闭"}；设备代次已更新`
      );
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setActionError(info.message);
      showToast(`❌ 更新授权失败：${info.message}`);
    },
  });

  const revokeMutation = useMutation({
    mutationFn: (deviceId: string) => revokeRelayDevice(deviceId),
    onSuccess: () => {
      setActionError("");
      setRevokeTarget(null);
      qc.invalidateQueries({ queryKey: ["relay-devices"] });
      showToast("设备已撤销，连接已断开；重新使用需重新配对");
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setActionError(info.message);
      showToast(`❌ 撤销设备失败：${info.message}`);
    },
  });

  const aiMode: RelayAiMode =
    (settings?.preferences?.ai_mode as RelayAiMode | undefined) || "cloud";
  const saveAiModeMutation = useMutation({
    mutationFn: (mode: RelayAiMode) => api.settings.update({ preferences: { ai_mode: mode } }),
    onSuccess: (_data, mode) => {
      setActionError("");
      qc.invalidateQueries({ queryKey: ["settings"] });
      qc.invalidateQueries({ queryKey: ["cloud-capabilities"] });
      showToast(`AI 模式已切换为「${AI_MODE_META.find((m) => m.mode === mode)?.title || mode}」`);
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setActionError(info.message);
      showToast(`❌ 保存 AI 模式失败：${info.message}`);
    },
  });

  const devices = devicesData?.devices ?? [];
  const activeDevices = devices.filter((d) => !d.revoked_at);
  const revokedDevices = devices.filter((d) => Boolean(d.revoked_at));
  const devicesLoadError = devicesError ? apiErrorInfo(devicesError) : null;

  const copyCode = async () => {
    if (!pairing) return;
    const ok = await copyText(pairing.code);
    showToast(ok ? "配对码已复制" : "复制失败，请手动长按选择复制");
  };

  return (
    <>
      <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100 flex items-center gap-2">
              <span>🔗</span> 配对设备与授权
            </h2>
            <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
              在桌面客户端「设置 → 高级与同步设置」输入下方一次性配对码与服务器地址完成配对。
              配对后模型推理与数据同步授权默认关闭，需在此分别显式开启；Web 无需桌面在线即可使用。
            </p>
            <p className="mt-1 text-[11px] text-gray-400 dark:text-gray-500">
              同步范围：课程/正文与版本/批注/知识点/练习与作答/复做/题库与作答/会话消息/画像与误区等 18 个域；
              不同步模型密钥与设置、设备凭据、思维导图、助教待确认记录、代码执行记录、学习时长/用量统计及导入原件附件。
            </p>
          </div>
          <Badge color="blue">设备配对</Badge>
        </div>

        {actionError && (
          <div className="mt-3 rounded-lg border border-red-200 dark:border-red-900/60 bg-red-50 dark:bg-red-950/30 p-2.5 text-xs text-red-700 dark:text-red-300">
            {actionError}
          </div>
        )}

        {/* 一次性配对码 */}
        <div className="mt-4 rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50/70 dark:bg-gray-850/80 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div className="text-sm font-semibold text-gray-900 dark:text-gray-100">签发一次性配对码</div>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                配对码绑定当前账号、单次使用、短时有效；库内只保存哈希，明文仅本次显示。
              </p>
            </div>
            <div className="flex flex-wrap items-center gap-2">
              <Select
                value={String(ttl)}
                onChange={(e) => setTtl(Number(e.target.value))}
                className="!w-auto text-xs py-1.5"
                aria-label="配对码有效期"
              >
                <option value="300">5 分钟</option>
                <option value="600">10 分钟</option>
                <option value="1800">30 分钟</option>
              </Select>
              <Button
                disabled={createCodeMutation.isPending}
                onClick={() => createCodeMutation.mutate(ttl)}
              >
                {createCodeMutation.isPending ? (
                  <>
                    <Spinner className="h-3.5 w-3.5" /> 生成中…
                  </>
                ) : (
                  "生成配对码"
                )}
              </Button>
            </div>
          </div>
          {pairing && (
            <div className="mt-3 rounded-lg border border-brand-200 dark:border-brand-800 bg-white dark:bg-gray-900 p-3">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="min-w-0">
                  <div className="font-mono text-lg font-semibold tracking-wider text-gray-900 dark:text-gray-100 break-all">
                    {pairing.code}
                  </div>
                  <div className="mt-1 text-[11px] text-gray-500 dark:text-gray-400">
                    {remainingSeconds > 0
                      ? `剩余有效时间：${formatRemaining(remainingSeconds)}（到期 ${formatSyncTime(pairing.expires_at)}）`
                      : "配对码已过期，请重新生成"}
                  </div>
                </div>
                <div className="flex shrink-0 items-center gap-2">
                  <Button variant="secondary" className="text-xs" onClick={() => void copyCode()}>
                    复制配对码
                  </Button>
                  <Button
                    variant="ghost"
                    className="text-xs"
                    onClick={() => setPairing(null)}
                  >
                    隐藏
                  </Button>
                </div>
              </div>
            </div>
          )}
        </div>

        {/* 设备列表 */}
        <div className="mt-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100">已配对设备</h3>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                每次授权变更会递增设备代次并立即通知在线设备；关闭推理会取消在途推理。
              </p>
            </div>
            <div className="flex items-center gap-2">
              {devicesFetching && <Spinner className="h-3.5 w-3.5" />}
              <Button
                variant="secondary"
                className="text-xs"
                disabled={devicesFetching}
                onClick={() => void refetchDevices()}
              >
                刷新设备
              </Button>
            </div>
          </div>

          {devicesLoading ? (
            <div className="mt-3 flex items-center gap-2 text-sm text-gray-500 dark:text-gray-400">
              <Spinner className="h-4 w-4" /> 正在读取设备…
            </div>
          ) : devicesLoadError ? (
            <div className="mt-3 rounded-lg border border-red-200 dark:border-red-900/60 bg-red-50 dark:bg-red-950/30 p-3 text-xs text-red-700 dark:text-red-300">
              读取设备失败：{devicesLoadError.message}
            </div>
          ) : devices.length === 0 ? (
            <p className="mt-3 rounded-lg border border-dashed border-gray-200 dark:border-gray-700 p-4 text-xs text-gray-500 dark:text-gray-400">
              还没有配对设备。生成上方配对码后，在本机桌面客户端设置页完成配对。
            </p>
          ) : (
            <div className="mt-3 space-y-3">
              {[...activeDevices, ...revokedDevices].map((device) => {
                const revoked = Boolean(device.revoked_at);
                const grants = deviceGrants(device);
                const pending = grantsMutation.isPending;
                return (
                  <div
                    key={device.device_id}
                    className={`rounded-xl border p-4 ${
                      revoked
                        ? "border-gray-200 dark:border-gray-800 bg-gray-50/50 dark:bg-gray-950/20 opacity-80"
                        : "border-gray-200 dark:border-gray-700 bg-gray-50/70 dark:bg-gray-850/60"
                    }`}
                  >
                    <div className="flex flex-wrap items-start justify-between gap-3">
                      <div className="min-w-0">
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="text-sm font-semibold text-gray-900 dark:text-gray-100">
                            {device.device_name || "未命名设备"}
                          </span>
                          {revoked ? (
                            <Badge color="red">已撤销</Badge>
                          ) : (
                            <Badge color="green">有效</Badge>
                          )}
                          {device.worker_online && !revoked && <Badge color="blue">当前在线</Badge>}
                        </div>
                        <div className="mt-1 flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-gray-500 dark:text-gray-400">
                          <span className="font-mono">{device.device_id}</span>
                          <span>设备代次：{device.auth_gen}</span>
                          {device.paired_at && <span>配对时间：{formatSyncTime(device.paired_at)}</span>}
                          {device.last_seen_at && <span>最近活动：{formatSyncTime(device.last_seen_at)}</span>}
                          {device.revoked_at && <span>撤销时间：{formatSyncTime(device.revoked_at)}</span>}
                        </div>
                      </div>
                      {!revoked && (
                        <Button
                          variant="danger"
                          className="text-xs"
                          disabled={revokeMutation.isPending}
                          onClick={() => setRevokeTarget(device)}
                        >
                          撤销设备
                        </Button>
                      )}
                    </div>

                    <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
                      <label
                        className={`flex items-start justify-between gap-3 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-3 py-2.5 ${
                          revoked ? "opacity-60" : "cursor-pointer"
                        }`}
                      >
                        <span className="min-w-0">
                          <span className="block text-xs font-medium text-gray-800 dark:text-gray-200">
                            💻 模型推理授权
                          </span>
                          <span className="mt-0.5 block text-[11px] text-gray-500 dark:text-gray-400">
                            允许云端把 AI 生成/答疑请求下发到该设备执行（本地节点模式/自动模式）。
                          </span>
                        </span>
                        <input
                          type="checkbox"
                          className="mt-1 h-4 w-4 shrink-0 rounded border-gray-300 text-brand-600 focus:ring-brand-500"
                          checked={grants.inference}
                          disabled={revoked || pending}
                          onChange={(e) =>
                            grantsMutation.mutate({
                              deviceId: device.device_id,
                              field: "inference",
                              value: e.target.checked,
                            })
                          }
                        />
                      </label>
                      <label
                        className={`flex items-start justify-between gap-3 rounded-lg border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 px-3 py-2.5 ${
                          revoked ? "opacity-60" : "cursor-pointer"
                        }`}
                      >
                        <span className="min-w-0">
                          <span className="block text-xs font-medium text-gray-800 dark:text-gray-200">
                            🔄 数据同步授权
                          </span>
                          <span className="mt-0.5 block text-[11px] text-gray-500 dark:text-gray-400">
                            允许该设备通过加密长连接执行学习数据双向同步（lf-sync/1）。
                          </span>
                        </span>
                        <input
                          type="checkbox"
                          className="mt-1 h-4 w-4 shrink-0 rounded border-gray-300 text-brand-600 focus:ring-brand-500"
                          checked={grants.sync}
                          disabled={revoked || pending}
                          onChange={(e) =>
                            grantsMutation.mutate({
                              deviceId: device.device_id,
                              field: "sync",
                              value: e.target.checked,
                            })
                          }
                        />
                      </label>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>

        {/* AI 模式选择 */}
        <div className="mt-5 rounded-xl border border-gray-100 dark:border-gray-800 bg-gray-50/70 dark:bg-gray-850/80 p-4">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <div className="text-sm font-semibold text-gray-900 dark:text-gray-100">🤖 AI 执行模式</div>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                保存到当前账号的租户设置，决定 AI 请求优先由云端模型还是已授权本地节点处理。
              </p>
            </div>
            {saveAiModeMutation.isPending && <Spinner className="h-3.5 w-3.5" />}
          </div>
          <div className="mt-3 grid grid-cols-1 gap-3 md:grid-cols-3">
            {AI_MODE_META.map((meta) => {
              const active = aiMode === meta.mode;
              return (
                <button
                  key={meta.mode}
                  type="button"
                  disabled={saveAiModeMutation.isPending}
                  onClick={() => {
                    if (active) return;
                    saveAiModeMutation.mutate(meta.mode);
                  }}
                  className={`rounded-xl border p-3 text-left transition ${
                    active
                      ? "border-brand-500 bg-brand-50/50 ring-2 ring-brand-500/20 dark:border-brand-500 dark:bg-brand-950/30"
                      : "border-gray-200 bg-white hover:border-gray-300 dark:border-gray-700 dark:bg-gray-900 dark:hover:border-gray-600"
                  } disabled:opacity-60`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-sm font-medium text-gray-900 dark:text-gray-100">
                      {meta.icon} {meta.title}
                    </span>
                    <input
                      type="radio"
                      readOnly
                      checked={active}
                      className="text-brand-600"
                      aria-label={meta.title}
                    />
                  </div>
                  <p className="mt-1.5 text-xs leading-relaxed text-gray-500 dark:text-gray-400">
                    {meta.desc}
                  </p>
                  <p className="mt-2 text-[11px] text-gray-400 dark:text-gray-500">{meta.hint}</p>
                </button>
              );
            })}
          </div>
        </div>
      </section>

      <SyncConflictPanel
        localLabel="云端当前版本"
        remoteLabel="设备/本地版本"
        title="云端同步冲突"
        description="桌面设备同步时若与云端同时修改同一内容，会保留两份并在此展示。请对照云端当前版本与设备版本，选择保留其中一份或编辑合并正文后提交；提交结果会在设备下次同步时下发。"
      />

      <ConfirmDialog
        open={revokeTarget !== null}
        title="撤销设备"
        message={`确定撤销设备「${revokeTarget?.device_name || revokeTarget?.device_id || ""}」？撤销后该设备立即断开连接，模型推理与数据同步授权全部失效；重新使用需要生成新配对码重新配对。`}
        confirmText="确认撤销"
        onCancel={() => setRevokeTarget(null)}
        onConfirm={() => {
          if (revokeTarget) revokeMutation.mutate(revokeTarget.device_id);
        }}
      />
    </>
  );
}
