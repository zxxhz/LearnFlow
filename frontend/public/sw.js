// LearnFlow PWA Service Worker
// 缓存名随版本 bump：发版 bump 版本号时同步更新此处，激活时自动清掉旧缓存
const CACHE_NAME = "learnflow-v0.6.6";

// 自动推导部署基路径（来自 SW 脚本自身地址）：
// /sw.js -> "/"，/app/sw.js -> "/app/"；同时兼容根路径与子路径部署。
const BASE = new URL("./", self.location.href).pathname;
const INDEX_URL = BASE + "index.html";

const PRECACHE_URLS = [
  BASE,
  INDEX_URL,
  BASE + "manifest.webmanifest",
  BASE + "favicon.ico",
  BASE + "icons/icon-192.png",
  BASE + "icons/icon-512.png",
  BASE + "icons/apple-touch-icon.png",
];

// 1. 安装时预缓存基础核心资源（容错：受鉴权保护的页面返回 401 时跳过，不阻断 SW 安装）
self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE_NAME)
      .then((cache) =>
        Promise.allSettled(
          PRECACHE_URLS.map((url) =>
            fetch(url, { credentials: "same-origin" }).then((res) => {
              if (res && res.ok) return cache.put(url, res);
              return undefined;
            })
          )
        )
      )
      .then(() => self.skipWaiting())
  );
});

// 2. 激活时清理旧版本缓存
self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((cacheNames) =>
        Promise.all(
          cacheNames
            .filter((name) => name !== CACHE_NAME)
            .map((name) => caches.delete(name))
        )
      )
      .then(() => self.clients.claim())
  );
});

// 3. 请求代理策略
self.addEventListener("fetch", (event) => {
  const { request } = event;
  const url = new URL(request.url);

  // 只处理同源 GET 请求；所有 API 请求与非 GET 请求直通网络
  if (request.method !== "GET" || url.origin !== self.location.origin) {
    return;
  }

  // API 路由绝不走静态缓存（避免答题/学习记录/Token 等动态状态被拦截）
  // API 始终挂载在站点根 /api/，不随前端部署基路径变化
  if (url.pathname.startsWith("/api/")) {
    return;
  }

  // 只接管当前应用基路径下的请求（/app/ 部署时忽略站点根其他路径）
  // 兼容子路径无尾斜杠访问（/app 也属于 /app/ 应用）
  const baseNoSlash = BASE.length > 1 ? BASE.slice(0, -1) : "";
  if (url.pathname !== baseNoSlash && !url.pathname.startsWith(BASE)) {
    return;
  }

  // 页面导航请求（HTML）：网络优先，网络失败或 5xx 时回落到缓存 index.html
  if (request.mode === "navigate") {
    // 导航 URL 常携带 token 等敏感 query：缓存键统一剥掉 search，
    // 避免访问令牌随 URL 落盘；命中/回落查找同样按无 query 键匹配
    const cleanUrl = new URL(request.url);
    cleanUrl.search = "";
    const cleanRequest = new Request(cleanUrl.href);
    event.respondWith(
      fetch(request)
        .then(async (response) => {
          if (response && response.status === 200) {
            const clone = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(cleanRequest, clone));
            return response;
          }
          if (response && response.status >= 500) {
            // 服务端 5xx（如后端重启瞬间）：同样回落缓存，而非把错误页直接渲染给用户
            const cached = (await caches.match(cleanRequest)) || (await caches.match(INDEX_URL));
            if (cached) return cached;
          }
          return response;
        })
        .catch(async () => {
          const cached = await caches.match(cleanRequest);
          if (cached) return cached;
          return caches.match(INDEX_URL);
        })
    );
    return;
  }

  // 静态打包资源（基路径下的 assets/*、icons/* 等带 hash 资产）：缓存优先 + 后台更新
  if (
    url.pathname.startsWith(BASE + "assets/") ||
    url.pathname.startsWith(BASE + "icons/")
  ) {
    event.respondWith(
      caches.match(request).then((cachedResponse) => {
        if (cachedResponse) {
          // 异步刷新缓存
          fetch(request)
            .then((networkResponse) => {
              if (networkResponse && networkResponse.status === 200) {
                caches.open(CACHE_NAME).then((cache) =>
                  cache.put(request, networkResponse)
                );
              }
            })
            .catch(() => {});
          return cachedResponse;
        }

        return fetch(request).then((networkResponse) => {
          if (networkResponse && networkResponse.status === 200) {
            const clone = networkResponse.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
          }
          return networkResponse;
        });
      })
    );
    return;
  }

  // 其余同源静态资源：网络优先，回落缓存
  event.respondWith(
    fetch(request)
      .then((networkResponse) => {
        if (networkResponse && networkResponse.status === 200) {
          const clone = networkResponse.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
        }
        return networkResponse;
      })
      .catch(() => caches.match(request))
  );
});
