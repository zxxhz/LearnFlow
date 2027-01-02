# LearnFlow 桌面、局域网与独立 Web 拆分方案

设计定稿 · 基线为 v0.6.8（cd93036）附近的当前工作区 · 未实施。本次已整合[源码级审核建议](./LearnFlow-Web拆分方案源码级审核建议.md)、[审核回复](./LearnFlow-Web拆分方案审核回复.md)结论、公开首页方案 A 决策及批次 0 四份短契约。文中的新接口、状态和验收条件均为设计目标，尚未实施或进行端到端验证。

## 1. 产品边界与技术选择

**验收标准是新用户只有浏览器和一个云端账号，从空库开始完成学习。** 管理员只部署云端服务，电脑从未安装 LearnFlow，没有历史同步数据，没有在线 Worker。用户能创建或导入课程、生成和编辑讲义、做题、复习、使用助教、导出，在另一台设备继续。需要 AI 时使用租户配置的云端模型。没有模型时仍可手工建课、导入文本、阅读、批注、做已有题和导出。这里的独立指脱离桌面客户端，访问服务器仍需要网络。

| 决策 | 推荐做法 | 原因 |
|---|---|---|
| 代码 | 保留单仓库、一个 React 工程、两个应用入口 | 业务页面改一次即可，桌面与浏览器能力各自装配 |
| 服务 | 共享 Python 学习模块，两个独立 FastAPI 启动入口 | 云端容器不启动桌面后端，不要求配对 |
| 数据（已确定） | 桌面沿用本地 SQLite，云端每个用户使用一个独立的 `learnflow.db`，逐步统一学习数据模型 | 用户之间不共享学习库，便于单独备份和恢复 |
| 部署（已确定） | 一份 Compose，Web 和 Server 两个业务镜像，中转内置于 Server | 前端可独立更新，桌面端按需连接 |
| 节点 | 只提供经授权的模型推理，数据同步单独协商 | 节点上下线不改变 Web 数据来源或业务执行位置 |
**产品定位已确认。** 以混合模式为目标。桌面和网页各自能独立学习，连接后支持双向同步和可选中转。电脑关机不影响云端学习，云端不可用不影响桌面本地学习。网页运行代码暂缓，桌面执行功能保留。先验收整体框架，再逐项实现学习功能。

**范围已确认。** 按全新安装设计，不迁移原有账号和数据，不额外维护旧路径别名、旧同步协议或旧镜像升级过渡方案。使用新的空数据卷，不读取、覆盖或删除原部署的数据。第 2 节和附录仅记录源码基线。
### 1.1 四种使用场景与数据归属

| 场景 | 从哪里打开 | 业务执行及数据来源 | 依赖 |
|---|---|---|---|
| 桌面 | Tauri 桌面壳 | 本地 FastAPI、本机 SQLite 与文件 | 电脑运行，无需云端账号 |
| 局域网（保留） | 同网手机、平板或电脑访问桌面端生成的链接 | 与桌面共用同一个本地后端、数据库和文件，修改直接写入本机 | 电脑开机、应用运行且已启用局域网访问，无需 Docker 或云端 |
| 纯 Web | 云端域名下的 `/app/` | Server、每账号一份 learnflow.db 和受管文件 | Web 与 Server，无需安装或连接桌面端 |
| 混合 | 同时使用本地端与云端网页 | 各自读写自己的库，经配对后显式同步，可选用桌面模型 | 任一侧失联时另一侧仍可独立学习 |

局域网复用桌面服务，混合模式组合两套已有服务。前端只构建两份，云端只部署两个业务镜像。手机从局域网链接改用云端网址时会进入另一份数据，页面应明确标注「本机学习库」或「云端学习库」。本机失联时提示重连，不自动改投云端或上传未同步资料。

```text
桌面壳 ────────┐
              ├─ 本地 FastAPI ─ 本机 SQLite + 文件
局域网浏览器 ──┘        │
                       │ 可选配对，双向同步与模型推理分开授权
                       ▼
云端浏览器 ── Web / Nginx ── Server ─ 每用户 learnflow.db + 文件
```

**实施顺序**　先完成第 8 节批次 0 的双入口、共享核心、身份隔离和双镜像联调。框架验收后，以两章 Markdown 导入验证业务复用，再按学习模块逐步开放。

## 2. 现状核查

静态比对 backend/app/api 的 21 个业务路由模块与 server/main.py、api_sync.py、api_system.py。168 个本地显式 HTTP 操作中 66 个能按方法与路径模板匹配，102 个未匹配。附录逐项列出。**这是路由差异，不能当作功能完成率。** 部分未匹配请求能被通用 AI 路由处理，部分匹配接口在节点离线时只返回空列表，还有桌面专用接口无需移植。

| 位置 | 当前行为 | 影响 |
|---|---|---|
| frontend/src/main.tsx、lib/basePath.ts、components/AuthGate.tsx | 同一 React 入口处理令牌、PWA、根路径及 /app/，部分逻辑按部署路径推测云端 | 改子路径可能影响登录体验 |
| components/Layout.tsx、lib/api.ts | 查询 relay/config 决定界面和更新弹窗，业务、同步、系统更新请求混在一起 | 云端能力和节点状态容易混淆 |
| server/main.py 的课程和文档端点 | 云端能读取已有课程与正文，创建、确认大纲、生成和进度缺少成套云端处理 | 有同步数据的账号能掩盖空库问题 |
| server/main.py 的练习、错题、执行历史 | 部分请求在无 Worker 时返回 [] | 必须用已知非空样本验证，不能只看 HTTP 200 |
| server/main.py 的 proxy_api_catch_all | 白名单 AI 问答可云端处理，部分普通请求和进度流依赖隧道 | 问答成功不代表课程任务已经执行或落库 |
| backend/app/core/db.py、services/generation/pipeline.py | 全局引擎、会话工厂、固定文件目录、按 course_id 保存的进程内任务及订阅 | 直接挂载桌面路由会丢失租户边界，重启后也缺少恢复依据 |
| server/tenancy.py、server/db.py | 按用户选 relay.db，sqlite3 表保存同步内容和云端数据；桌面使用 SQLAlchemy 异步模型 | 两个库结构不同，不可直接切换连接串 |
| Dockerfile、server/docker-compose.yml | 镜像将前端构建到 /app/static，业务服务同时负责 /app/、管理后台和隧道 | 拆分后由 Web 提供公开首页和学习应用，管理后台及隧道仍由 Server 提供 |

## 3. 前端拆分

先在 frontend/src 内整理，保留现有构建工具和依赖锁。通过两个薄入口调用同一个启动函数，按需提取包，避免先搬动全部页面。

```text
frontend/src/
  entries/desktop.tsx       本地构建入口，供桌面壳和局域网浏览器共用
  entries/web.tsx           云端构建入口，处理 /app/、PWA 和云端会话
  app/                      路由、布局、主题、QueryClient、能力上下文
  features/                 共享学习页面，保留已有目录
  components/               公用阅读、表单、弹窗、状态组件
  lib/api/                  按课程、题库、助教、同步、系统拆请求
  platform/                 桌面与浏览器的平台实现
```

| 现有模块 | 共享 | 独立维护 |
|---|---|---|
| home、dashboard | 首页、统计图、最近学习、空状态 | 云端首次引导进入建课和模型设置；桌面展示本地初始化 |
| course-create、import-course | 大纲编辑、切章预览、生成进度、失败重试 | 浏览器上传文件，桌面允许系统选择文件；业务接口都接收文件内容 |
| reader、wrongbook、bank、mindmap、solve | 阅读、批注、答题、判分展示、导图编辑、拍照、AI 流式交互 | 相机、剪贴板、下载、通知、运行环境按平台适配 |
| settings | 学习偏好、外观、模型配置表单和连通性反馈 | 桌面更新、镜像源、目录、局域网、工具链留在本地；云端提供账号、模型用量、会话与数据导出 |
| lib/api.ts、sse.ts、types.ts | 请求和错误格式、取消、进度事件、业务类型 | 注入认证与网络地址；按功能拆请求，原 api.ts 临时重导出 |
| lib/updater.ts、notify.ts、main.tsx | 共用通知接口 | 仅在 Tauri 环境动态加载桌面桥；局域网浏览器不初始化桌面功能，云端 Web 加载 Service Worker |
| server/admin_ui | 可共用基础样式和接口类型 | 继续独立管理后台，管理凭据和升级权限不下放给学习页面 |

