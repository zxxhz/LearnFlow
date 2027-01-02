# LearnFlow Web 拆分第二轮独立全面只读审核报告

> 日期：2027-01-02 · 基线：`cd93036`（`v0.6.8`）及当前未提交工作区
> 范围：首轮 16 项修复复审 + 独立 Web 功能完整性审核（含桌面/局域网兼容）+ 架构清理审核
> 模式：严格只读（除本报告外未修改任何项目源码、未提交、未发版）

## 审核结论与总览

**结论：暂缓发布。** 需先完成本报告中的 P0/P1 阻断与回归修复、发布前架构清理包，再执行桌面、局域网、独立 Web、混合四种模式的全量回归。

本轮对三路只读审核（修复复审、Web 功能完整性、架构清理）与主会话源码/动态核验结果进行了去重合并：

| 级别 | 数量 | 说明 |
|---|---:|---|
| **P0** | **2 项** | 阻断核心 AI/拍照解题能力；P0-1 已在隔离临时库动态复现 |
| **P1** | **12 项** | 修复引入的新回归与残留（4 项）、独立 Web 功能/隔离/契约缺陷（7 项）、架构运维陷阱（1 项） |
| **P2（缺陷与残留）** | **13 项** | 同步/发布/生成/流处理残留（7 项）、Web 体验与接口一致性（6 项） |
| **P2（发布前架构清理包）** | **8 组** | 生产打包/Compose 安全/依赖/死代码/旧中转与坏测试清理 |
| **P3（可选整理）** | **若干** | 跨端 `learnflow_core` 进一步收口与历史低优残留（可延后至发布后重构） |

---

## 第一部分：首轮 16 项修复逐项复审表

对照 `docs/LearnFlow-Web拆分实施与验收记录.md` 与 `docs/LearnFlow-Web批次5-配对与推理契约.md`，区分「已彻底修复」「部分修复有残留」「临时限制」「引入新回归」：

