// 通知：桌面壳由 @platform-bridge 尝试原生通知；其余环境回退浏览器 Notification
import { sendNativeNotification } from "@platform-bridge";

export async function notify(title: string, body: string): Promise<void> {
  try {
    if (await sendNativeNotification(title, body)) return;
  } catch {
    /* 原生通知不可用：走浏览器通知 */
  }
  try {
    if (typeof window === "undefined" || !("Notification" in window)) return;
    if (Notification.permission === "granted") {
      new Notification(title, { body });
    } else if (Notification.permission !== "denied") {
      const p = await Notification.requestPermission();
      if (p === "granted") new Notification(title, { body });
    }
  } catch {
    /* 通知不可用：静默 */
  }
}
