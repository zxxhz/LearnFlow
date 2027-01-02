# LearnFlow 拆分方案终审建议（封版前 4 处小缺口）

- **审核对象**：[LearnFlow-Web独立运行与前后端拆分方案.md](./LearnFlow-Web独立运行与前后端拆分方案.md)（设计定稿，664 行）
- **源码基线**：`v0.6.8` 当前工作区
- **总体结论**：整体架构、场景边界（§1.1）、安全收口（§3.2）、混合推理约束（§5.3）及四份契约均已闭环，无架构级硬伤。补齐以下 **4 处实施前小缺口** 即可正式封版并进入批次 0 开工。

---

## 缺口 1（P1）：契约 1（§3）示例 JSON 补齐 3 个关键字段

- **问题**：§3 契约 1 正文明确要求返回“**稳定的非敏感实例标识**”和“**凭据失效的明确重新认证状态**”，但紧接的示例 JSON 中漏掉了这两个字段。同时，本地后端会同时服务桌面壳、本机浏览器（`127.0.0.1`）和局域网浏览器，仅靠 `deployment: "local"` 与 `runtime: "browser"` 无法区分本机浏览器与远程局域网浏览器。
- **建议**：在示例 JSON 与字段约定中补齐：
  - `instance_id`：稳定的非敏感实例标识（如 `"inst_..."`），用于前端区分不同电脑及不同云端部署；
  - `auth_status`：`"authenticated" | "anonymous" | "expired"`，明确区分未登录与凭据失效；
  - `access_scope`：由后端判定的 `"local_admin" | "lan_client" | "cloud_user"`，前端据此隐藏局域网受限功能，服务端同步按此做硬拦截。

```json
{
  "deployment": "cloud",
  "api_version": "1.0",
  "instance_id": "inst_...",
  "auth_status": "authenticated",
  "authenticated": true,
  "access_scope": "cloud_user",
  "user": { "id": "u_...", "name": "Alice", "session_gen": 3 },
  "features": {
    "course_import": "ready",
    "course_generate": "needs_model",
    "code_execution": "disabled",
    "local_worker": "disconnected"
  }
}
```

---

## 缺口 2（P1）：§3.2 新增的两项安全改动显式挂进批次 0.3

对照当前源码，§3.2 新增的两项安全约束属于真正的新增后端改造，建议显式写入 §8 **批次 0.3 建设范围与退出条件**，避免实施时遗漏：

1. **云端可撤销不透明 HttpOnly 会话 + 防 CSRF**
   - 源码现状：`server/main.py`（L240–263）当前把原始 API Key 直接写入 Cookie `lf_server_token`；`server/admin_db.py`（L101–111）目前只有 `admin_sessions` 表，无普通用户会话表。
   - 建议挂入批次 0.3：`admin.db` 新增 `user_sessions` 表保存不透明会话哈希与过期/撤销状态；`/auth/verify` 改为签发不透明会话 Cookie；写操作增加 `Origin` / `Sec-Fetch-Site` 或 CSRF 校验；登出、轮换 Key、禁用账号时实时撤销对应会话。
2. **本地局域网 `_AccessGuard` 放行能力查询 + 路由级权限隔离**
   - 源码现状：`backend/app/main.py`（L316–413）的 `_AccessGuard` 会直接拦截无有效令牌的远程请求（401/403），导致进不到路由层；且令牌校验通过后目前没有路由级权限隔离。
   - 建议挂入批次 0.3：
     - 将 `GET /api/capabilities` 接入带身份解析结果的可选认证路径（不走硬截断，也不直接跳过身份解析）；
     - 服务端按 `access_scope == "lan_client"` 硬拒绝 `/api/executions`、`/api/runtime/*`、`/api/system/*`（备份/局域网开关/令牌轮换）、`/api/relay/*`、`/api/update/*` 等管理接口；
     - 在 `GET/PUT /api/settings` 中对局域网客户端屏蔽并禁止修改模型及中转密钥字段，同时保留普通学习偏好的正常读写。

---

## 缺口 3（P2）：明确本地入口 `entries/desktop.tsx` 不注册 Service Worker

- **源码依据**：`frontend/src/main.tsx`（L39–43）当前对所有非 Tauri 浏览器（包括局域网浏览器）都会注册 `sw.js`。
- **风险**：与 §3.2“禁止将带令牌的局域网链接写入 PWA 缓存”及 §3 表格“云端 Web 加载 Service Worker”存在落地冲突。
- **建议**：在 §3.2 中明确：**仅 `entries/web.tsx` 注册 Service Worker，`entries/desktop.tsx`（含桌面壳与局域网浏览器）不注册 Service Worker**，从根源消除带令牌局域网链接落入 PWA 缓存的风险。

---

## 缺口 4（P2）：三处局部措辞对齐（消除歧义）

1. **§8 批次 2**：建设范围中仍写“先定稿调用记录与对账契约”，但契约 4 已在 §5.5 定稿；建议改为“**按 §5.5 契约 4 实现调用记录与恢复**”。
2. **§9.1 第 6 行**：预期结果里“依次进入待核对、补提交、返回已有版本”，建议将“待核对”统一为 §5.5 的 **`interrupted`（提示确认后重试）**，保持全文状态口径一致。
3. **§8 批次 0.4**：建议显式注明 0.4 验收的“隧道重连”**仅覆盖连接、注册与心跳恢复**，§5.3 的专用推理协议在批次 5 落地，避免批次 0.4 误接入旧版 HTTP 透传。

---

## 封版核对清单

| 编号 | 级别 | 对应章节 | 改动要点 |
| --- | --- | --- | --- |
| 1 | P1 | §3（契约 1） | JSON 示例补齐 `instance_id`、`auth_status`、`access_scope` |
| 2 | P1 | §3.2、§8 批次 0.3 | 显式挂入 `user_sessions` 不透明会话/CSRF 校验，以及 `_AccessGuard` 可选认证放行与 `lan_client` 路由/字段级硬拦截 |
| 3 | P2 | §3.2 | 明确仅 `entries/web.tsx` 注册 SW，`entries/desktop.tsx`（含局域网浏览器）不注册 |
| 4 | P2 | §8 批次 0.4/2、§9.1 | 对齐“按契约 4 实现”、“`interrupted` 状态名”与“0.4 仅验连接/注册/心跳恢复” |