| 编号 | 首轮问题 | 结论 | 精确源码位置 | 已落地的有效防护 | 残留问题或新回归 |
|---|---|---|---|---|---|
| **1 (P0)** | 旧冲突覆盖新正文 | **部分修复有残留** | `packages/learnflow_core/learnflow_core/sync_core.py:769-781`；`server/sync_engine.py:1303-1315,1419-1420,1590-1603,1729-1731,1877-1885`；`backend/app/services/relay/sync_engine.py:394-396,708-737,922-946`；`server/course_store.py:418-437` | 写事务（`BEGIN IMMEDIATE`）内通过 `matches_snapshot` 复查正文/摘要/版本号，变化返 409 `STALE_CONFLICT`；冲突变化替换冲突 ID；云端双重校验 `resolutions_in` 并按精确桌面摘要应用；桌面不再重放历史正文；已提交版本文件用 `xb` 独占创建（同名异内容加 `-uuid`），不可覆写。 | ① 云端 `_write_version_file` 未注册 `after_rollback` 清理，回滚可能残留孤立版本文件；② `server/sync_engine.py:1646` 在桌面 `cursor_in == ""` 且断连后云端已解决冲突时，`resolutions_since` 为空，下次同步会重弹 `first_no_base` 冲突（不丢数据）。 |
| **2 (P1)** | 拉取会上传、推送会下载 | **临时限制（有遗漏旧入口）** | `DesktopRelayPairingCard.tsx:215-217,560-566`；`api.ts:428-440,571-578`；`backend/app/api/relay.py:264-275`；`backend/app/services/relay/sync_engine.py:447-448`；`server/sync_engine.py:1532-1533`；`server/api_sync.py:30-42` | 设置页仅保留「双向同步」；桌面 `/api/relay/sync/pull|push` 返 400 `SYNC_DIRECTION_UNSUPPORTED`，`sync_now` 与云端 `handle_sync_request` 均拒绝 `mode != "both"`，旧 HTTP 同步端点返 503。属临时限制（尚未实现单向传输）。 | **遗漏旧入口**：桌面 AI 助教工具 `_tool_trigger_sync`（`backend/app/services/agent_tools/registry.py:2420-2434`）仍调用已废弃 `app.services.relay.sync` 并接受 `push`/`pull`；前端 `api.ts:428-440` 仍导出旧 `pullRelayData`/`pushRelayData`。 |
| **3 (P1)** | 大课程同步 502（超 1 MiB） | **部分修复有残留** | `packages/learnflow_core/learnflow_core/sync_frames.py:1-52`；`backend/app/services/relay/client.py:233-240,378-381`；`server/tunnel.py:661-664,675-679`；`server/sync_engine.py:1832-1834` | 超 384 KiB 自动分片（base64 后约 512 KiB < 1 MiB），带整包 SHA-256 校验，逻辑上限 64 MiB，断连丢弃半包。 | **见 P1-4**：分片重组无超时/内存回收且未防御缺字段/类型错；`request_id` 未限长配合 `tunnel.py:663` 吞错可致已提交事务无响应；桌面 `request_sync` 固定 `timeout=30.0` 在弱网近 64 MiB 时易超时。 |
| **4 (P1)** | 清空助教消息未传播（墓碑） | **部分修复有残留** | `server/assistant_store.py:211-232`；`backend/app/services/assistant.py:152-160` | 云端 `clear_messages` 与桌面 `clear_assistant_messages` 均同事务写入逐消息墓碑；重发用新 UUID 不撞墓碑；双向清空可收敛。 | **见 P2-4**：桌面删批注（`backend/app/api/annotations.py:150-161`）及双端同步级联删课程/文档/批注（`sync_store.py:706-780`、`server/sync_engine.py:801-900`）未为关联会话和消息写墓碑。 |
| **5 (P1)** | 桌面历史版本覆写 `current.md` + FTS 提前提交 | **已彻底修复** | `backend/app/services/relay/sync_store.py:131-150,429-432,505`；`backend/app/services/search.py:112-119`；`backend/app/services/generation/indexing.py:101-112` | 历史版本落盘 `versions/v{ver}-{sha}.md`，当前正文落盘 `current-{sha}.md`，完全隔离；`_publish_file` 遇异内容加 `-uuid` 并注册 `after_rollback` 删除；目录删除推迟至 `after_commit`；`ensure_fts` 已移除 `commit()`。 | 无残留。 |
| **6 (P1)** | WS 同步未计入在途工作、撤权与删号并发迟到写入 | **部分修复有残留** | `server/tenant_activity.py:1-55`；`server/tunnel.py:323-398,697-702`；`server/sync_engine.py:1523-1531,1567,1871-1872`；`server/tenant_db.py:1270-1285`；`server/admin_api.py:508-515,548-595`；`server/api_devices.py:146-169` | `sync_request` 纳入 `tenant_activity`；删号先标 `deleting` + 断连 + 排空，超时返 409 且保留 `slot.draining=True` 支持重试；`handle_sync_request` 在事务前、幂等命中、提交前三次复核授权。 | **见 P2-5**：① `check_authorization()`（`admin.db`）与 `commit()`（`learnflow.db`）跨库无原子锁，存在微秒级 TOCTOU 窗口；② 关闭 `sync` 授权仅发帧通知，未中止在途同步或断连；③ 删号 409 后误调 `PATCH` 启用会进僵尸态。 |
| **7 (P1)** | 单章重试扩大范围计费 | **引入新 P1 回归** | `server/api_generation.py:595-635,678-688,782-892`；`CourseDetailPage.tsx:365-434,656-672` | 移除原 `reset_all` 逻辑，仅复用无其他待跑步骤的旧任务，否则新建单章 `chapter_regenerate` 任务，不再无故重置其他失败章。 | **见 P1-1（新回归）**：新建的 `chapter_regenerate` 成功后会遮蔽原 `course_generate` 任务，导致 `POST /api/courses/{id}/generate` 在 `:678-688` 直接短路返回 200，剩余 `pending` 章节永久卡死。 |
| **8 (P1)** | 全失败终态误标 `done`/`ready` | **部分修复有残留** | `server/generation_runner.py:782-827,899-907,994-1000,1110-1116`；`CourseDetailPage.tsx:326-330,529-542` | `_finalize_task` 主路径区分全失败（`failed`）与部分失败（`ready` 保留可读章），SSE 与前端横幅同步校验完成数。 | **见 P2-6**：`run_task` 异常兜底（`:900-906`）、中断恢复与取消分支仍将 `courses.status` 硬编码置 `'ready'`。 |
| **9 (P1)** | 模型流错误与提前 EOF 误判 `ok` | **部分修复有残留** | `server/model_client.py:455-505,588-657,772-864`；`backend/app/services/relay/worker.py:161-190`；`server/mindmap_service.py:526-559` | 云端直连 `_stream_upstream` 已严密拦截非法 JSON、流内错误、非正常 `finish_reason`、提前 EOF、空输出与 `tool_calls` 截断；`api_assistant.py` 保留 `partial=True`。 | **见 P1-2 / P2-6**：① 本地节点流（`_stream_local` + `worker.py`）提前结束未抛错/仍发 `ok`；② 非流式 `ModelCaller.call()` 未校验 `finish_reason`；③ `mindmap_service.py:544-558` 半截异常吞错发 `done`；④ `CourseAskPanel.tsx:56` 有半截 `acc` 时吞掉错误文案。 |
| **10 (P2)** | Web 课程重命名与删除 | **已彻底修复** | `server/api_courses.py:593-675`；`server/course_lifecycle.py:57-373`；`CourseDetailPage.tsx:218-226,480-494,697-715` | 云端补齐 `PATCH`/`DELETE /api/courses/{id}`；三阶段安全删除（标 `archived` 取消活动任务 → 等待退出删暂存 → 清理关联、写 11 类墓碑含 `conversation`/`message`、删目录）。 | 微瑕：`DELETE` 幂等键在执行后才落库，极短并发重复 DELETE 第二次会返 404。 |
| **11 (P2)** | 章节高亮对比与整课问答 | **已彻底修复** | `server/api_courses.py:681-801`；`server/highlight_compare.py:1-353`；`ReaderPage.tsx:1309-1315`；`CourseAskPanel.tsx:1-131` | `compare-highlights` 复用 `meta_json.highlights` 与规则兜底、DTO 对齐桌面；`POST /api/courses/{id}/ask` 全程走租户 `workspace` 与 `ModelCaller.stream_chat`，零节点可用。 | `CourseAskPanel.tsx:56` 半截出错 UI 小瑕疵并入 P2-6。 |
| **12 (P2)** | 前端权限入口与后端 `local_admin` 不一致 | **部分修复有残留** | `SettingsPage.tsx:47,386,800-895`；`ReaderPage.tsx:98`；`Layout.tsx:322,382`；`RelayStatusBadge.tsx:20`；**残留：`useLlmStatus.ts:19-45`、`api.ts:207-237`** | 大部分设置与运行入口已改用 `capabilities?.access_scope === "local_admin"` 与 `code_execution === "ready"` 门控。 | **见 P0-2 / P2-8**：`useLlmStatus.ts` 未门控 `local_admin` 导致非管理端刷 403 且锁死拍照解题；`saveBlobAs` 降级下载误弹「打开下载目录」调 404/403。 |
| **13 (P2)** | `offlineCache` 异步回写串账号 | **部分修复有残留** | `offlineCache.ts:16-155`；`api.ts:356-384`；`AuthGate.tsx:44-175`；**残留：`MindMapAgentPanel.tsx`、`BankDrillPage.tsx`、`bankExamDraft.ts`、`bankExamMedia.ts`** | `offlineCache` 引入会话代次校验，切号与 `auth-expired` 即失效并清 `learnflow-offline-cache`。 | **见 P1-9**：4 处同源用户学习数据存储（导图对话、刷题/模考草稿、模考配图 IndexedDB）未按 `[instance_id, user.id]` 隔离，登出/切号不清理。 |
| **14 (P2)** | 同步操作缓存无淘汰 | **部分修复有残留** | `server/sync_engine.py:1568-1571,1861-1869`；**残留：`backend/app/services/relay/sync_engine.py:868-895`** | 云端每设备保留最近 8 份且累计 ≤ 64 MiB 响应、最近 512 个操作 ID；过期返回 409 `SYNC_RECOMPARE`。 | **见 P2-3**：桌面端 `sync_operations` 只增不删无淘汰；云端 `expired` 分支（`:1568`）漏显式 `await db.rollback()`。 |
| **15 (P2)** | 发布清单版本倒退 / 同版本异摘要 | **部分修复有残留** | `.github/workflows/docker-build.yml:40-88,120-184,245-256`；`scripts/release_manifest.py:101-108`；`scripts/learnflow_release.py:444-515` | `publish-manifests` 覆盖 `main` 前执行 `guard_publish` 拒绝版本倒退与同版本异摘要，并配串行 `concurrency`。 | **见 P1-3 / P2-1**：① 构建 job 先 `push: true` 覆盖 GHCR 同版本 tag 才跑 `guard`；② 单组件发布覆写 `updates/version.json` 导致丢失另一组件。 |
| **16 (P2)** | 管理后台探测 Web 版本 | **已彻底修复（轻微校验缺口）** | `server/admin_ui/assets/app.js:1491-1518`；`server/api_system.py:233-242`；`frontend/nginx.conf:86-91` | 管理后台同源读取 `/app/version.json` 并携带 `X-LearnFlow-Web-Version` 比较，Nginx 设 `no-cache`。 | **见 P2-7**：公开端点 `/api/relay/system/version` 未用 `_VERSION_RE` 校验该请求头格式。 |