**环境和能力分开表达。** 保留桌面局域网浏览器访问。浏览器既可能连接本地后端，也可能连接云端。`APP_BASE` 仅用于路由、静态资源和 PWA 作用域，严禁再用于推断部署环境（批次 0.1 清除 `AuthGate.tsx` 等处的 `APP_BASE !== "/"` 判定，并覆盖桌面壳、本机浏览器、局域网浏览器和云端浏览器四种访问场景验证）。

| 访问端 | deployment | runtime | 页面基路径 | 认证与能力 |
|---|---|---|---|---|
| 桌面壳 | local | tauri | `/` | 本机访问校验，允许桌面桥和本机管理 |
| 本机浏览器 | local | browser | `/` | 回环访问，默认只开放学习能力，不授予桌面管理权限 |
| 局域网浏览器 | local | browser | `/` | 本机签发的局域网凭据，允许学习操作 |
| 云端浏览器 | cloud | browser | `/app/` | 云端学习会话，按租户与功能授权 |

部署类型由后端给出，运行环境由前端检测。运行环境仅控制交互与平台适配，服务端独立检查每项权限。浏览器访问本机回环地址也不得自动获得 Tauri 桥。两个构建都使用同源相对 API 路径，局域网浏览器不得请求手机自身的 localhost。

#### 契约 1：能力查询与首屏门控（`GET /api/capabilities`）

桌面壳、局域网浏览器和云端学习应用均在挂载学习页面前请求 `GET /api/capabilities`，只有云端公开首页 `/` 无需此调用。采用可选认证，匿名也能取得部署类型，有凭据时先校验再生成响应。不得直接加入跳过身份解析的公开白名单。凭据失效返回明确的重新认证状态，禁止使用缓存身份继续访问。能力响应禁止缓存，业务接口仍强制鉴权。

- **基础字段**：`deployment`、`api_version`、`instance_id` 和 `auth_status`。`instance_id` 是安装时生成、重启后稳定的非敏感随机标识，不使用硬件信息。`auth_status` 为唯一状态来源，`authenticated` 由它派生。无凭据且无本机授权时为 `anonymous`，提交了失效、无效或已撤销的凭据时为 `expired`，两者均返回 `authenticated: false`、`user: null`、`access_scope: null`，仅公开部署级能力占位，不返回用户或节点信息。
- **已授权响应**：`auth_status: "authenticated"`、`authenticated: true`、`user: { id, name, session_gen }`、`access_scope` 和实际 `features`。本地端返回本地学习空间身份，无需云端用户。后端按可信身份和请求来源确定 `local_admin`（已验证桌面管理权限）、`local_browser`（本机普通浏览器）、`lan_client`（局域网用户）或 `cloud_user`（云端学习账号）。不采信前端自报的角色或运行环境。回环来源本身不授予管理权。
- **前端门控流**：桌面本机校验通过后直接进入，局域网未授权时提示使用本机访问链接，云端未登录时显示登录页；服务端不可用（5xx / 网络失败）展示重试页；API 版本不兼容时禁止写入并提示升级。身份未确认、服务不可用或版本不兼容时均不得挂载学习页面。登录成功后复查身份，再以 `[instance_id, user.id, user.session_gen, access_scope]` 的稳定序列化结果 作为键挂载账号级组件树并恢复原深链接。

