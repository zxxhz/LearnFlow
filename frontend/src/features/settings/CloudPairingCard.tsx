// 云端 Web 设置页：设备列表、数据同步授权与撤销、同步冲突。
// 全部走云端租户接口，不依赖桌面客户端在线；桌面离线时 Web 仍可正常使用。
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  listRelayDevices,
  revokeRelayDevice,
  updateRelayDeviceGrants,
} from "../../lib/api";
import { apiErrorInfo } from "../../lib/apiError";
import type { RelayDevice } from "../../lib/types";
import { Badge, Button, ConfirmDialog, Spinner } from "../../components/ui";
import { showToast } from "../../lib/toast";
import { formatSyncTime } from "../../lib/format";
import SyncConflictPanel from "./SyncConflictPanel";

export default function CloudPairingCard() {
  const qc = useQueryClient();
  const [revokeTarget, setRevokeTarget] = useState<RelayDevice | null>(null);
  const [actionError, setActionError] = useState("");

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

  const grantsMutation = useMutation({
    mutationFn: (vars: { deviceId: string; value: boolean }) =>
      updateRelayDeviceGrants(vars.deviceId, { sync: vars.value }),
    onSuccess: (_result, vars) => {
      setActionError("");
      qc.invalidateQueries({ queryKey: ["relay-devices"] });
      showToast(`数据同步授权已${vars.value ? "开启" : "关闭"}；设备代次已更新`);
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
      showToast("设备已撤销，连接已断开；重新使用需重新绑定");
    },
    onError: (err) => {
      const info = apiErrorInfo(err);
      setActionError(info.message);
      showToast(`❌ 撤销设备失败：${info.message}`);
    },
  });

  const devices = devicesData?.devices ?? [];
  const activeDevices = devices.filter((d) => !d.revoked_at);
  const revokedDevices = devices.filter((d) => Boolean(d.revoked_at));
  const devicesLoadError = devicesError ? apiErrorInfo(devicesError) : null;

  return (
    <>
      <section className="mt-4 rounded-xl border border-gray-200 dark:border-gray-700 bg-white dark:bg-gray-900 p-6">
        <div className="flex flex-wrap items-start justify-between gap-3">
          <div>
            <h2 className="text-base font-semibold text-gray-900 dark:text-gray-100 flex items-center gap-2">
              <span>🔗</span> 配对设备与授权
            </h2>
            <p className="mt-1 text-xs text-gray-500 dark:text-gray-400">
              在桌面客户端「设置 → 高级与同步设置」填写服务器地址与管理后台生成的访问密钥即可直接绑定；
              绑定后默认开启数据同步。网页端始终使用上方配置的云端模型，不借用桌面端运行。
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

        {/* 设备列表 */}
        <div className="mt-5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div>
              <h3 className="text-sm font-semibold text-gray-900 dark:text-gray-100">已绑定设备</h3>
              <p className="mt-0.5 text-xs text-gray-500 dark:text-gray-400">
                每次授权变更会递增设备代次并立即通知在线设备；网页端始终使用上方配置的云端模型，不借用桌面端运行。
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
              还没有绑定设备。在桌面客户端设置页填写服务器地址与访问密钥即可直接绑定。
            </p>
          ) : (
            <div className="mt-3 space-y-3">
              {[...activeDevices, ...revokedDevices].map((device) => {
                const revoked = Boolean(device.revoked_at);
                const syncGranted = Boolean(device.grants?.sync ?? device.sync_granted);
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

                    <div className="mt-3 grid grid-cols-1 gap-2">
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
                          checked={syncGranted}
                          disabled={revoked || pending}
                          onChange={(e) =>
                            grantsMutation.mutate({
                              deviceId: device.device_id,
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
        message={`确定撤销设备「${revokeTarget?.device_name || revokeTarget?.device_id || ""}」？撤销后该设备立即断开连接，数据同步授权失效；重新使用需要在桌面客户端用访问密钥重新绑定。`}
        confirmText="确认撤销"
        onCancel={() => setRevokeTarget(null)}
        onConfirm={() => {
          if (revokeTarget) revokeMutation.mutate(revokeTarget.device_id);
        }}
      />
    </>
  );
}
