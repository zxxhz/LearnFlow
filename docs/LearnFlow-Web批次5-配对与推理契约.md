# 批次 5：配对、设备授权、专用推理与同步数据面契约

> 范围：已完成首次配对、固定设备身份、同步/推理分开授权、仅推理节点协议、同步数据面（`lf-sync/1`）与前端设置入口。
> 旧 HTTP 业务隧道与旧同步覆盖协议继续关闭；同步数据面只走设备凭据的 `/ws/relay` 长连接。

## 1. 已实现契约

### 1.1 固定设备身份

- 桌面本机首次需要时生成并持久化 `data/device_identity.json`：`device_id = dev_<24hex>`，设备密钥 `lfdv_<urlsafe>`；设备密钥复用既有 `secretbox`（Windows 用户级 DPAPI）加密落盘，状态接口与配置只展示 `device_id`，绝不回传明文密钥。
- 同一设备重复配对沿用固定 `device_id`，云端轮换设备密钥并递增 `auth_gen`，同步/推理授权恢复默认关闭。

### 1.2 首次配对（账号明确 + 设备明确）

- `POST /api/relay/pairing/codes`（账号访问 Key/会话）→ 一次性、短效（默认 600s，最长 1800s）、绑定当前账号的配对码 `lfp_...`，库内只存 SHA-256 哈希。
- `POST /api/relay/pairing/claim`（公开但必须携带有效配对码）请求体：`{code, device_id, device_secret, device_name, node_protocols, sync_protocols}`。成功返回账号信息、设备信息（`auth_gen`、`grants` 均为 `false`）与支持协议列表；不返回设备密钥。
- 配对码单次使用、过期返回 410、已用/活跃设备被其他账号占用返回 409；已撤销设备可由新账号凭新配对码重新绑定。
- 桌面仅本机管理员可调用本地配对接口（全部位于 `/api/relay/*`，由 `_AccessGuard` 强制 `local_admin`）：
  - `POST /api/relay/pairing/claim`（本地）`{pairing_code, server_url?, device_name?}` → 调云端 claim 并保存配对状态、启用连接；
  - `POST /api/relay/pairing/refresh`（本地）→ 用固定设备凭据调 `GET /api/relay/device/me` 刷新代次/授权；
  - `POST /api/relay/pairing/unpair`（本地）→ 仅清除本机配对关系，保留固定设备身份；
  - `GET /api/relay/pairing/status`（本地）→ 设备身份、支持协议与连接/授权状态。

### 1.3 同步/推理分开显式授权与代次

- 设备记录位于云端 `admin.db` 的 `paired_devices`：`device_id, user_id, secret_hash, auth_gen, sync_granted, inference_granted, account_session_gen, revoked_at`。
- `GET /api/relay/devices`（账号）列出本账号设备，不返回密钥哈希；`GET /api/relay/device/me`（设备凭据 `x-device-id` + `x-device-token`）返回当前代次与授权。
- `POST /api/relay/devices/{device_id}/grants` 请求体 `{sync?, inference?}`：两项独立、默认关闭、可分别开关；每次授权变化 `auth_gen + 1`，在线设备收到 `device_updated` 帧；关闭推理时立即取消在途推理。
- `POST /api/relay/devices/{device_id}/revoke`（`DELETE` 同义）：写入 `revoked_at`、`auth_gen + 1`、立即关闭连接并终止在途推理。
- 每次设备连接、握手、推理下发都会重新校验：账号存在且启用、未在删除中、设备未撤销、账号 `session_gen == account_session_gen`、设备 `auth_gen` 匹配、对应授权仍开启。禁用账号、轮换账号 Key、删除账号会使设备立即失效；删除账号同时清理设备与配对码。

### 1.4 节点协议与同步协议分别协商

- 协议定义在共享包 `learnflow_core.relay_protocol`：
  - 节点推理协议：`lf-node-infer/1`
  - 同步协议：`lf-sync/1`
- 设备连接 `/ws/relay` 使用固定设备头 `x-device-id`、`x-device-token`；未配对节点仍可用账号 Key 连接，但仅允许 `registered` 与 `ping/pong` 心跳。
- 握手 `hello`：`{type:"hello", node_protocols:[...], sync_protocols:[...], device_gen}`（兼容 `node_protocol`/`sync_protocol` 与 `protocols:{node,sync}` 别名）。云端分别协商并返回 `hello_ack` 的 `node_protocol`、`sync_protocol`、`negotiated`、`grants`、`device_gen`、`account`；两个协议互不替代、互不降级。
- 代次不匹配返回 `hello_error`（`DEVICE_GENERATION_MISMATCH` 并携带当前 `device_gen`/`grants`）并关闭连接；未配对 `hello` 返回 `mode:"heartbeat_only"`、两个协议均为 `null`。

### 1.5 专用推理协议（禁止 HTTP 业务/系统/代码执行）