---

## 第二部分：独立 Web 功能完整性核查

### 2.1 前端 → 云端 Server 接口对账异常清单

> 说明：`server/main.py` 中 `_legacy = APIRouter()` 未挂载，下表仅统计真实挂载路由与前端实际调用链路。桌面 `backend/app/api/conversations.py:49`（`POST /api/conversations/{id}/messages`）前端已不再调用（均走 `/messages/stream`），属桌面遗留接口。

| 接口方法与路径 | 异常类型 | 前端调用位置 | 云端 / 桌面定义位置 | 具体说明 |
|---|---|---|---|---|
| `GET /api/capabilities` | 缺陷 + 契约漂移 | `AuthGate.tsx:63`、`useLlmStatus.ts:49-51` | `server/api_capabilities.py:57`、`server/tenant_config.py:235-272`、`learnflow_core/capabilities.py:21-42` | ① `has_model_config_readonly` 缺 `tunnel_manager` 导入触发 `NameError` 被吞（**P0-1**）；② 云端无模型返 `"unavailable"` 而非契约 1 的 `"needs_model"`（**P1-11**）；③ 桌面硬编码 `"needs_model"`（**P0-2**）。 |
| `GET /api/relay/devices` | 响应字段缺失 | `api.ts:512`、`CloudPairingCard.tsx:114,366` | `server/api_devices.py:130-137`、`server/admin_db.py:863-882` | 缺少 `worker_online` 布尔字段，设备列表永不显示「当前在线」（**P1-8**）。 |
| `POST /api/settings/open-downloads-dir` | 云端 404 / LAN 403 | `api.ts:207-237,623` | 云端缺失；桌面 `settings.py:315` | `saveBlobAs` 降级 `<a>` 下载时无条件弹「打开下载目录」按钮，点击触发 404/403 并静默失败（**P2-8**）。 |
| `GET /api/relay/config` | 非管理端 403 | `useLlmStatus.ts:21` | 云端 `api_sync.py:167`（503）；桌面 `main.py:275`（403） | 云端已跳过，但桌面 `lan_client`/`local_browser` 未判 `local_admin` 每次进页误发 403（**P0-2**）。 |
| `GET /api/settings` | 非管理端脱敏误判 | `useLlmStatus.ts:41` | 桌面 `backend/app/api/settings.py:102-104,139-144` | 非管理端返空 `llm` 默认值，`useLlmStatus` 误判未配模型锁死局域网拍照解题（**P0-2**）。 |
| `POST /api/exercises/{id}/submit` | 降级副作用 | `ExerciseCard.tsx:167` | `server/api_practice.py:424-429,577-588` | 云端代码题返 `status="unsupported", passed=False` 仍写流水并进错题本/复做池（**P1-10**）。 |
| `POST /api/conversations/{id}/messages/stream` | 元数据/工具差异 | `AssistantPanel.tsx:325,387-390,672-682` | `server/api_assistant.py:295-303`、`learnflow_core/assistant_tools.py:267-292` | `build_meta` 缺 `plots` 字段；云端助教未挂 `render_math_plot`、`list_mindmaps`、`get_mindmap`（**P2-11**）。 |
| `GET /api/documents/{id}/executions` | 云端缺失（已隔离） | `api.ts:833`、`ReaderPage.tsx:129` | 云端仅未挂载 `_legacy` | 当前被 `enabled: !!documentId && canRun` 隔离；若后续开放需注意。 |
| `POST /api/executions` | 云端 503（符合设计） | `ReaderPage.tsx:361` | `server/api_insights.py:153` | 按方案 §5.3 拒绝网页代码执行，前端 `canRun` 已拦截。 |
| `GET /api/courses/{id}/task` | 仅云端存在（已隔离） | `CourseDetailPage.tsx:166` | `server/api_generation.py:1094` | 当前以 `enabled: !!courseId && isCloud` 隔离，桌面不触发。 |
| `GET /api/relay/status` | 固定降级值 | `RelayStatusBadge.tsx:34` | `server/api_sync.py:176-192` | 云端固定 `ai_available: False`，纯 Web 已不再调用。 |
| `GET /favicon.ico`、`GET /robots.txt` | Web Nginx 404 | 浏览器/爬虫默认请求 | `frontend/nginx.conf:165-167` | 双镜像分流下根路径落入兜底 404（**P2-13**）。 |

