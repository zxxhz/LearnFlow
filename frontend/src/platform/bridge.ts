// 桌面壳平台实现：仅桌面构建使用（云端构建通过 Vite alias 指向 bridge.web.ts）

export function isDesktopShell(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window;
}

export async function tauriSelfUpdate(
  onProgress?: (downloaded: number, total: number | null) => void
): Promise<{ version: string } | null> {
  if (!isDesktopShell()) return null;
  const { check } = await import("@tauri-apps/plugin-updater");
  const update = await check();
  if (!update) return null;
  let downloaded = 0;
  let total: number | null = null;
  await update.downloadAndInstall((event) => {
    if (event.event === "Started") {
      total = event.data.contentLength ?? null;
      onProgress?.(0, total);
    } else if (event.event === "Progress") {
      downloaded += event.data.chunkLength;
      onProgress?.(downloaded, total);
    } else if (event.event === "Finished") {
      onProgress?.(total ?? downloaded, total);
    }
  });
  return { version: update.version };
}

export async function relaunchApp(): Promise<void> {
  if (!isDesktopShell()) return;
  const { relaunch } = await import("@tauri-apps/plugin-process");
  await relaunch();
}

export async function bootstrapDesktopAdminAuth(): Promise<boolean> {
  if (!isDesktopShell()) return false;
  try {
    const { invoke } = await import("@tauri-apps/api/core");
    const token = await invoke<string>("get_desktop_admin_token");
    if (!token) return false;
    const resp = await fetch("/api/system/desktop-auth", {
      method: "POST",
      headers: { "x-desktop-admin-token": token },
      credentials: "same-origin",
    });
    return resp.ok;
  } catch {
    return false;
  }
}

export async function sendNativeNotification(title: string, body: string): Promise<boolean> {
  if (!isDesktopShell()) return false;
  try {
    const mod = await import("@tauri-apps/plugin-notification");
    let granted = await mod.isPermissionGranted();
    if (!granted) granted = (await mod.requestPermission()) === "granted";
    if (granted) {
      mod.sendNotification({ title, body });
      return true;
    }
  } catch {
    /* 非 Tauri 环境或插件不可用：交由通用浏览器通知兜底 */
  }
  return false;
}

export const supportsLanToken = true;