- 仅允许云端通过 `infer_request` 下发生成参数白名单：`messages, temperature, max_tokens, json_mode, tools, tool_choice, stream, scene`；明确拒绝 `method/path/url/headers/query/body/command/exec/system/file` 等字段（共享校验器 `validate_inference_payload`）。
- 桌面回传帧：`infer_start`、`infer_delta`、`infer_usage`、`infer_end`（`content, tool_calls, usage, usage_estimated, status`）、`infer_error`（受控 `code/message/detail`）；云端 `infer_cancel` 取消在途生成。
- 桌面 `worker.py` 不再访问本地 FastAPI 业务路由、桌面系统或代码执行器；工具调用只作为数据回传云端，由云端自行鉴权执行。旧 `request` HTTP 帧被拒绝（`UNSUPPORTED_FRAME`）。
- 服务端对设备连接与未配对连接关闭旧 `dispatch_request/dispatch_full`；旧 HTTP 隧道不能借节点执行。
- 重连不重放：服务端断线时以 `NODE_INFERENCE_DISCONNECTED` 终止在途请求并清除挂起表；桌面断线时取消在途任务并清空待发队列；重连只恢复注册/心跳/握手。

### 1.6 模型路由 cloud / local / auto

- 云端租户设置 `preferences.ai_mode`：默认 `cloud`；可设 `local`/`auto`，其他值 400。
- `load_llm_runtime_config` 与 `ModelCaller` 在每次调用前按隐私约定解析路由：
  - `cloud`：仅使用租户云端模型配置（行为与原有一致）；
  - `local`：仅使用已配对、开启推理授权、完成节点协议协商且在线的设备；离线返回 `LOCAL_NODE_OFFLINE`，绝不改发云端；
  - `auto`：本地节点可用时优先本地，否则使用已配置云端；本地调用中断不会在流中静默转云或重放。
- 本地路由的 `model_attempts` 记录 `model = "local-node"`，用量优先采用桌面回传，缺失时按估算并标记 `usage_estimated`；错误/取消/断线均落 attempt 状态。
- 凭据复用：云端模型密钥沿用 `tenant_secrets` + `SERVER_SECRET_KEYS`；桌面设备密钥沿用 DPAPI `secretbox`；账号凭据与设备凭据相互独立，不能互替。

## 2. 已实现同步数据面（第二批）与范围/局限

### 2.1 同步通道、鉴权与冲突保护

- 同步走 `/ws/relay` 的 `sync_request` / `sync_response` 帧，复用固定设备凭据与 `lf-sync/1` 协商结果；只有「已配对 + `sync_granted=true` + `sync_protocol == "lf-sync/1"` + 账号/设备代次有效」才接受同步，授权关闭或未协商时在传送业务数据前拒绝。
- 同步帧带 `request_id`（幂等操作 ID）、`device_id`、`device_gen`、`sync_protocol`；结构化错误 `{code, message, retryable}`。授权变化/撤销立即中止在途同步并关闭连接；重连按游标恢复，不重放已提交写操作。
- 每个可编辑资源保存共同基准修订 + 内容摘要：仅一侧变化快进；双方不同或首次无基准且内容不同保留两份并进入冲突；删除与编辑并发进入冲突；缺字段不代表删除；保留墓碑与作答去重；过旧游标要求重新比对；等待云端响应期间本机编辑会返回 `SYNC_LOCAL_CHANGED` 并保留本机修改。
- 换账号/服务器保护：本机同步元数据绑定 `server_url + account_id`；检测到变化时返回 `SYNC_ACCOUNT_CHANGE_REQUIRES_CONFIRM`，必须由本机管理员显式提交 `confirm_account_change=true`（且原账号无未解决冲突）才允许切换；不会自动把本机数据合入新账号。

### 2.2 同步范围（18 个域，父记录在前）

`courses`、`documents`、`document_versions`、`annotations`、`knowledge_points`、`quizzes`、`exercises`、`exercise_attempts`、`revisit_plans`、`revisit_events`、`bank_courses`、`question_banks`、`bank_questions`、`bank_attempts`、`conversations`、`messages`、`learner_profiles`、`learner_misconceptions`。

- 自然唯一键确定性归并：
  - 会话按 `assistant(kind, context_type, context_id)` / `annotation_id` 确定性选取 survivor；loser 会话墓碑，消息外键重映射到 survivor 并按消息 ID 去重；
  - 题库题目按 `(bank_id, seq)` 冲突保留主键，按 `(seq, id)` 确定性重排 `seq`；
  - 认知误区按 `(scope, topic, tag)` 归并，合并并去重 `evidence_sources` 与证据文本/状态；
  - `exercise_attempts` / `bank_attempts` 同 ID 重复按确定性新者胜去重，不双计。