### 2.2 逐页面完整性检查表（纯 Web + 零节点场景）

| 页面 / 模块 | 路由与主组件 | 纯 Web 状态 | 说明 |
|---|---|---|---|
| **公开首页与入口门控** | `/` → `/app/`、`AuthGate.tsx` | 基本完整（有缺口） | 停 Server/禁 JS 可显示备案与入口；登录/登出正常。缺 `api_version` 不兼容拦截；本地/LAN 未等能力响应先挂载子页；Nginx `/favicon.ico` & `/robots.txt` 404。 |
| **首页** | `/` (`HomePage.tsx`, `TodayStudyHub.tsx`) | 有缺口（受 P0-1 影响） | 空库引导与今日复做完整；`auto`/`local` 模式下误弹未配模型横幅；导出降级下载误弹「打开下载目录」。 |
| **学习仪表盘** | `/dashboard` (`DashboardPage.tsx`) | 完整 | 摘要/热力图/日用量/画像均完整对接云端，无桌面依赖。 |
| **新建课程** | `/courses/new` (`NewCoursePage.tsx`) | 完整（受 P0-1 横幅影响） | AI 建课与手动建课（`?mode=manual`，零模型）双路径闭环。 |
| **导入课程** | `/import` (`ImportPage.tsx`) | 基本完整（有细节缺口） | Markdown/文本 PDF/扫描 PDF/拍照转写及 `import_id + spec` 确认完整；无独立 `vision` 槽位；拍照导入文案称可直接出题但当前跳过知识点提取。 |
| **课程详情与大纲** | `/courses/:courseId` (`CourseDetailPage.tsx`, `OutlineEditor.tsx`, `CourseAskPanel.tsx`) | 完整（含 P1-1 风险） | 增删改排、生成、SSE、中断确认重试、重命名、删除、导图、整课问答、三格式导出均已打通；存在 P1-1 单章重试后剩余 `pending` 章节卡死回归。 |
| **阅读器** | `/read/:documentId` (`ReaderPage.tsx`, `BlockView.tsx`, `ExerciseCard.tsx` 等) | 有缺口 / 有回归 | 正文、409 编辑、批注、AI 修订、高亮对比、重生成、小测均可用。问题：数学绘图误绑 `canRun`（**P1-5**）；章末 `ChapterSummaryCard` 被误隐藏（**P1-7**）；代码题提交污染错题本（**P1-10**）。 |
| **独立题库** | `/bank`, `/bank/course/:id`, `/bank/:id` | 基本完整（有隔离缺口） | CRUD、导入/批量/粘贴、替换重判、刷题/背题/模考、防重/撤回、知识点关联、AI 补全/解析、导出打印全打通。缺口：刷题/模考草稿与配图 IDB 未按账号隔离（**P1-9**）。 |
| **错题本与检索** | `/wrongbook`, `/search` | 基本完整（受 P1-10 影响） | 错题筛选/重做/确认及四类全局检索正常；纯 Web 代码题提交会产生死错题。 |
| **思维导图** | `/mindmap`, `/mindmap/:mapId` | 基本完整（有隔离缺口） | 列表/新建/导入/AI 生成/编辑/409/节点详情/问答/Agent 确认/导出/删除完整。缺口：导图 Agent 历史未按账号隔离（**P1-9**）。 |
| **拍照解题与数学绘图** | `/solve` (`SnapSolvePage.tsx`), `api_math.py` | **有阻断风险** | 后端完整，但受 **P0-1**（云端 `auto`/`local`）、**P0-2**（LAN/本机浏览器）锁死解题按钮，且阅读器数学绘图受 **P1-5** 禁用。 |
| **AI 助教** | `AssistantPanel.tsx` | 基本完整（有细节缺口） | 跨页上下文、会话、工具确认、流式停止、清空完整；`streamSSE` 未抛 `ApiError` 致 4xx 贴「网络错误」；缺绘图/导图工具及 `meta.plots` 持久化。 |
| **设置页** | `/settings` (`SettingsPage.tsx`, `CloudPairingCard.tsx` 等) | 有缺口 | 账号、导出、云端 LLM/3 场景、外观/ADHD/高亮色、画像、配对授权、同步冲突均已落地；误隐藏 3 项学习偏好（**P1-6**）；缺 `worker_online`（**P1-8**）；缺 `vision` 槽位；暴露 `批次 5 ·` 与部署 CLI 命令。 |

---

## 第三部分：合并去重后的缺陷详细清单

### P0（阻断性缺陷，2 项）

#### P0-1　云端 `has_model_config_readonly` 缺少 `tunnel_manager` 导入，`ai_mode="auto"/"local"` 时能力接口恒报不可用并锁死拍照解题
- **严重程度**：P0
- **源码位置**：`server/tenant_config.py:235-272`（第 249–250 行调用未在模块顶部导入的 `tunnel_manager`，第 271 行 `except Exception: return False` 吞掉 `NameError`）；`server/api_capabilities.py:57`；`frontend/src/lib/useLlmStatus.ts:47-55`；`frontend/src/features/solve/SnapSolvePage.tsx:101,266`
- **触发路径与动态复现证据**：
  1. 云端账号已配好有效模型，在设置页切为 `auto` 或 `local`。
  2. `GET /api/capabilities` 调用 `has_model_config_readonly(user_id)` 抛 `NameError` 被吞返 `False`，前端 `course_generate` 变 `"unavailable"` → 全站误弹未配模型横幅，`/solve` 解答按钮永久禁用。
  3. **隔离动态复现（主会话实跑）**：在临时目录建仅含 `llm_meta(127.0.0.1:11434/v1, qwen2.5)` 的租户库并 patch `db_path_for`，实测输出：
     `REPRO P0-1 => ai_mode=auto: False, ai_mode=cloud: True`
