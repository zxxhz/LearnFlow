// 云端浏览器平台实现：不引入任何桌面插件依赖

export function isDesktopShell(): boolean {
  return false;
}

export async function tauriSelfUpdate(
  _onProgress?: (downloaded: number, total: number | null) => void
): Promise<{ version: string } | null> {
  return null;
}

export async function relaunchApp(): Promise<void> {
  return;
}

export async function bootstrapDesktopAdminAuth(): Promise<boolean> {
  return false;
}

export async function sendNativeNotification(_title: string, _body: string): Promise<boolean> {
  return false;
}

export const supportsLanToken = false;
