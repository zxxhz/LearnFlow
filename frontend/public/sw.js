// LearnFlow Web PWA Service Worker
// 缓存名绑定 Web 构建标识（构建时由 Vite 插件替换 __LF_WEB_BUILD__）
// 仅缓存明确允许的静态资源；激活清理仅限本应用缓存名前缀，不删除同源其他缓存。
const CACHE_PREFIX = "learnflow-web-";
const CACHE_NAME = CACHE_PREFIX + "__LF_WEB_BUILD__";

// 自动推导部署基路径（来自 SW 脚本自身地址）：/app/sw.js -> "/app/"
const BASE = new URL("./", self.location.href).pathname;
const INDEX_URL = BASE + "index.html";

const PRECACHE_URLS = [
  BASE,
  INDEX_URL,
  BASE + "manifest.webmanifest",
  BASE + "icons/icon-192.png",
  BASE + "icons/icon-512.png",
  BASE + "icons/icon-maskable-512.png",
  BASE + "icons/apple-touch-icon.png",
];

// 认证、管理、接口与隧道请求一律直通网络，绝不缓存或拦截
const PRIVATE_PATH_PREFIXES = ["/api/", "/auth/", "/admin/", "/ws/"];

function isPrivatePath(pathname) {
  return PRIVATE_PATH_PREFIXES.some(
    (prefix) => pathname === prefix.slice(0, -1) || pathname.startsWith(prefix)
  );
}

function isCacheableStatic(pathname) {
  if (pathname === BASE || pathname === INDEX_URL) return true;
  if (pathname === BASE + "manifest.webmanifest") return true;
  if (pathname === BASE + "favicon.ico") return true;
  if (pathname.startsWith(BASE + "assets/")) return true;
  if (pathname.startsWith(BASE + "icons/")) return true;
  return false;
}

function isNavigationAsset(pathname) {
  return pathname === BASE || pathname === INDEX_URL;
}

function matchOwnCache(key) {
  return caches.open(CACHE_NAME).then((cache) => cache.match(key));
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) =>
        Promise.allSettled(
          PRECACHE_URLS.map((url) =>
            fetch(url, { credentials: "same-origin", cache: "no-store" }).then((res) => {
              if (res && res.ok) return cache.put(url, res);
              return undefined;
            })
          )
        )
      )
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((cacheNames) =>
        Promise.all(
          cacheNames
            .filter((name) => name.startsWith(CACHE_PREFIX) && name !== CACHE_NAME)
            .map((name) => caches.delete(name))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;
  const url = new URL(request.url);

  if (request.method !== "GET" || url.origin !== self.location.origin) {
    return;
  }

  if (isPrivatePath(url.pathname)) {
    return;
  }

  // 只接管当前应用基路径下的请求
  const baseNoSlash = BASE.length > 1 ? BASE.slice(0, -1) : "";
  if (url.pathname !== baseNoSlash && !url.pathname.startsWith(BASE)) {
    return;
  }

  // 页面导航：始终网络优先，不缓存带身份或深链接的响应；离线时回落到应用壳
  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (response && response.status >= 500) {
            return matchOwnCache(INDEX_URL).then((cached) => cached || response);
          }
          return response;
        })
        .catch(async () => {
          const cached = await matchOwnCache(INDEX_URL);
          if (cached) return cached;
          return matchOwnCache(BASE);
        })
    );
    return;
  }

  if (!isCacheableStatic(url.pathname)) {
    return;
  }

  // 应用壳文件：网络优先，失败回落缓存
  if (isNavigationAsset(url.pathname) || url.pathname === BASE + "manifest.webmanifest") {
    event.respondWith(
      fetch(request)
        .then((response) => {
          if (response && response.ok) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(url.pathname, clone));
          }
          return response;
        })
        .catch(() => matchOwnCache(url.pathname))
    );
    return;
  }

  // 带版本/哈希的静态资源：缓存优先 + 后台刷新
  event.respondWith(
    matchOwnCache(request).then((cachedResponse) => {
      if (cachedResponse) {
        fetch(request)
          .then((networkResponse) => {
            if (networkResponse && networkResponse.ok) {
              caches
                .open(CACHE_NAME)
                .then((cache) => cache.put(request, networkResponse));
            }
          })
          .catch(() => {});
        return cachedResponse;
      }

      return fetch(request).then((networkResponse) => {
        if (networkResponse && networkResponse.ok) {
          const clone = networkResponse.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
        }
        return networkResponse;
      });
    })
  );
});