- **修复建议**：在 `has_model_config_readonly` 内显式 `from server.tunnel import tunnel_manager`，并在 `except` 中打 `logger.warning` 避免异常静默；补 `auto`/`local` 下 `/api/capabilities` 回归单测。

#### P0-2　桌面局域网（`lan_client`）与本机普通浏览器（`local_browser`）回归：`useLlmStatus` 误调 403 且恒判未配模型，锁死拍照解题
- **严重程度**：P0
- **源码位置**：`frontend/src/lib/useLlmStatus.ts:19-45,75-85`；`backend/app/main.py:275`；`backend/app/api/settings.py:102-104,139-144`；`packages/learnflow_core/learnflow_core/capabilities.py:21-29`；`frontend/src/features/solve/SnapSolvePage.tsx:101,266`
- **触发路径**：桌面端已配置有效模型并开启局域网，手机（`lan_client`）或本机普通浏览器（`local_browser`）访问任意含 `LlmSetupBanner`/`SnapSolvePage`/`AssistantPanel` 的页面时，`useLlmStatus` 仅判 `enabled: !isCloud`，先调 `GET /api/relay/config` 触发 2 次 `403 ADMIN_SCOPE_REQUIRED`，再读脱敏后的空 `llm` 判 `isConfigured = false`，导致提示横幅常驻且 `/solve` 按钮禁用，非管理员也无法去设置页配密钥。
- **修复建议**：① 桌面 `GET /api/capabilities` 返回真实 `course_generate`（`"ready"` / `"needs_model"`，仅暴露布尔态不泄露密钥/地址）；② `useLlmStatus.ts` 移除对 `relay-config`/`relay-status`/`isRelayServer` 的依赖，`local_admin` 可读 `settings`，`lan_client`/`local_browser` 直接读取 `capabilities.features.course_generate === "ready"`。

---

### P1（重要缺陷/回归/隔离与契约问题，12 项）

#### P1-1　单章重试新建 `chapter_regenerate` 后导致剩余 `pending` 章节永久卡死（Item 7 新回归）
- **源码位置**：`server/api_generation.py:595-635,678-688,782-892`
- **触发路径**：整课生成中断（如 Ch1=`interrupted`、Ch2=`pending`），单章重试 Ch1 创建 `kind='chapter_regenerate'`。Ch1 完成后，`fetch_latest_task_for_course(..., kinds=("course_generate", "chapter_regenerate"))` 命中已 `done` 且 `input_version` 相同的单章任务，`GET /api/courses/{id}/task` 掩盖原中断任务，再调 `POST /api/courses/{id}/generate` 在 `:678-688` 直接短路返 200，Ch2 永久卡死在 `pending`。
- **修复建议**：`POST /api/courses/{id}/generate` 短路返回前必须核对 `documents` 表无 `status != 'done'` 章节，且不被 `chapter_regenerate` 遮蔽未收口的整课任务；`GET /api/courses/{id}/task` 优先暴露未收口的 `interrupted` 整课任务。

#### P1-2　本地节点流与非流式 `ModelCaller.call()` 仍存在截断/异常结束误判 `ok`（Item 9 残留）
- **源码位置**：`server/model_client.py:455-505,772-864`；`backend/app/services/relay/worker.py:161-190`
- **触发路径**：① `_stream_local` 在未收到 `end` 提前退出时不抛 `ModelServiceError`，上游调用方误发 `done`；② 桌面 `worker.py:161-190` 在流提前结束无 `message_end` 或空输出时仍发 `infer_end(status="ok")`；③ 非流式 `ModelCaller.call()` 未检查 `choices[0].finish_reason`，`length`/`content_filter` 截断仍判 `ok`。
- **修复建议**：`_stream_local` 检查 `finished` 与非空产出；`worker.py` 仅在收到有效 `message_end` 且有产出时发 `ok`；`ModelCaller.call()` 校验 `finish_reason`。

#### P1-3　CI 发布工作流在 `guard` 校验前已推送并覆盖 GHCR 同版本 tag（Item 15 残留）
- **源码位置**：`.github/workflows/docker-build.yml:40-88,120-184,253`
- **触发路径**：`prepare` 未对照 `main` 预检。误重推旧 tag 或同版本重跑时，`build-server`/`build-web` 会先 `push: true` 覆盖 GHCR 镜像 tag，之后 `publish-manifests` 才报 `guard` 失败，镜像仓库已被污染。
- **修复建议**：在 `prepare` 阶段浅检出 `main` 清单并提前执行版本与已发布状态预检，不通过则阻断镜像推送。

#### P1-4　同步分片重组无超时/内存回收 + 超长 `request_id` 静默吞响应（Item 3 残留）
- **源码位置**：`packages/learnflow_core/learnflow_core/sync_frames.py:25-52`；`server/tunnel.py:661-664,675-679`；`server/sync_engine.py:1833-1834`；`packages/learnflow_core/learnflow_core/sync_core.py:1212-1226`
- **触发路径**：① 已授权设备发 `size=64MiB` 至 63.9 MiB 后停发并用 `ping` 保活，单连接可永久占 64 MiB 内存；`Assembly.accept` 缺字段/类型错直接抛 `KeyError`/`TypeError` 断连；② `validate_sync_frame_common` 未限 `request_id` 长度，超 ~2 KiB 且响应近上限时，云端已 `commit()` 但 `tunnel.py:661` 触发 `ValueError` 被 `:663` `except Exception: pass` 静默吞掉。
- **修复建议**：`Assembly` 加首片超时（如 60s）并统一受控异常；限制 `len(request_id) <= 128`；`sync_engine` 预留 4 KiB 封装余量，`tunnel.py:661` 捕获 `ValueError` 发 `sync_error(SYNC_TOO_LARGE)`。

