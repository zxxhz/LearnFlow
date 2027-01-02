// 仅 Web 入口调用，作用域由构建基路径决定。
export function registerCloudServiceWorker({ url, scope }: { url: string; scope: string }) {
  if (!("serviceWorker" in navigator)) return;
  window.addEventListener("load", async () => {
    try {
      const registration = await navigator.serviceWorker.register(url, { scope });
      registration.onupdatefound = () => {
        const worker = registration.installing;
        if (!worker) return;
        worker.onstatechange = () => {
          if (worker.state === "installed" && navigator.serviceWorker.controller) {
            console.log("[PWA] 新版本资源已准备就绪");
          }
        };
      };
    } catch (error) {
      console.warn("[PWA] Service Worker 注册失败:", error);
    }
  }, { once: true });
}