- 云端只读写租户 `learnflow.db` 与受管 `files/`；桌面读写本地 `app.db` 与 `data/courses`；禁止旧 `relay.db` 与旧 `/api/relay/sync/*` 协议。

### 2.3 冲突展示与处理（Web 与桌面共用）

- 云端 `GET /api/relay/sync/conflicts` / `POST /api/relay/sync/conflicts/{id}/resolve` 与桌面本机 `GET /api/relay/sync/conflicts` / `POST /api/relay/sync/conflicts/{id}/resolve` 返回同一冲突结构：`local` / `remote` / `base` 两侧完整载荷、修订、摘要、类型与时间。
- 前端双方均展示两份内容：支持采用本机/云端（或云端当前/设备）版本；正文域（`documents` / `document_versions`）支持编辑合并正文并提交，其他域支持 JSON 合并；`resolve_conflict_payload` 对 `documents` 自动递增版本并重建 sections。
- 桌面处理结果先在本机生效，下次同步自动上传；云端 Web 处理结果在设备下次同步时通过 `resolutions_since` 下发。未处理前基准不推进。

### 2.4 前端入口与平台边界

- Web 云端设置页（`/app/settings`）：
  - 「配对设备与授权」：签发一次性配对码（5/10/30 分钟可选）、查看设备列表、独立开关「模型推理授权」与「数据同步授权」、撤销设备；
  - 「AI 执行模式」：选择 `cloud` / `local` / `auto` 并保存到当前账号租户设置；
  - 「云端同步冲突」：查看云端当前版本与设备版本并处理冲突。
- 桌面本机管理员设置页（「高级与同步设置」内）：
  - 输入配对码 + 服务器地址配对/重新配对、刷新授权状态、解除本机配对；
  - 展示连接状态、配对账号/服务器、设备代次、协议协商、模型推理/同步授权、上次同步时间与错误；
  - 自动同步开关与手动「双向同步」。桌面端单向拉取、推送暂不开放，旧调用在传输学习数据前被拒绝；
  - 换账号/服务器时明确提示并二次确认，不自动合入新账号；
  - 「本机同步冲突」展示本机版本与云端版本并处理。
- 旧的 token 输入框与旧 Pull/Push/Both 覆盖同步 UI 已从设置页替换；桌面设备密钥只保存在固定设备身份文件中，UI 不展示密钥。
- 局域网访问边界保持不变：本地 `/api/relay/*` 与 `/api/system/*` 仍要求 `local_admin`（仅桌面壳本机管理会话）；本机浏览器/局域网客户端不显示桌面配对与同步管理入口，直接调用也会被 403 `ADMIN_SCOPE_REQUIRED` 拒绝。
- 云端 Web 不依赖桌面在线：配对码签发、设备列表/授权/撤销、AI 模式、云端冲突查看/处理、学习功能均直接走云端租户接口；仅本地节点推理与本地文件/代码执行需要桌面节点在线。

### 2.5 局限与未同步内容

- 未纳入同步：设置/模型密钥/租户密钥/设备配对凭据、思维导图、助教工具待确认记录、代码执行记录、学习时长与模型用量统计、导入原件/附件等受管 `files/` 文件（正文与正文版本内容、sections/FTS 索引以内联载荷同步；题库配图随 `bank_questions.images` 内联同步，体量较大时传输体积上升）。
- 不做旧库迁移：不导入旧版 `relay.db`，不兼容旧 HTTP 同步覆盖协议；旧 `/api/relay/sync/pull|push` 在云端返回 503。
- 物理删除传播依赖墓碑；已补课程/练习/小测/画像重置等入口，后续新增批量清理入口仍需同步记录墓碑。
- 同步冲突处理以域载荷为粒度：正文冲突支持文本合并；其他域以完整 JSON 对象合并/选择版本，不提供逐字段三方差异高亮。
- 桌面节点离线时，`local` 模式 AI 请求会明确报不可用，不会静默改发云端；`auto` 仅在调用前选择路由，流式调用中断不会中途转云或重放。
- 备份/恢复包含设备授权映射与各账号 `learnflow.db`（见批次 5 备份恢复说明）；恢复后重放删除清单并校验代次。

### 2.6 审核后同步边界

- 同步请求和响应按 UTF-8 字节计量。单条逻辑消息上限为 64 MiB，超过 384 KiB 时使用有序分片和整包 SHA-256 校验。双方应部署支持分片的版本。断线时丢弃未组装完的分片，下一次完整比对，不自动重放未确认的操作。
- 服务端每台设备保留最近 8 份、合计不超过 64 MiB 的成功响应，最近 512 个操作 ID 用于识别重试。过期结果需发起新比对。同步仍传完整快照，超过逻辑消息上限的库暂不支持同步。
- 冲突快照变化后旧决定失效。出现 409 请重新同步，再根据当前的两份内容做决定。已发布的正文不由历史版本重放覆盖。