#### P1-5　阅读器误将数学绘图绑死在代码执行权限 `canRun` 上
- **源码位置**：`frontend/src/features/reader/ReaderPage.tsx:98,1239`；`frontend/src/features/reader/BlockView.tsx:266-267,480-487`
- **触发路径**：纯 Web/局域网 `canRun=false` → `plottable = interactive && isCode && PLOT_LANGS.has(langKey)` 为假，导致无法渲染与 AI 修复 `plot`/`math-plot`；且第 480 行对所有非可执行代码块（含 `plot`/`json`/`sql`/`markdown`）误贴「网页端不可运行」。
- **修复建议**：拆分 `canRunCode` 与 `canPlot`（默认 `true`），仅对 `!canRunCode && RUNNABLE_LANGS.has(langKey)` 显示降级标签。

#### P1-6　纯 Web 设置页误隐藏云端已支持的 3 项学习偏好
- **源码位置**：`frontend/src/features/settings/SettingsPage.tsx:536-573,599-612`（云端 `server/generation_runner.py:259`、`server/api_practice.py:289`、`server/tenant_config.py:25-30` 均已支持）
- **触发路径**：遗留 `{!isCloud && ...}` 条件导致纯 Web 无法调整 `chapter_length`、`exercises_per_kp`、`auto_highlight`。
- **修复建议**：移除两处 `!isCloud` 条件，并确认 `generation_runner.py` 未显式传 `auto_highlight` 时回落读取 `prefs["auto_highlight"]`。

#### P1-7　纯 Web 阅读器误隐藏章末复盘卡片 `ChapterSummaryCard`
- **源码位置**：`frontend/src/features/reader/ReaderPage.tsx:1255-1267`
- **修复建议**：移除批次 1 遗留的 `{!isCloud && ...}` 限制。

#### P1-8　云端 `GET /api/relay/devices` 缺少 `worker_online` 字段
- **源码位置**：`server/api_devices.py:130-137`；`server/admin_db.py:863-882`；`frontend/src/features/settings/CloudPairingCard.tsx:366`
- **修复建议**：在 `list_devices` 中按 `device_id` 查 `tunnel_manager` 在线连接表并注入布尔字段 `worker_online`。

#### P1-9　导图对话、刷题/模考草稿与模考配图 IndexedDB 未按账号隔离且登出不清理（Item 13 残留，违背 §3.1）
- **源码位置**：`MindMapAgentPanel.tsx:35-36,99-102,161`（`learnflow_mindmap_agent_msgs_${mapId}`）；`BankDrillPage.tsx:107-111`（`learnflow.bank-drill.${bankId}`）；`BankCourseDetailPage.tsx:88`；`bankExamDraft.ts:24`；`bankExamMedia.ts:3,35,57`（IndexedDB `learnflow-bank-exam-media`）；`Layout.tsx:354-366`、`SettingsPage.tsx:212-226`、`AuthGate.tsx:101,166`
- **触发路径**：同机账号 A 退出登录切到 B 时，仅清 `learnflow-offline-cache`；上述 4 处存储键不含 `[instance_id, user.id]` 前缀，残留数据会在同 ID 时恢复或送入模型上下文。
- **修复建议**：为私有键添加 `[instance_id, user.id]` 作用域前缀，拒绝认领无主旧键；在登出/切号集中清理上述 `localStorage` 前缀与 `learnflow-bank-exam-media` DB。

#### P1-10　纯 Web 提交代码题（`status="unsupported"`）仍写入错题本与复做池
- **源码位置**：`server/api_practice.py:424-429,577-588`；`server/practice_store.py:300-316`；`frontend/src/features/reader/ExerciseCard.tsx:522-561`
- **触发路径**：云端提交代码题返 `passed=False, status="unsupported"`，但仍调用 `schedule_after_attempt(..., passed=False)`，造成纯 Web 永无法通关清出的死错题与死复做任务。
- **修复建议**：`status == WEB_CODE_UNSUPPORTED_STATUS` 时跳过 `schedule_after_attempt`，并在错题本与薄弱度统计中排除 `status = 'unsupported'`。

#### P1-11　能力契约语义漂移（`unavailable` vs `needs_model`）
- **源码位置**：`packages/learnflow_core/learnflow_core/capabilities.py:40`；`frontend/src/lib/useLlmStatus.ts:47-55`
- **触发路径**：契约 1 规定无模型时返 `"needs_model"`，当前后端返 `"unavailable"`，而前端写成 `state === "ready" || state === "needs_model"`，当前仅靠双重偏差生效。
- **修复建议**：`cloud_features` 无模型时改返 `"needs_model"`，`useLlmStatus.ts:51` 改写为 `isConfigured: state === "ready"`。

#### P1-12　`server/admin_cli.py import-legacy` 仍迁入废弃 `relay.db`（运维误导陷阱）
- **源码位置**：`server/admin_cli.py:232-302,420-423`；`server/README.md:28`
- **触发路径**：命令将旧库复制到 `data/users/<id>/relay.db` 并宣称使用新 Key 即可读到旧数据，但现役服务端完全只读 `learnflow.db`，运维执行后数据不可见。
- **修复建议**：下线 `import-legacy` 并明确报错说明旧 `relay.db` 已废弃（或重写为 schema 转换器），同步修正 `server/README.md`。

---

### P2（缺陷与残留，13 项）

