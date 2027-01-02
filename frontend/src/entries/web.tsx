// 云端构建入口：/app/ 学习应用、PWA；仅此入口注册 Service Worker
import { startApp } from "../app/bootstrap";
import { APP_BASE, appUrl } from "../lib/basePath";
import { registerCloudServiceWorker } from "../platform/serviceWorker";

// 云端只接受会话 Cookie，清除旧局域网凭据并保留深链接的其他参数。
const url = new URL(window.location.href);
if (url.searchParams.has("token")) {
  url.searchParams.delete("token");
  history.replaceState(history.state, "", url);
}
try {
  localStorage.removeItem("lf_access_token");
} catch {
  // 浏览器禁用了本地存储。
}

startApp({ deployment: "cloud" });
registerCloudServiceWorker({ url: appUrl("sw.js"), scope: APP_BASE });
