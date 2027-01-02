// 应用内自动更新：桌面壳桥接由 @platform-bridge 按构建目标提供；
// 云端 Web 构建解析到无桌面依赖的 browser 实现，桌面壳外（浏览器/局域网）返回 null。
import {
  isDesktopShell,
  relaunchApp as platformRelaunchApp,
  tauriSelfUpdate as platformTauriSelfUpdate,
} from "@platform-bridge";
import { api } from "./api";
import { notify } from "./notify";

export function isTauri(): boolean {
  return isDesktopShell();
}

let lastOpenUrl = "";
let lastOpenTime = 0;

/** 打开外部链接：优先委托后端在操作系统默认浏览器中打开；若失败则兜底使用 window.open */
export async function openExternalUrl(url: string): Promise<boolean> {
  const now = Date.now();
  if (url === lastOpenUrl && now - lastOpenTime < 1000) {
    return true;
  }
  lastOpenUrl = url;
  lastOpenTime = now;

  let opened = false;
  try {
    const res = await api.system.openUrl(url);
    if (res && res.ok) {
      opened = true;
    }
  } catch (err) {
    console.warn("api.system.openUrl failed:", err);
  }

  if (!opened) {
    try {
      window.open(url, "_blank", "noopener,noreferrer");
      opened = true;
    } catch (err) {
      console.warn("window.open failed:", err);
    }
  }
  return opened;
}

export async function tauriSelfUpdate(
  onProgress?: (downloaded: number, total: number | null) => void
): Promise<{ version: string } | null> {
  if (!isTauri()) return null;
  return platformTauriSelfUpdate(onProgress);
}

export async function relaunchApp(): Promise<void> {
  await platformRelaunchApp();
}

export interface MirrorUpdateProgress {
  phase: "starting" | "downloading" | "ready" | "installing";
  percent: number | null;
  speed_mb?: number;
  message?: string;
}

/**
 * 软件内走国内/自定义镜像源加速极速下载并自动静默安装重启
 *
 * - signal：用户关闭更新弹窗（"稍后"）时中止下载流，后端停止下载，不再被动重启
 * - 流意外干净结束（无 installing/error 事件）时按完成处理，绝不悬挂 Promise
 */
export async function inAppMirrorUpdate(
  version: string,
  acceleratedUrl: string | undefined,
  onProgress: (p: MirrorUpdateProgress) => void,
  signal?: AbortSignal
): Promise<void> {
  return new Promise<void>((resolve, reject) => {
    let settled = false;
    const settle = (err?: Error) => {
      if (settled) return;
      settled = true;
      if (err) reject(err);
      else resolve();
    };
    const ctrl = new AbortController();
    const onAbort = () => ctrl.abort();
    signal?.addEventListener("abort", onAbort, { once: true });

    api.update
      .inAppInstallSSE(
        version,
        acceleratedUrl,
        (ev) => {
          if (ev.type === "start") {
            onProgress({ phase: "starting", percent: 0, message: ev.message });
          } else if (ev.type === "progress") {
            onProgress({
              phase: "downloading",
              percent: ev.percent ?? null,
              speed_mb: ev.speed_mb,
            });
          } else if (ev.type === "ready") {
            onProgress({ phase: "ready", percent: 100, message: ev.message });
          } else if (ev.type === "installing") {
            onProgress({ phase: "installing", percent: 100, message: ev.message });
            settle();
          } else if (ev.type === "error") {
            if (settled) {
              // 迟到的 error（Promise 已因 installing/流结束定格）：不能静默吞掉——
              // 否则唤起安装包失败时 UI 永久卡在"正在打开安装包"且用户毫不知情
              console.warn("更新流在完成后报告错误:", ev.detail);
              notify("应用内更新未完成", ev.detail || "启动安装程序失败，请到发布页手动下载安装包。");
              return;
            }
            settle(new Error(ev.detail || "下载安装更新失败"));
          }
        },
        ctrl.signal
      )
      .then(() => {
        // 流正常结束但没有 installing 事件（后端生成器提前取消等）：
        // 视为完成，避免上层 await 永久悬挂
        settle();
      })
      .catch((err) => {
        if (signal?.aborted) {
          // 用户主动取消：静默结束（不报错，不触发重试）
          settle();
          return;
        }
        settle(err instanceof Error ? err : new Error(String(err)));
      })
      .finally(() => {
        signal?.removeEventListener("abort", onAbort);
      });
  });
}