| 编号 | 标题 | 精确源码位置 | 问题机理与修复建议 |
|---|---|---|---|
| **P2-1** | 单组件发布覆写 `updates/version.json` 丢另一组件 | `scripts/learnflow_release.py:459-515`；`scripts/release_manifest.py:101-108`；`.github/workflows/docker-build.yml:245-254` | 单发 `web` 或 `server` 时只写入单组件且 `cmd_guard` 跳过含 `components` 清单，破坏全新安装清单。建议合并 `main` 另一组件或仅双发时写联合清单，并对每个组件执行 `guard_publish`。 |
| **P2-2** | 桌面助教 `_tool_trigger_sync` 仍调废弃 `app.services.relay.sync` | `backend/app/services/agent_tools/registry.py:2420-2434` | 仍允许 `direction="push"|"pull"` 走旧 HTTP 同步。建议改为调用 `sync_engine.sync_now(mode="both")` 并拒绝单向模式。 |
| **P2-3** | 桌面 `sync_operations` 无淘汰 & 云端 `expired` 漏显式 `rollback` | `backend/app/services/relay/sync_engine.py:868-895`；`server/sync_engine.py:1568` | 桌面表行数无限增长；云端抛 `SyncError` 前漏 `await db.rollback()`。建议桌面按 `OFFSET 512` 清理，云端补显式回滚。 |
| **P2-4** | 级联删课程/文档/批注未写 `conversation`/`message` 墓碑 | `backend/app/services/relay/sync_store.py:706-780`；`backend/app/api/annotations.py:150-161`；`server/sync_engine.py:801-900` | 对照 `course_lifecycle.py:368-369`，上述级联删除漏写会话/消息墓碑。建议补写墓碑。 |
| **P2-5** | 删号 409 后误启用进僵尸态 + 关 `sync` 授权未断连 + 回滚文件残留 | `server/admin_api.py:501-521`；`server/api_devices.py:146-158`；`server/sync_engine.py:1871-1872`；`server/course_store.py:424-436` | ① `admin_update_user` 未拦 `deleting=1` 返回 409；② `update_device_grants(sync=False)` 仅通知未中止在途同步/断连；③ 云端 `_write_version_file` 未注册 `after_rollback` 清理。 |
| **P2-6** | 生成异常兜底误标 `ready` + 导图收束流与整课问答半截吞错 | `server/generation_runner.py:900-906`；`server/mindmap_service.py:544-558`；`frontend/src/features/course-create/CourseAskPanel.tsx:56` | `run_task` 异常兜底应复用全失败判 `'failed'`；导图已输出 delta 后异常应 `yield error` 而非 `done`；`CourseAskPanel` 有 `acc` 时应同时显示错误提示。 |
| **P2-7** | `/api/relay/system/version` 未校验 `X-LearnFlow-Web-Version` | `server/api_system.py:235-242` | 非法值会被原样回显并因 `_semver_key` 退回 `(0,0,0)` 误报 `has_update: true`。建议用 `_VERSION_RE.fullmatch` 校验。 |
| **P2-8** | `saveBlobAs` 降级下载误弹「打开下载目录」调 404/403 | `frontend/src/lib/api.ts:207-237` | 仅应在 `isDesktopShell()`（或 `local_admin`）附带该按钮，浏览器端改为「已开始下载（文件名）」。 |
| **P2-9** | `AuthGate.tsx` 缺 `api_version` 拦截，本地/LAN 未等能力响应先挂子页 | `frontend/src/components/AuthGate.tsx:117-137` | 增加主版本号校验与不兼容升级提示；非桌面壳本地访问等待能力探测后再挂载业务路由，避免先刷一轮 401。 |
| **P2-10** | `streamSSE` 未抛 `ApiError` 致 4xx 误贴「网络错误」前缀 | `frontend/src/lib/sse.ts:53-65`；`AssistantPanel.tsx:444-449`；`SnapSolvePage.tsx:154-155` | 失败时改抛 `new ApiError(detail, res.status)`。 |
| **P2-11** | 云端助教缺数学绘图与导图读取工具及 `meta.plots` 持久化 | `packages/learnflow_core/learnflow_core/assistant_tools.py:267-292`；`server/api_assistant.py:295-303` | 补齐 `render_math_plot`、`list_mindmaps`、`get_mindmap` 工具，并在 `build_meta` 持久化 `plots`。 |
| **P2-12** | 设置页与导入页细节（缺 `vision` 槽位、内部文案、命令暴露、导入提示） | `SettingsPage.tsx:33-38,383-532,876`；`CloudPairingCard.tsx:218`；`ServerUpdateCard.tsx:168-194`；`ImportPage.tsx:488` | 建议增加可选 `vision` 模型槽位；移除 `批次 5 ·` 内部标签；对普通 `cloud_user` 折叠部署 CLI 命令；对齐拍照导入页知识点提示。 |
| **P2-13** | Web Nginx 未托管 `/favicon.ico` 与 `/robots.txt` | `frontend/nginx.conf:165-167` | 增加 `location = /robots.txt` 与 `location = /favicon.ico`，避免根路径兜底 404。 |

---

## 第四部分：架构清理与重构清单

### 已核查合规的架构底线
- **单向依赖红线**：`packages/learnflow_core` 全量 AST 扫描反向 import（`app.*` / `server.*` / `backend.*`）为 **0 处**。
- **双入口打包隔离**：`frontend/dist/assets/*.js` 未混入任何 `@tauri-apps` / `__TAURI` 依赖；`frontend/src/entries/desktop.tsx` 未注册 Service Worker。
- **已删路径引用**：`backend/app/prompts/` 与 `frontend/src/main.tsx` 在构建/打包/CI/脚本中已无失效引用。

### 4.1 发布前建议同步清理（P2 减负包，8 组）