```json
{
  "deployment": "cloud",
  "api_version": "1.0",
  "instance_id": "inst_example",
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

页面按能力显示操作和可行动的原因。`local_worker` 断开只影响节点功能。模型配置成功后刷新能力，无需重登。切换账号时取消旧请求和 SSE、清理 Query 缓存、切换 offlineCache 作用域；禁止未识别账号时读取旧缓存。PWA 仅缓存明确允许且带版本的静态资源，不缓存认证、私有 API、管理页面和事件流。服务端仍逐请求鉴权。

### 3.1 私有状态清单与账号切换

| 位置 | 要隔离的内容 | 处理 |
|---|---|---|
| features/mindmap/MindMapAgentPanel.tsx | 当前按导图 ID 恢复对话，再将 history 发给模型 | 读取、保存、删除和发出 history 前均核对归属；旧无主历史不自动认领 |
| features/bank/bankExamDraft.ts、bankExamMedia.ts、BankDrillPage.tsx | 模考题、草稿、作答进度、IndexedDB 媒体 | 同一账号和同一次考试才能恢复，切换时释放临时图片 URL |
| lib/offlineCache.ts、lib/api.ts、React Query | 缓存响应、请求去重、失败重放 | 不依赖可变全局 activeScope 决定迟到响应写入位置；未确认身份禁止读写私有缓存 |
| reader、settings、页面状态和浏览器存储 | 阅读位置、搜索、持久草稿、待确认工具、表单、模型配置 | 检查 localStorage、sessionStorage、IndexedDB 和内存；只共享主题等明确无用户内容的偏好，不缓存模型密钥 |
| public/sw.js、跨标签页 | 导航响应、旧页面、注销前打开的流 | 仅缓存明确允许且无身份信息的应用壳与静态资源，显式直通 `/api/`、`/auth/`、`/admin/`、`/ws/`；缓存名绑定 Web 构建标识，激活清理仅限本应用缓存名前缀（严禁误删同源其他缓存）；通知其他标签页撤销旧会话，恢复焦点时复核 |

私有键包含服务实例标识、账号稳定 ID、资源类型和 ID，不能只用域名、路径或令牌前缀。请求及订阅捕获发起时的账号与会话代次。切换先使旧代次失效，再取消请求、清空旧视图和待发送队列，重建账号级组件树。异步回调在展示、写缓存和发送模型上下文前复核代次，旧结果直接丢弃。旧版无主私有缓存隔离待清理，禁止在首个登录者名下自动恢复。

### 3.2 局域网访问与凭据分离

1. 沿用桌面「设置 → 数据与安全 → 局域网访问」。默认仅回环监听，开启后按当前机制重启生效。界面区分配置值与实际监听状态。仅本机管理操作可切换开关、复制含凭据链接和轮换令牌。沿用本地配置端口，默认 8420。建议只在可信局域网启用。
2. 局域网链接只用于本机授权，验证后清除地址栏凭据。关闭时立即拒绝新的远程请求并断开远程流，重启后恢复仅回环监听。轮换令牌后旧链接、旧会话和在途订阅失效。禁止将带令牌链接写入访问日志、PWA 缓存或同步包。
3. 局域网可阅读、导入、批注、答题和调用本机已配置的学习模型。默认禁止访问系统目录、安装更新和工具链、运行用户代码、读取或更改模型及中转密钥、导出整库备份、修改局域网开关或发起配对。普通学习资料导出按业务权限提供。服务端也要拒绝越权直调及助教工具调用，隐藏按钮仅用于界面呈现。
4. 云端浏览器用访问 Key 向 `/auth/verify` 换取可撤销的不透明 HttpOnly 会话，公网启用 Secure，写操作校验来源并防止跨站请求。浏览器不保存长期 Key，不自动附带本地 `lf_access_token`。云端学习会话、管理员会话和配对设备凭据分别验证，不能互相替代。退出、轮换、禁用与解绑按作用域撤销会话。

**批次 0.3 的后端约束**

- 云端在 `admin.db` 新建独立的 `user_sessions` 表，记录会话令牌摘要、账号、签发代次、过期与撤销状态。`/auth/verify` 只签发不透明会话 Cookie，不回写原始 Key。浏览器写请求校验来源并防 CSRF。登出撤销当前会话，访问 Key 轮换或账号禁用撤销该账号全部学习会话。旧 Cookie 重用不得取得私有数据。
- 本地 `_AccessGuard` 对 `GET /api/capabilities` 进行可选认证，先解析身份再返回相应状态；不豁免其他业务接口。学习用户只允许访问已授权的学习操作。`lan_client` 与 `local_browser` 禁止执行代码及访问 `/api/runtime/*`、`/api/system/*`、`/api/relay/*`、`/api/update/*` 等管理接口。`GET/PUT /api/settings` 按学习偏好字段白名单读写，拒绝越权字段，不能提交部分越权更新。桌面管理需额外校验桌面壳持有的本机授权。现有桌面壳依赖 `/api/system/access-info` 启动探测，改用只含服务标识与就绪状态的本机探测接口，同步更新桌面壳检测，不对普通浏览器暴露令牌或管理配置。
- 仅 `entries/web.tsx` 在云端学习应用注册 Service Worker。`entries/desktop.tsx` 在桌面壳、本机浏览器、局域网浏览器均不注册，公共首页也不注册。

## 4. 后端共用范围

建议在仓库根增加 packages/learnflow_core，使用本地 Python 包。桌面打包和服务器镜像分别安装。依赖方向为两个应用引用共享包，共享包不导入 app.main、server.main、桌面配置或云端管理员模块。第一批仅提取一条可跑通的课程导入链，再按业务迁移。

| 业务与当前来源（backend/app 下） | 两端共用 | 各端负责 |
|---|---|---|
| schemas、models、core/sse.py | 学习数据结构、校验、业务错误、事件格式 | 认证、会话工厂、迁移入口、异常到 HTTP 的映射 |
| services/imports.py、docparser.py、pdf_extract.py、images.py | 解码、章节切分、内容块、文本层提取、图片预处理 | 上传限额、临时目录、归档、OCR 模型来源 |
| services/generation、revision.py、anchoring.py | 大纲、章节、知识点、索引、高亮、修订与批注重定位 | 任务调度、持久化、文件路径和模型调用 |
| services/bank*.py、exercise.py、quiz.py、revisit.py | 题库解析、组卷、判分、重判、错题、复习计划 | 事务与并发控制；用同一批题对照 server/prompt.py 和 server/db.py 的旧规则 |
| services/mindmap.py、exports.py、search.py、profile.py | 导图操作、导出格式、检索规则、学习画像 | 文件下载、索引存储、访问权限和数据保留 |
| services/assistant.py、agent_tools、context.py、prompt.py、llm | 上下文、提示词、工具参数、流事件、模型协议适配 | 云端模型和用量按租户，桌面读取本机设置；工具执行按授权能力筛选 |
| services/execution、api/math.py | 代码块展示、可移植的数学处理 | 工具链与代码执行保留在桌面，网页本期不提供运行入口 |
| services/relay、api/system.py、settings.py、runtime.py | 学习偏好和同步数据格式 | 桌面目录、备份路径、安装升级、令牌、局域网只在本地；云端有自己的租户导出和管理员备份 |
| server/auth.py、admin_*、tenancy.py、api_system.py、tunnel.py | 仅共享必要协议定义 | 云端账号、权限、配额、运维、服务更新和节点管理 |

#### 契约 3：学习空间（`LearningWorkspace`）与隐藏耦合治理

**调用边界。** 共享用例显式接收 `LearningWorkspace`（不读取全局配置、全局会话工厂或固定目录）：

- `workspace_id`：桌面固定 `"local"`，云端由认证后服务端按租户确定，禁止请求体自行指定。
- `session_gen`：每次禁用、密钥重置或删号递增，用于拒绝迟到写入。
- `files_root`：桌面为本地 `data/`，云端为 `data/users/<id>/files/`。库内 `file_path` 统一存相对 `files_root` 的纯 POSIX 路径；同步接收端重新校验归属与路径范围，不信任来源端传入的本机路径。
- `session()`：返回当前学习库的 `AsyncSession`。
- `secret_box`、`llm_client_factory`、`task_scheduler`：分别负责密钥加密、模型客户端池与任务调度。

桌面适配器注入本地单库和本机目录；云端适配器在认证后绑定租户库与目录。先复用纯函数，再将带全局依赖的流程改为传参。路由中表单解析、事务和业务工作分离，只有请求及返回完全一致的路由才共享注册。

**旧库退场边界。** 新云端学习业务只接入 `learnflow_core` 与租户 `learnflow.db`，不给旧 `RelayDatabase` 增加双库兼容层。保留 `admin_*`、`auth`、`tunnel` 等可用底座模块并逐项替换其对旧库的间接引用，按实际调用链核验（不能仅凭附录路径匹配度推断耦合）。保留判分、解析与统计规则及测试样本。批次 0.2/0.3 启动后验收未创建、未初始化 `relay.db`。

**五处隐藏耦合治理：**

1. **模型客户端池**：按 `workspace_id + 模型配置 ID + 服务端点 + 凭据版本` 管理，具备容量上限、闲置回收及在途保护；轮换或禁用后旧客户端停止接新请求，排空再关闭。 主模型、轻量模型和视觉模型分别解析生效配置；验证同账号多端点切换不串用凭据。
2. **密钥存储**：分平台注入 `SecretBox`（桌面沿用 DPAPI；云端使用环境变量主密钥列表 `SERVER_SECRET_KEYS="new,old"` 与带版本前缀的密文，写用第一把、读按序解密以支持平滑轮换，并验证主密钥备份与恢复）。云端缺少有效主密钥时拒绝持久化模型密钥，保留非 AI 学习功能。 轮换时分批重加密存量密文，核对剩余旧版本记录为零并验证恢复后再从运行配置移除旧密钥。备份所需历史密钥独立保管。
3. **Prompt 模板**：随 `packages/learnflow_core` 发布并改用 `importlib.resources` 加载；同时验证包安装、PyInstaller 打包与 Server 镜像从任意工作目录均能正常加载。
4. **异步 SQLite 引擎池**：限制最大活跃实例，淘汰或删号前排空在途引用计数（`refcount`）再 `dispose()`。暂不规定每次淘汰都强制 `WAL TRUNCATE`，按 WAL 增长与维护策略处理，测试忙库时不影响其他账号。
5. **新库初始化**：云端新租户 `learnflow.db` 仅执行目标表结构与版本管理；桌面历史老库补丁与固定条数裁剪（如 `llm_usages` 仅留 5000 条）不进入云端启动流程。


## 5. 独立 Web 的关键业务路径

### 5.1 从空库创建第一门课

1. 管理员在现有管理后台生成用户访问 Key。用户从公开首页 `/` 点击已启用的「进入学习」入口或直接访问 `/app/`，经 `/auth/verify` 登录，获取身份及能力。初始化空学习库和存储目录，学习首页显示「导入讲义」「手动建课」「AI 建课」。不显示必须连接客户端的提示。
2. 首个改造用例为 Markdown 导入。复用 imports.py 的 /api/courses/import/analyze 与 /api/courses/import。预览返回短期导入 ID。确认后持久化原文、课程、文档、段落索引。无模型时用文件名、标题和规则切分；知识点和出题可稍后补做。上传失败清理临时文件，带同一确认标识的重试不重复建课。
3. 手动建课和 AI 建课共用课程结构。AI 路径沿用 POST /api/courses、PUT /api/courses/{id}/outline、POST /api/courses/{id}/generate、GET /api/courses/{id}/progress。AI 大纲允许编辑，生成在云端排队。章节完成即可阅读，失败只重试该章。保留原有响应字段，新增任务信息通过可选字段或独立任务查询返回，避免改坏现有 UI。
4. 阅读后创建批注、定位文本、修改章节、对比高亮、重新生成、检索和导出。重生成产生新版本；旧批注匹配失败列为待重新定位，禁止静默丢弃。Markdown、HTML、笔记导出从当前租户的正文和批注生成。
5. 第二批加入文本 PDF、扫描 PDF、图片转写。复用现有 PDF 页数和上传体积限制，文本层优先；扫描件和图片需要视觉模型。云端安装对应解析依赖，限制并发、临时空间和处理时间。浏览器不传电脑路径。

#### 批次 1 接口契约与无节点样本

下表路径省略 /api。新接口在能力协商后使用。导入和手工建课走同一文档保存逻辑，手工建课不调用当前会运行 generate_outline 的 [POST /courses](../backend/app/api/courses.py#L58)。

| 操作 | 新库读取与写入 | 验收样本 |
|---|---|---|
| POST /courses/manual（新增） | 提交 title 和有序 chapters，每章含 title、markdown；校验后创建课程、章节及正文版本，返回课程与章节 ID | 无文件、无模型输入两章，重复提交同一请求只创建一门课 |
| POST /courses/{id}/documents、PUT /documents/{id}/content（新增） | 增章或以 base_revision 保存正文；版本过旧返回 409，保留编辑稿 | 两页并发编辑，旧页保存不得覆盖新页 |
| POST /courses/import/analyze、POST /courses/import | 预览只写租户临时区，确认才入学习库并发布正文 | 两章 Markdown，重复确认、错账号、过期与重新预览 |
| GET /courses、/courses/{id}、/documents/{id}/content、/search | 读当前学习库、正文版本及索引 | 空库返回空列表，缺失资源 404，第二章关键词命中 |
| GET、POST /documents/{id}/annotations，PATCH、DELETE /annotations/{id} | 按文档版本和锚点保存、修改、删除 | 两条批注删一条，重启只剩另一条 |
| GET /courses/{id}/export.md、export.html、export-notes.md 和 /relay/export | 单课导出和账号快照使用相同学习空间，账号导出保留 JSON、ZIP 格式 | 核对正文、批注、账号归属及 ZIP 文件，不含模型凭据 |

**导入确认。** 两端只在预览时上传文件，确认统一提交 import_id + spec。预览绑定账号、文件摘要、顺序和版本，建议未确认有效期 30 分钟。确认重新校验切片范围和租户，跨账号返回 404，已过期返回 410 并引导重选文件。临时文件在成功、超时、删号时清理，启动时补扫。已确认记录保留与课程的对应关系，重试先查结果，不因临时文件已删而二次创建。

新写请求按租户、操作、请求 ID 保存输入摘要与结果，同键异参返回 409，同一导入 ID 并发确认由唯一约束收敛。

### 5.2 课程练习与题库分别补齐

- **课程练习**。backend/app/services/relay/sync.py 已把 exercises 和 exercise_attempts 放进上传包，server/db.py 的 _UNSUPPORTED_SYNC_ENTITIES 仍明确不保存这两项。server/main.py 在节点离线时可能给练习和错题返回空数组。新增练习、作答、错题状态及复习记录的云端持久化，接入 exercise、quiz、revisit。先用一份已答错的数据验证重开仍可见，再验撤销、重做、桥接题和当日复习。
- **独立题库**。保留现有抽题、作答和统计，补齐本地 bank.py 的文件导入、粘贴解析、批量替换、标记、知识点关联、AI 补全、导出与删除。替换题目时同事务更新关联和重判结果。作答沿用前端 attemptId，服务端按租户及请求 ID 去重，防止重试双计分。
- **统计与画像**。课程习题和独立题库分别统计再汇总。同一作答不因同步重复计入。学习时长、掌握度、画像、复习摘要和搜索均查本账号数据，不能只显示本地过去同步来的摘要。

### 5.3 AI、思维导图和代码练习

- 新纯 Web 账号默认使用云端模型，提供连接测试和视觉能力提示。保留现有 cloud/local/auto 用户偏好；明确选 local 时节点离线提示切换，不擅自把内容发到其他模型。server/llm.py 的通用 SSE 问答不能替代结构化大纲、章节持久化、工具确认或导图修改。每个写操作有明确业务入口，云端保存消息、工具确认和用量。

**混合模式的本地模型边界。** 云端负责读取云端课程、组装上下文、创建任务、验证结果并写入云端学习库。本地节点只接收获准的推理输入，返回流式结果、用量或错误。禁止将完整的建课、修改课程或调用工具的 HTTP 请求转发至桌面业务接口。桌面不需要拥有相同课程，也不应因推理产生本地课程副本。同步授权与模型授权独立。auto 仅在用户允许的范围内选择模型；推理中断且结果未知时按第 5.5 节处理，不静默重放。
- 思维导图从当前列表、详情扩展到新建、导入、生成、编辑、删除、导出、节点问答和 AI 修改确认。版本冲突提示另存或重新加载。工具调用按租户和资源再次鉴权，网页不能通过助教执行桌面系统操作。
- 数学绘图与修复复用 `api/math.py` 的表达式约束和渲染逻辑，补齐服务镜像依赖。重计算按阶段隔离：批次 0 确认调度接口与资源预算；批次 2 接入 PDF、图片解析前实现限流与子进程隔离；批次 4 覆盖数学绘图。隔离需支持总并发上限、单任务预算、超时后真正终止失控子进程并回收资源。子进程仍共享容器内存限额，不能单凭进程池宣称消除 OOM 风险；需在并发重计算时观测其他账号的 API、SSE 与隧道响应。
- 网页保留代码展示、编辑和 AI 讲解。隐藏运行和安装工具链入口，要求运行才能验证的练习明确提示限制，不自动判为通过。云端拒绝执行请求且不转发至在线节点。桌面 POST /api/executions 保持原有行为。浏览器本地运行留待后续单独评审。

### 5.4 生成任务和进度

当前 pipeline.py 以进程内任务、订阅队列和固定目录为主。首版建议单个云端业务进程配每租户持久化任务表，无需先引入外部消息队列。任务记录任务 ID、类型、资源 ID、输入版本、去重键、状态、章节检查点、重试次数、时间与错误。调度器从管理员库中已启用的租户清单发现待恢复任务，限制每账号和全局并发。

- 提交时先落库再应答。运行时用明确的租户 ID 建立新的会话，禁止后台任务沿用请求连接。模型调用期间不持有长写事务。
- 每章先写临时文件，校验后发布独立版本文件，短事务提交文档引用和进度。失败清理孤立文件。取消和删除校验任务版本，防止晚到的结果复活已删课程。 启动时核对缺失引用，先保护 staged 输出和活跃任务，再清理超过保留期且无引用的孤立文件。
- SSE 沿用[桌面进度接口](../backend/app/api/courses.py#L412)先订阅再取快照的顺序。订阅按租户和任务隔离，快照携带已提交序号，随后只消费更高序号。进度和终态与序号一同持久化，提交后才通知。出现序号缺口、队列溢出、重连或长时间无事件时重新查快照，终态不可回退。页面断开不取消任务。多进程前需增加认领租约和跨进程通知或轮询。

### 5.5 模型调用恢复和用量（契约 4：简化版状态机）

[server/llm.py](../server/llm.py#L162) 的 recorded 只在一次执行内有效，[用量表写入](../server/db.py#L4635)独立提交。保留实际用量统计，不将其解释为已有用户收费机制。

1. 同一逻辑步骤以租户、任务、章节、操作、输入版本和生成轮次标识。重试同一步骤与用户主动重新生成分别记录；每次实际向上游发送请求另记唯一 `attempt_id`（含适配器内部重试），记录模型、状态与实际或估算用量。
2. 步骤状态机收敛为：`pending → running → staged → done`，终态/挂起态含 `failed`、`interrupted`、`cancelled`。调用前持久化意图；每次实际调用结束后以 `attempt_id` 为唯一键在租户库记录实际用量和结果，保留失败或取消但已耗用的调用。完整输出经校验后写入 `staged`，再在短事务内按步骤唯一约束提交章节版本与检查点至 `done`。
3. 崩溃恢复规则：处于 `staged` 的完整输出直接补提交至 `done`，不再重复调用模型；已提交但响应丢失直接返回已有版本；重启发现残留 `running`（结果未知）统一标为 `interrupted`，明确提示用户重试可能产生额外费用，经用户确认后再发起重试，**禁止后台自动盲重试**。通用 OpenAI 兼容接口普遍不支持上游幂等或结果反查，相关供应商查询仅作可选优化，不作为基线假设。若将来有业务配额，每个成功逻辑步骤最多扣一次，供应商实际调用量单独展示。

## 6. 数据存储与可选同步

**已确定按用户分库。** 每个云端账号拥有独立的 SQLite 存储目录。同一账号在手机、浏览器和桌面端同步时使用同一份云端学习数据。公共 admin.db 继续管理账号和权限，用户数据库由同一个服务进程按需打开。

**已确定每用户一个业务库。** 新账号直接使用 `data/users/<id>/learnflow.db`。同一文件内按表区分共享学习数据、云端私有配置、AI 调用与用量、任务、同步元数据和删除记录。正文、图片与附件保存在同级 `files/` 下，库内记录相对路径、版本和摘要。公共 `admin.db` 独立保留。

桌面和云端共用学习表模型，云端专用表由服务端单独维护。每个租户库使用统一的迁移版本和会话工厂，按需打开，限制连接缓存并释放闲置连接。业务数据和相应的同步变更记录同事务提交。同步和账号导出采用字段白名单，不直接发送数据库文件，避免泄露模型密钥、内部任务和私有配置。

### 6.1 租户路由

认证后按管理员库中的租户 ID 和会话代次解析 LearningWorkspace，统一用于路由、统计、导出、任务和同步。身份缺失时拒绝访问，禁止回退到默认库。

| 租户状态 | 学习读写 | 统计和账号导出 | pull / push |
|---|---|---|---|
| 已启用 | 只访问 `learnflow.db` 与其文件，功能按批次开放。空集返回空集，缺项 404 | 学习统计、/relay/status 的学习计数、/relay/export 取新库一致快照；未适配项标为不可用 | 默认关闭，适配和冲突测试通过后按域开启 |
| 禁用或删除中 | 拒绝新请求和任务，禁止自动创建目录 | 拒绝用户访问 | 两向均拒绝 |

服务端在通用代理之前检查租户、能力和路由白名单。未开放功能返回结构化 FEATURE_UNAVAILABLE，未知路径返回 404，禁止隧道兜底。账号和权限读取管理库，模型配置和用量读取该用户当前生效的业务库。新库的同步游标、基准版本、删除记录与学习数据同库。

### 6.2 新系统备份与恢复

备份管理员库映射、各账号 learnflow.db 的一致快照和受管文件。备份期间固定正文版本。恢复到隔离目录验证租户、正文摘要、设置和用量。账号导出仅含获授权的学习数据。 新系统发布后的表结构升级按 schema_version 逐库执行。升级前备份，失败的租户暂停写入并提示恢复，不影响其他租户。此流程不导入旧版 relay.db。

### 6.3 混合模式同步

新系统只实现一套同步协议。手动、自动、拉取和推送都先验证租户、设备、协议能力和同步范围。未协商或缺少共同基准保护时，在传送业务数据前拒绝请求。节点协议与同步协议分别协商。首次配对允许任一端为空，双方都有数据时先比对，禁止直接用一端快照覆盖另一端。

每份可编辑内容保留共同基准修订及内容摘要。拉取前在本地保存未同步变更；仅一侧变化时快进，双方内容一致则合并基准，双方不同或首次无基准且内容不同则保留两份正文，让用户选择或合并。上传使用基准版本条件写入，冲突不覆盖，确认持久化后再推进游标。删除与编辑并发同样进入冲突处理，缺字段不代表删除。保留墓碑和作答去重，过旧游标要求重新比对。旧软件对旧服务的直接同步仍有风险，单改新版服务无法保护未升级部署。

**自然唯一键归并规则。** 针对 `conversations(kind, context_type, context_id)`、`conversations(annotation_id)`、`bank_questions(bank_id, seq)` 与 `learner_misconceptions(scope, topic, tag)` 等非主键唯一约束：会话归并须重映射 `messages` 外键并按消息 ID 去重；不同题目保留各自主键并确定性重排 `seq`；认知画像与误区按证据来源去重合并。验收须覆盖相反同步顺序下结果收敛、二次同步零重复，不能仅检查未返回 500。

### 6.4 禁用、删除与后台任务

保留[先禁用再删除](../server/admin_api.py#L552)的流程，扩展[旧库清理](../server/tenancy.py#L91)。禁用时撤销会话、断开节点和事件流，停止新任务，取消或暂停已有任务并失效旧代次。永久删除先持久化删除中状态，等待任务、上传、导出及同步退出，关闭该用户业务库的所有连接和文件句柄后再删目录。失败保留删除中状态并可重试。回调、重启恢复和用量写入在打开数据库或创建目录前重新验证账号存在、已启用且代次一致。删除后禁止复用旧身份。旧备份恢复时重放删除清单，防止恢复已注销用户。


## 7. 部署、版本与更新

### 7.1 同域名、双镜像、按路径分流（已确认 · 契约 2）

一份 `server/docker-compose.yml` 启动两个业务镜像。默认只对外开放 `learnflow-web` 的一个入口，Nginx 直接提供公开首页和学习应用，按路径将后端请求代理给内网的 `learnflow-server`。Server 包含云端 FastAPI、共享 Python 包、管理后台、同步和隧道，独占业务数据卷。Web 不挂用户数据卷。Watchtower 为可选运维组件。

| 外部路径 | 实际提供者 | 行为 |
|---|---|---|
| `/` | Web | 独立静态首页，展示产品介绍、备案信息和「进入学习」入口。页面与所需资源随 Web 发布，无须登录或调用 Server |
| `/app/`、`/app/*` | Web | React 学习应用及登录界面。支持直接访问和刷新 `/app/read/123` 等深链接 |
| `/app/assets/*`、`/app/icons/*`、`/app/sw.js`、`/app/manifest.webmanifest` | Web | 学习应用静态资源和 PWA 文件，缺失时返回 404 |
| `/download/`、`/docs/` | Web（预留） | 后续可放客户端下载页和使用文档，本期不要求实现 |
| `/auth/*`、`/api/*` | Server | 身份验证、学习业务和同步。保留原路径，SSE 关闭代理缓冲 |
| `/admin/`、`/admin/*` | Server | 管理页面与管理资源，沿用独立管理员鉴权 |
| `/ws/relay` | Server | 桌面节点使用同一域名连接，Nginx 转发 WebSocket 升级请求 |
| `/health` | Server | 后端健康检查，Web 自身可用性另测公开首页 |

**公开首页配置（已确认采用方案 A）。** `learnflow-web` 容器启动脚本根据部署环境变量（`SITE_ICP_NUMBER`、`SITE_ICP_URL`、`SITE_POLICE_NUMBER`、`SITE_POLICE_URL`、`SITE_SHOW_APP_ENTRY`）生成静态 `/index.html`，保留原 5 个字段并对文本转义、校验链接、隐藏未配置项；隐藏入口不影响 `/app/` 访问权限。在停止 Server、禁用 JavaScript 时仍可直接展示已配置信息。管理后台 `/admin` 同步下线不再控制首页的备案编辑表单，不保留保存后实际无效的页面。

**代理信任链。** 统一普通用户（`server/auth.py`）与管理员（`server/admin_auth.py`）的来源 IP 与 HTTPS 判断逻辑。仅信任明确配置的代理地址（不得因属于私网 IP 就自动信任），入口处覆盖不可信的转发头；存在宿主机反代时单独声明完整可信链。验收须覆盖不同来源限流独立、伪造转发头无效、HTTPS 登录返回 `Secure` Cookie。

**Nginx、安全头与重连。** Web 负责静态 HTML 安全响应头（CSP、`nosniff`、`X-Frame-Options: DENY` 等）、脚本更新与缓存策略；`/app/sw.js` 显式下发 `Cache-Control: no-cache, no-store, must-revalidate` 与 `Service-Worker-Allowed: /app/`。Nginx 需支持运行时动态解析后端（覆盖 Server 延迟启动与容器替换后重解析），并验证路径与查询参数无损透传。上传路由 `client_max_body_size` 可从 `128m` 起步，应用仍执行 20 个文件、单文件 5 MiB 等业务限制。SSE 路由关闭 `proxy_buffering`。`/ws/relay` 超时按桌面客户端 25 秒 ping 心跳与静默窗口验证。

**页面与构建。** Web 镜像分别放置首页 `/index.html` 和学习应用 `/app/index.html`。将 `/app` 重定向至 `/app/`。仅学习应用内的页面导航回退到后者，其他路径不回退。Vite 的 Web 基路径为 `/app/`，React Router 使用对应 basename，业务页面无需逐个加前缀。Service Worker 的 scope 和清单的 start_url 均为 `/app/`，只缓存允许的静态资源且激活清理仅限本应用缓存名前缀。桌面端仍使用 `/`。平台能力通过部署类型和能力接口判断。

**运行与更新。** Web 可在 Server 未启动时独立启动并显示公开首页。Server 暂不可用时代理请求返回明确的服务错误。公网使用 HTTPS 和 WSS。单独更新 Web 不重启 Server，但经过 Nginx 的 SSE 和桌面隧道可能中断；按第 5.4 节恢复进度，桌面端重连仅恢复节点注册与订阅，不重放已提交的写操作。可重试的业务写入必须复用原幂等键，普通只读查询无需一律加键。

### 7.2 独立发布与更新执行

| 产物 | 发版建议 |
|---|---|
| 桌面客户端 | 沿用 v0.6.8 系列、GitHub Release、latest.json |
| 云端服务 | 独立 server-v1.0.0 起步，沿用此前设计的 server-updates/version.json，镜像成功后更新清单 |
| Web | 使用 web-v* 和独立镜像，支持共享功能一次操作发布双端，纯桌面修改不发 Web |
| 节点协议 | 仅节点交互变化时调整；Web 与 Server 通过 API 版本及能力协商，不能拿节点协议判断 Web 兼容性 |

共享模块变化触发受影响端的定向检查，不自动将所有改动发布到生产。**部署更新与发布解耦**：优先由部署侧按版本清单（目标组件、镜像摘要、兼容 API 范围）执行。兼容时只更新目标组件；需联动时按清单顺序分步更新，每步核验健康与目标版本，失败即停。不可把一次全局 Watchtower 触发视作单组件更新；业务容器不挂 Docker Socket。若后台保留一键更新按钮，须先验证执行器确实能限定目标组件，否则不得宣称支持独立更新。 首版采用部署侧按清单指定组件和固定版本执行 Compose 更新。应用内先提供检查更新与发布说明；独立一键更新在执行器完成目标隔离验收后再启用。

## 8. 分阶段交付与退出条件

| 批次 | 建设范围 | 进入下一步的证据 |
|---|---|---|
| 0 基线 | 明确缓存隔离、任务恢复、租户路由、同步保护与重计算调度预算 | 用全新空库验证，能识别意外隧道调用和空数组假成功 |
| 0.1 前端入口 | frontend/src/main.tsx 入口逻辑归入 frontend/src/entries，vite.config.ts 区分构建目标，共用 App 和 features；移除 `APP_BASE` 环境推断 | 桌面输出仍为 backend/app/static，Web 输出独立 dist，桌面基路径为 `/`，Web 学习应用为 `/app/`，浏览器产物不依赖桌面桥；桌面壳、本机浏览器、局域网浏览器和云端浏览器四种访问场景先用约定响应验证，0.3 接入真实鉴权 |
| 0.2 后端边界 | packages/learnflow_core 提供 `LearningWorkspace` 接口、共用类型与随包模板；backend/app 和 server 分别绑定本地及租户适配器 | 两端可单独启动，云端无需桌面进程、未创建 `relay.db`；模板在安装包、PyInstaller 与 Server 镜像下均可从任意工作目录加载；能力接口能区分平台并完成重计算接口与预算定稿 |
| 0.3 数据与鉴权 | 初始化租户库、模型主密钥轮换、同步拦截。按 §3.2 实现 user_sessions、HttpOnly 会话与 CSRF 防护、本地可选认证、路由和字段授权及桌面启动探测 | 两账号隔离，重启映射保留，主密钥可轮换恢复，缺主密钥仍能非 AI 学习。验证四种访问范围、失效凭据与匿名响应，撤销即时生效，跨站写入和受限直调被拒，偏好可保存，桌面正常启动 |
| 0.4 双镜像联调 | 新增 frontend/Dockerfile（含静态首页环境变量生成）和静态资源配置，根 Dockerfile 构建 Server，核对 `.dockerignore`，调整 Compose 与测试构建 | 一条 Compose 命令启动；停 Server 且禁 JS 时首页仍展示备案信息；验证可信代理限流独立与 HTTPS `Secure` Cookie；验证深链接、登录、后台代理、上传边界、SSE 恢复；隧道仅验连接、重新注册与心跳恢复，禁止接入旧 HTTP 透传，专用推理协议留到批次 5；`sw.js` 升级不误删同源其他缓存；仅更新 Web 时 Server 实例不变 |
| 1 首条完整路径 | 新库路由和同步拦截先启用，双入口构建、无模型手工建课、Markdown 导入、禁用删除 | 两端构建成功；空库手写和导入各两章，重启后可读、搜索、批注、导出；桌面同样本可用 |
| 2 课程生产 | 按 §5.5 契约 4 实现调用记录与恢复，接入大纲、生成、持久任务、进度、PDF/图片、修订、知识点 | 无 Worker 生成多章，中断后按步骤恢复或提示未知，失败可重试 |
| 3 独立学习 | 课程练习、题库导入与替换、错题、测验、复习、画像、统计 | 新用户完成建课到次日复习，换设备可见；重试只记录一次 |
| 4 深度工具 | 助教写操作、工具确认、导图、数学、拍照 | 仅云端模型可完成上述流程，账号间隔离 |
| 5 混合模式 | 专用推理协议、推理与同步独立授权、首次配对、双向同步、冲突处理及备份恢复 | 两端可独立写入、同步保留冲突、节点上线不改变数据来源 |
| 6 独立交付 | 双镜像正式发布、更新清单与部署说明 | 只更新 Web 不重启后端，全新安装无需先部署旧服务 |

批次 1 至 4 按功能逐项开放，批次 5 验收可选同步。框架验收仅覆盖启动、路由、身份、空库和连接稳定性。

## 9. 上线验收

| 场景 | 通过条件 |
|---|---|
| 路由与独立性 | 仅启动 Web，确认 `/` 无需 API 即可显示。启动 Server 后从首页进入学习、刷新深链接并登录。确认缺失静态资源返回 404，API 错误不返回学习页面，PWA 不接管首页和管理后台 |
| 全新部署 | 在没有桌面程序、无历史数据、未注册节点的环境完整走一遍；拦截服务端 dispatch_full 及流式隧道派发，学习用例调用次数为零 |
| 无模型 | 手动建课、Markdown 导入、批注、做已有题、导出可用；AI 入口指向模型配置 |
| 有云端模型 | 主题建课、生成大纲、逐章生成、文本与视觉导入、助教和导图操作真实落库，不能只返回聊天文本 |
| 练习与题库 | 分别做错一题、关闭页面、另一浏览器登录，验证两个错题来源、判分、撤销和复习记录 |
| 两名用户 | 用相同文件名和相同资源 ID 测试数据、文件、SSE、任务、模型、缓存不串号；登出后旧缓存不可见 |
| 容器重启 | 正文、附件、批注、任务和作答仍在，按 5.5 对照实际调用、逻辑步骤及用户提示 |
| 节点变化 | 纯 Web 使用时节点上下线不影响写入和生成；混合模式冲突有提示，删除不复活 |
| 代码能力边界 | 网页无运行入口，直接请求也不会触发节点执行，桌面代码运行保持可用 |
| 组件独立发布 | Web 与 Server 接口能力不匹配时禁止依赖缺失能力的写入，提示更新对应组件 |
| 桌面回归 | 无云端条件下建课、导入、学习、运行代码和本地设置仍可用；默认不对外监听 |
| 局域网独立使用 | 停用云端，在同网第二台设备通过本机链接打开学习页并刷新深链接。新建批注和作答后桌面刷新可见，同一本地记录只写一次，不产生同步请求 |
| 局域网权限与断开 | 无令牌、错误令牌和轮换前凭据均无法访问私有数据；有效局域网用户仍不能直调系统管理及代码执行。关闭访问后远程会话失效，本机继续可用；电脑关机后不切换到云端 |
| 本地入口与会话 | 桌面壳及两种本地浏览器均不注册 Service Worker。本机浏览器不能冒充桌面管理端。匿名与失效状态可区分，权限变化后刷新能力与组件树，用户登出后旧 Cookie 不可用 |
| 混合推理 | 云端独有课程使用已授权桌面模型生成章节，未授权同步也能推理。仅云端出现新章节；节点断开、重连和撤销配对均不产生重复写入 |

### 9.1 必测的切换和故障窗口

| 测试动作 | 预期结果 |
|---|---|
| 两端离线编辑同一正文，分别测试相同和不同时间戳 | 两份修订均可恢复，冲突处理前不推进基准；未协商的拉取和推送均拒绝 |
| 节点保存同 ID 异文和批注，经历离线、上线、再次离线 | 新库列表、正文、批注、搜索、统计、导出一致；空库和不存在的资源不从节点补回 |
| 同一浏览器 A 切 B，另一标签页仍开着 A，模拟 A 迟到响应、断网和相同导图及题库 ID | B 的界面、草稿、媒体、离线回退和发往模型的 history 均无 A 内容；旧标签页不能写入 B 的缓存 |
| 不配模型不上传文件，另测导入 ID 的重复确认、跨账号、过期 | 手写课程重启可读可导出且模型请求为零；同一确认标识只创建一次，跨账号拒绝，过期重预览可成功 |
| 任务恰好在订阅与快照之间完成，或提交后通知丢失 | 页面最终显示正确终态，重复和乱序事件不使进度倒退 |
| 模型返回后分别在结果落盘前、落盘后但章节提交前、章节提交后响应前终止进程 | 依次进入 `interrupted`（提示用户确认后重试）、从 `staged` 补提交、从 `done` 返回已有版本。核对上游请求、版本数、用户提示和用量记录；对账重放不重复入账 |
| 禁用后删除用户，模拟导入、模型返回、连接未释放、清理失败及服务重启 | 不接受新任务，释放连接后可重试清理，无迟到写入、默认库污染或目录复活 |
| 模拟备份时磁盘不足或附件缺失 | 明确报告备份失败，保留上一次有效备份，不覆盖线上数据 |

### 9.2 独立审核结论

**首轮审核结论：**

| 审核项 | 决定与取舍 |
|---|---|
| P1-1 同步覆盖 | 采纳冲突保护，取消旧协议适配（6.3） |
| P1-2 唯一数据源 | 从首次启动即按租户使用单库，未开放域关闭（6.1） |
| P1-3 私有状态 | 采纳并扩展到跨标签页、媒体和模型出站请求（3.1） |
| P1-4 模型扣计 | 采纳分层记录（5.5）。现有用量只是统计，不引入收费系统，也不保证上游恰好调用一次 |
| P2 手工建课、导入 | 采用独立手工契约和统一导入 ID，不维护两种确认格式（5.1） |
| P2 进度流 | 采用先订阅后快照、序号去重与轮询（5.4）。首期无需永久回放每条事件，终态以持久记录为准 |
| P2 删除租户 | 采纳，提前到首个可写批次，覆盖旧连接、学习库和迟到回调（6.4） |
| 交付建议 1–4 及附录 | 按最新范围调整（第 8 节）。批次 0 完成框架和双镜像联调，网页代码运行暂缓，批次 5 验证混合模式。接口行为见 5.1，保留原静态清单便于比对 |

**二次源码级审核结论（2027-01-01，详见[审核建议](./LearnFlow-Web拆分方案源码级审核建议.md)与[审核回复](./LearnFlow-Web拆分方案审核回复.md)）：**

| 编号 | 结论与落位 |
|---|---|
| P1-1 旧库退场 | 采纳边界并修正“66 路由全耦合”的笼统判断；新云端业务只连 `learnflow_core` 与 `learnflow.db`，不给旧 `RelayDatabase` 加双库兼容层，验收未创建 `relay.db`（第 4 节、批次 0.2） |
| P1-2 首页配置 | 已确认采用**方案 A**：Web 启动脚本按部署环境变量生成静态 `/` 首页并下线 `/admin` 冗余备案编辑表单，停 Server、禁 JS 仍可见（7.1、批次 0.4） |
| P1-3 代理、首屏与 PWA | 采纳并收紧信任边界：显式可信代理列表、不自动信任私网 IP；扩展 `GET /api/capabilities` 做 `/app/` 首屏门控；Nginx 动态解析、上传 `128m` 起点、SSE 禁缓冲与按 25s ping 验证隧道超时；`sw.js` 缓存名绑构建标识且仅清本应用前缀（3、3.1、7.1、批次 0.4） |
| P1-4 双镜像更新 | 采纳：发布与更新执行解耦，按版本清单分步更新并失败即停；禁止把全局 Watchtower 触发视作单组件更新；业务容器不挂 Docker Socket（7.2） |
| P1-5 隐藏依赖 | 采纳五项治理：客户端池容量与排空、分平台 `SecretBox` 与 `SERVER_SECRET_KEYS` 轮换、模板随包发布、引擎池 refcount 回收（按策略做 WAL 维护）、新库剥离历史补丁与固定条数裁剪（第 4 节、批次 0.2–0.3） |
| P1-6 重计算隔离 | 采纳分批落地：批次 0 定接口与预算，批次 2（PDF/图片）和批次 4（数学绘图）实施子进程隔离与超时真实终止回收（5.3、批次 0.2） |
| P2-1 调用恢复 | 采纳简化：`staged` 补提交、未知 `running` 标 `interrupted` 人工确认重试，上游查询仅作可选优化（5.5） |
| P2-2 文件路径 | 采纳：库内 `file_path` 统一相对 `files_root` 的纯 POSIX 路径，接收端重校验归属与边界（第 4 节） |
| P2-3 部署识别 | 采纳：保留 `APP_BASE` 管路径与 PWA，移除环境推断（第 3 节、批次 0.1） |
| P2-4 唯一约束 | 采纳：补充会话外键重映射去重、题目保留主键重排 `seq`、画像按证据来源去重，验收相反顺序收敛（6.3） |
| P2-5 联动与卫生 | 采纳：双端同步切 `import_id + spec`；重连仅恢复注册订阅，可重试写入复用幂等键；修复失效链接并核对构建上下文（顶部、7.1、批次 0.4） |

**框架验收后的首个业务任务**　用一份两章 Markdown，打通新租户登录、导入预览、确认、云端保存和重启后阅读。用两个租户、零节点和同一份桌面样本验收。它能直接验证最难的复用边界，无需提前改造所有页面。

## 附录：逐接口核对表

依据当前工作区 Python 源码的显式装饰器生成。本地行号对应 backend/app/api/ 下同名文件。忽略路径参数变量名差异和末尾斜杠，按 HTTP 方法匹配。右栏仅表示找到显式声明；“—”不排除通用代理、替代接口或其他实现。未计入 WebSocket、动态路由和云端独有接口。正式实施须进一步核对请求体、响应、权限、持久化与离线行为。

### annotations.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 27 | `GET /api/documents/{document_id}/annotations` | server/main.py:351 |
| 39 | `POST /api/documents/{document_id}/annotations` | — |
| 83 | `PATCH /api/annotations/{annotation_id}` | — |
| 119 | `GET /api/annotations/{annotation_id}/conversation` | — |
| 146 | `DELETE /api/annotations/{annotation_id}` | — |

### assistant.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 74 | `POST /api/assistant/session` | server/main.py:1442 |
| 93 | `DELETE /api/conversations/{conversation_id}/messages` | server/main.py:1477 |
| 104 | `POST /api/conversations/{conversation_id}/tool-confirm` | — |
| 119 | `POST /api/conversations/{conversation_id}/messages/stream` | server/main.py:1492 |

### bank.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 267 | `POST /api/banks/import/analyze` | — |
| 340 | `POST /api/banks/images/compress` | — |
| 375 | `GET /api/banks/knowledge-point-targets` | — |
| 391 | `POST /api/banks/import` | — |
| 451 | `POST /api/banks/import-bundles` | — |
| 511 | `GET /api/banks/chapter-options` | server/main.py:791 |
| 521 | `GET /api/banks/course-options` | server/main.py:496 |
| 528 | `GET /api/banks/courses` | server/main.py:511 |
| 586 | `POST /api/banks/courses` | server/main.py:534 |
| 608 | `GET /api/banks/courses/{course_id}` | server/main.py:566 |
| 614 | `PATCH /api/banks/courses/{course_id}` | server/main.py:583 |
| 641 | `DELETE /api/banks/courses/{course_id}` | server/main.py:620 |
| 652 | `PUT /api/banks/courses/{course_id}/reorder` | server/main.py:645 |
| 662 | `PUT /api/banks/reorder` | server/main.py:670 |
| 674 | `GET /api/banks/courses/{course_id}/stats` | server/main.py:697 |
| 688 | `POST /api/banks/courses/{course_id}/question-images` | server/main.py:714 |
| 716 | `POST /api/banks/courses/{course_id}/round` | server/main.py:733 |
| 790 | `GET /api/banks/courses/{course_id}/wrong` | server/main.py:774 |
| 861 | `POST /api/banks/paste-parse` | — |
| 933 | `POST /api/banks/paste-import` | — |
| 963 | `POST /api/banks/{bank_id}/questions` | — |
| 983 | `POST /api/banks/{bank_id}/import-file` | — |
| 1007 | `POST /api/banks/{bank_id}/replace-analyze` | — |
| 1029 | `POST /api/banks/{bank_id}/replace` | — |
| 1052 | `POST /api/banks` | — |
| 1078 | `GET /api/banks` | server/main.py:469 |
| 1110 | `GET /api/banks/{bank_id}/stats` | server/main.py:1036 |
| 1116 | `POST /api/banks/{bank_id}/question-images` | server/main.py:1054 |
| 1131 | `POST /api/banks/{bank_id}/round` | server/main.py:1072 |
| 1174 | `POST /api/banks/attempts` | server/main.py:879 |
| 1318 | `GET /api/banks/attempts/{attempt_id}` | server/main.py:915 |
| 1346 | `POST /api/banks/attempts/{attempt_id}/revoke` | server/main.py:975 |
| 1379 | `GET /api/banks/{bank_id}/wrong` | server/main.py:1016 |
| 1437 | `PATCH /api/banks/questions/{question_id}/mark` | — |
| 1467 | `PATCH /api/banks/questions/{question_id}/knowledge-point` | — |
| 1498 | `GET /api/banks/{bank_id}/knowledge-report` | — |
| 1506 | `POST /api/banks/{bank_id}/ai-link-knowledge-points` | — |
| 1537 | `POST /api/banks/{bank_id}/ai-fill` | — |
| 1564 | `GET /api/banks/{bank_id}/export` | — |
| 1610 | `GET /api/banks/default-prompt` | server/main.py:808 |
| 1616 | `POST /api/banks/polish-prompt` | server/main.py:848 |
| 1636 | `POST /api/banks/questions/{question_id}/ai-explain` | server/main.py:1108 |
| 1713 | `PATCH /api/banks/questions/{question_id}` | server/main.py:1215 |
| 1763 | `PATCH /api/banks/{bank_id}` | server/main.py:1239 |
| 1829 | `DELETE /api/banks/{bank_id}` | — |

### conversations.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 35 | `GET /api/conversations/{conversation_id}/messages` | server/main.py:1463 |
| 48 | `POST /api/conversations/{conversation_id}/messages` | — |

### courses.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 58 | `POST /api/courses` | — |
| 81 | `PUT /api/courses/{course_id}/outline` | — |
| 121 | `POST /api/courses/{course_id}/generate` | — |
| 173 | `GET /api/courses` | server/main.py:278 |
| 209 | `PATCH /api/courses/{course_id}` | — |
| 224 | `GET /api/courses/{course_id}` | server/main.py:293 |
| 237 | `DELETE /api/courses/{course_id}` | — |
| 298 | `GET /api/courses/{course_id}/export.md` | — |
| 310 | `GET /api/courses/{course_id}/export.html` | — |
| 322 | `GET /api/courses/{course_id}/export-notes.md` | — |
| 339 | `POST /api/courses/{course_id}/ask` | — |
| 401 | `GET /api/courses/{course_id}/progress` | — |

### dashboard.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 41 | `GET /api/dashboard/summary` | server/main.py:430 |
| 275 | `GET /api/dashboard/bank-heatmap` | server/main.py:443 |
| 373 | `GET /api/dashboard/usage-daily` | server/main.py:456 |

### documents.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 40 | `GET /api/documents/{document_id}/content` | server/main.py:308 |
| 67 | `GET /api/documents/{document_id}/compare-highlights` | — |
| 139 | `POST /api/documents/{document_id}/sections/{section_id}/revise` | — |
| 221 | `POST /api/documents/{document_id}/regenerate` | — |
| 241 | `GET /api/documents/{document_id}/knowledge-points` | server/main.py:364 |

### execution.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 14 | `POST /api/executions` | — |
| 45 | `GET /api/documents/{document_id}/executions` | server/main.py:390 |

### exercise.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 20 | `POST /api/exercises/generate` | — |
| 36 | `GET /api/exercises` | — |
| 41 | `GET /api/exercises/wrongbook` | server/main.py:403 |
| 47 | `POST /api/exercises/{exercise_id}/submit` | — |
| 64 | `POST /api/exercises/{exercise_id}/hard-bone` | — |
| 74 | `POST /api/exercises/{exercise_id}/bridge` | — |
| 92 | `DELETE /api/exercises/{exercise_id}` | — |

### imports.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 235 | `POST /api/courses/import/photo-transcribe` | — |
| 251 | `POST /api/courses/import/pdf-transcribe` | — |
| 308 | `POST /api/courses/import/analyze` | — |
| 341 | `POST /api/courses/import` | — |

### math.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 183 | `POST /api/math/render` | — |
| 240 | `POST /api/math/fix` | — |

### mindmap.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 46 | `GET /api/mindmaps` | server/main.py:1311 |
| 52 | `POST /api/mindmaps` | — |
| 63 | `POST /api/mindmaps/import` | — |
| 121 | `POST /api/mindmaps/generate` | — |
| 181 | `GET /api/mindmaps/{mindmap_id}` | server/main.py:1326 |
| 190 | `PUT /api/mindmaps/{mindmap_id}` | — |
| 203 | `DELETE /api/mindmaps/{mindmap_id}` | — |
| 212 | `GET /api/mindmaps/{mindmap_id}/export.json` | — |
| 246 | `GET /api/mindmaps/{mindmap_id}/export` | — |
| 261 | `POST /api/mindmaps/{mindmap_id}/agent/confirm` | — |
| 279 | `POST /api/mindmaps/{mindmap_id}/agent` | — |
| 314 | `POST /api/mindmaps/{mindmap_id}/nodes/{node_id}/detail` | — |
| 348 | `POST /api/mindmaps/{mindmap_id}/nodes/{node_id}/qa` | — |

### quiz.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 13 | `POST /api/quizzes/generate` | — |
| 29 | `GET /api/quizzes` | — |
| 34 | `DELETE /api/quizzes/{quiz_id}` | — |

### relay.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 70 | `GET /api/relay/config` | server/api_sync.py:417 |
| 76 | `PUT /api/relay/config` | server/api_sync.py:424 |
| 77 | `POST /api/relay/config` | server/api_sync.py:423 |
| 120 | `GET /api/relay/status` | server/api_sync.py:437 |
| 126 | `GET /api/relay/ai-mode` | server/api_sync.py:305 |
| 139 | `PUT /api/relay/ai-mode` | server/api_sync.py:313 |
| 140 | `POST /api/relay/ai-mode` | server/api_sync.py:312 |
| 162 | `POST /api/relay/sync/pull` | — |
| 172 | `POST /api/relay/sync/push` | server/api_sync.py:129 |
| 182 | `POST /api/relay/sync/both` | — |
| 183 | `POST /api/relay/sync/now` | — |
| 193 | `POST /api/relay/test-connection` | — |
| 194 | `POST /api/relay/test` | — |
| 229 | `GET /api/relay/system/version` | server/api_system.py:123 |
| 276 | `POST /api/relay/system/update` | server/api_system.py:178 |
| 329 | `GET /api/relay/server-llm` | server/api_sync.py:306 |
| 362 | `POST /api/relay/server-llm` | server/api_sync.py:314 |
| 387 | `POST /api/relay/server-llm/test` | server/api_sync.py:364 |

### revisit.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 18 | `POST /api/revisit/exercises/{exercise_id}/assist` | — |
| 38 | `POST /api/revisit/exercises/{exercise_id}/add` | — |
| 53 | `POST /api/revisit/exercises/{exercise_id}/skip` | — |
| 63 | `GET /api/revisit/exercises/{exercise_id}/history` | — |
| 85 | `GET /api/revisit/summary` | — |
| 91 | `GET /api/revisit/today` | — |

### runtime.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 14 | `GET /api/runtime/status` | — |
| 24 | `GET /api/runtime/install/status` | — |
| 30 | `POST /api/runtime/install` | — |

### search.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 11 | `GET /api/search` | server/main.py:416 |

### settings.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 106 | `GET /api/settings` | server/main.py:1396 |
| 111 | `PUT /api/settings` | server/main.py:1415 |
| 154 | `POST /api/settings/llm/test` | — |
| 225 | `POST /api/settings/open-data-dir` | — |
| 243 | `POST /api/settings/open-downloads-dir` | — |
| 282 | `GET /api/version` | — |
| 289 | `POST /api/update/check` | — |
| 297 | `GET /api/llm/ollama/models` | — |
| 323 | `GET /api/settings/mirrors` | — |
| 331 | `POST /api/settings/mirrors/test` | — |
| 339 | `POST /api/settings/mirrors/select` | — |
| 350 | `POST /api/settings/mirrors/custom` | — |
| 361 | `PUT /api/settings/mirrors/custom/{mirror_id}` | — |
| 372 | `DELETE /api/settings/mirrors/custom/{mirror_id}` | — |
| 383 | `GET /api/update/fast-latest.json` | — |
| 422 | `POST /api/update/in-app-install` | — |

### solve.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 28 | `POST /api/solve/photo` | server/main.py:1662 |

### study.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 35 | `POST /api/study/ping` | server/main.py:1293 |
| 127 | `GET /api/study/today` | server/main.py:1835 |
| 354 | `GET /api/study/profile` | server/main.py:1746 |
| 371 | `PUT /api/study/profile` | server/main.py:1763 |
| 398 | `POST /api/study/profile/reset` | server/main.py:1795 |
| 399 | `DELETE /api/study/profile/reset` | server/main.py:1796 |
| 428 | `DELETE /api/study/profile/misconceptions/{misconception_id}` | server/main.py:1814 |

### system.py

| 本地行 | 方法与路径 | 云端对应声明 |
|---:|---|---|
| 28 | `GET /api/system/access-info` | — |
| 48 | `POST /api/system/lan-access` | — |
| 54 | `POST /api/system/access-token/rotate` | — |
| 65 | `POST /api/system/backup` | — |
| 80 | `GET /api/system/backups` | — |
| 85 | `GET /api/system/backups/{name}/download` | — |
| 98 | `POST /api/system/backups/{name}/restore` | — |
| 107 | `DELETE /api/system/backups/{name}` | — |
| 122 | `POST /api/system/open-url` | — |