1. **生产镜像构建卫生（D1）**：`.dockerignore:1-69` 补充排除 `server/test_*.py`、`server/_test_support.py`、`server/*.md`、`server/docker-compose.yml`，防止 20+ 测试文件与联调文档打入生产镜像。
2. **Compose 危险残留（D2）**：删除 `server/docker-compose.yml:75-92` 中挂载 `/var/run/docker.sock` 的 `watchtower` 服务块（`profiles: ["ops"]`）。
3. **依赖声明对齐（D3）**：`frontend/package.json` 补 `@tauri-apps/api`、删 0 引用 `zustand`；`backend/pyproject.toml` 补 `websockets`；`server/requirements.txt` 删 0 引用 `pydantic-settings`、`aiofiles`。
4. **桌面构建静态资产污染（D4）**：`frontend/vite.config.ts:40-96` 与 `frontend/index.html:8`，在桌面构建中剔除含未替换占位符 `__LF_WEB_BUILD__` 的 `sw.js` 与无用 manifest。
5. **占位清单与版本源（D5）**：`updates/version.json`、`web-updates/version.json`、`server-updates/version.json` 当前为 `published: false`、全零 digest 及 `2027-01-01` 时间戳，正式发版前须经 GHCR workflow 替换；明确 `packages/learnflow_core/pyproject.toml` 版本同步归属。
6. **编码卫生**：`server/admin_db.py` 文件头含 UTF-8 BOM（`U+FEFF`），建议去除以免影响原生 `ast.parse`。
7. **死代码与旧中转清理（严格注意依赖顺序）**：
   - 先修 **P2-2**（`registry.py:2420-2434` 改调 `sync_engine.sync_now`），再删 `backend/app/services/relay/sync.py`（76 KB）。
   - 先抽离 `validate_llm_base_url`（`server/llm.py:46-57`），再删 `server/llm.py`、`server/db.py`（235 KB）、`server/prompt.py` 并精简 `server/tenancy.py` 中 ~230 行旧 `RelayDatabase` 逻辑。
   - 删除 `server/main.py:91-111,349-2238` 约 1,880 行 `_legacy` 死路由（仅保留一条 `GET /api/documents/{doc_id}/executions -> 503` 以兼容 `test_batch3_final.py:508`），并将 `/api/settings` 拆入 `server/api_settings.py`。
   - 清理 `backend/app/api/relay.py` 中指向云端 503 的旧透传（`server-llm*`/`system/update`/无用 `ai-mode`）与 `server/tunnel.py` 旧 HTTP `dispatch_request`/`dispatch_full`。
   - 删除前端 4 个 0 引用死文件（`RelaySettingsCard.tsx`、`relaySync.ts`、`serverRestartProbe.ts`、`ServerUpdateDialog.tsx`）、`api.ts` 中 8 个旧中转函数，清理 5 处 `isRelayServer` 死分支与 `relayAiMode.ts`。
8. **过时/损坏测试清理（F1/F2）**：删除或迁写已完全失效的 `server/test_server.py`、`scripts/test_relay_e2e.py`、`scripts/tombstone_regression.py`；随 `tunnel.py` 清理同步更新 `server/test_admin.py:197-232` 与 `server/test_batch*.py` 的旧隧道 monkey-patch。

### 4.2 延后整理（P3 / 发布后重构）

- **跨端 `learnflow_core` 收口（C1/C2/C4）**：让 `backend/app/` 逐步切换至已存在的 `learnflow_core.{bank,practice,mindmap,assistant_tools,math_plot}`（优先 `math_plot` 安全校验），并抽离 `highlight_compare`、`exports`、`assistant_context`、日期口径与题库 DTO Schema。
- **内部重复与历史残留（C3/A7/A8/B4/D6/D7/E3）**：合并 `server/main.py` 与 `server/tenant_config.py` 设置读写；评估移除 `admin_db.site_settings` 与 `server/main.py` 旧 `/app/` SPA 托管；停写孤儿表 `SyncTombstone`；按兼容窗口清理 `api_sync.py` 503 占位路由、`server/config.py` 废弃环境变量、`server/auth.py` 过时注释、本地 `server/data/` 62 个测试残留文件；统一 `isDesktopShell()` 入口。

---

## 第五部分：建议修复顺序与未验证范围

### 建议执行顺序
1. **阶段 A（P0 + P1 修复）**：修 P0-1/P0-2（含 `useLlmStatus` 重构）→ 修 P1-1~P1-4（生成/流/CI/分片核心回归）→ 修 P1-5~P1-12（Web 完整性、账号存储隔离、契约语义、`import-legacy`）。
2. **阶段 B（P2 修复 + 发布前清理包）**：修 P2-1~P2-13 并按依赖顺序执行 4.1 节 8 组发布前架构清理。
3. **阶段 C（四模式全量回归）**：覆盖桌面壳、本机普通浏览器、局域网浏览器、独立 Web（零节点）、混合模式（双端同步 + 本地节点推理）。
4. **阶段 D（发布准备检查）**：核对桌面/Server/Web 独立版本号、部署配置、更新机制、README 与发布文档（未经授权不实际发版）。

### 未验证范围（静态审核与本地隔离复现未覆盖）
- Docker 实机构建、Compose 启停与仅重建 Web 保持 Server ID（按用户要求跳过）。
- 真实付费 LLM 网关的 SSE 方言与非标准 `finish_reason` 行为。
- GitHub Actions / GHCR 真实多架构构建、`git push origin HEAD:main` 权限与分支保护。
- 桌面 NSIS 安装包升级/卸载与多平台 WebView2 行为。
- 提交瞬间跨库（`admin.db` vs `learnflow.db`）撤权微秒级并发竞态、64 MiB 弱网分片同步延迟与长期 SQLite 体积膨胀、以及跨标签页切号瞬间的延迟响应注入。
