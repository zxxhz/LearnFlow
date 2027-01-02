<div align="center">

# LearnFlow

本地运行的 AI 伴学与个人知识库工具

[![Release][release-shield]][release-url]
[![Stars][stars-shield]][stars-url]
[![Issues][issues-shield]][issues-url]

[下载安装包](https://github.com/zxxhz/LearnFlow/releases) · [产品设计文档](docs/PRD.md) · [反馈问题](https://github.com/zxxhz/LearnFlow/issues)

</div>

在 LearnFlow 里，你可以把自己的 Markdown 笔记或 PDF 教材导入为课程，也可以让 AI 按学习目标生成讲义。读到难点时，选中原文记下批注或向助教提问，再打开同一章的练习检验理解。

[快速体验](#快速体验无需配置模型) · [安装与运行](#安装与运行) · [模型配置](#模型配置) · [数据存储与备份](#数据存储与备份)

![LearnFlow 阅读页，左侧是章节目录，中间是 C++ 指针讲义，右侧是对应的选择题和填空题](docs/screenshots/reader.png)

桌面端默认将学习数据保存在本机。使用 AI 功能时，相关内容会发送给你配置的模型服务。你可以接入兼容 OpenAI 协议的服务或本地 Ollama，也可以自建服务端，在手机或平板上学习。

<details>
<summary>目录</summary>

- [核心功能](#核心功能)
- [安装与运行](#安装与运行)
- [模型配置](#模型配置)
- [局域网访问与 PWA](#局域网访问与-pwa)
- [版本更新与在线管理](#版本更新与在线管理)
- [数据存储与备份](#数据存储与备份)
- [路线图](#路线图)
- [技术栈](#技术栈)

</details>

## 核心功能

### 首页与学习统计

- 聚合上次研读进度、硬骨头关卡、待清零错题与活跃盲区，一键直达。
- 展示当日专注时长、题库作答热力图（8 / 16 / 32 周切换，可按题库重刷今日错题）与近 30 天 LLM 用量及费用粗估（以官方账单为准）。

### 课程生成与讲义精读

- 大纲生成与手动调整章节；逐章流式生成讲义，支持断点续传与单章重生成。
- 导入 Markdown 笔记（按标题层级切章，保留原文）或 PDF（文字层零 Token 直取，扫描版走多模态转写）。
- 章末「与 AI 视野对照」自测；任意段落或代码块可「质疑/重写」，仅局部替换并提示联动更新下游练习。
- 章首耗时预估、章末复盘卡片；ADHD 护眼/聚焦阅读模式、13–24px 字号调节与 <kbd>Ctrl</kbd>/<kbd>Cmd</kbd> + <kbd>B</kbd> 折叠目录。

### 划线批注与笔记导出

- 划线可分流「问助教」或「记批注」；个人随笔即时落库，不发起 AI 对话、0 Token 消耗。
- 全书笔记汇编可一键导出 Markdown，整合大纲、章节摘要、划线随笔与助教问答回顾。

### 章节闯关与提示

- 按学科生成关卡：编程类手写代码闯关链；数理类 SymPy 等价判题与公式填空；理论类概念自测。
- 代码关防硬编码输出拦截；常驻「存疑」标记；卡关可呼叫支线小题，或标记「硬骨头」先跳过并在首页持续攻坚。

### 伴学助教

- 支持「启发引导」与「直答解析」切换；助教可调用沙箱验证代码、绘制函数图像与读取关卡状态，前端实时展示工具执行状态。

### 题库与错题复习

- 题库导入：粘贴杂乱文本由 AI 切题；支持 `.xlsx` / `.xls` / `.csv` / `.json` / `.md` / `.txt` / `.pdf` 批量导入，坏行跳过；兼容第三方多题库备份 JSON，支持题干配图。
- 刷题模式：做新题、随机组卷、速刷、背题、限时模考（可续考）、今日错题；支持选项乱序、五分组错题本、撤回作答与主观题自评。
- 错题可关联知识点并生成薄弱点报告；支持 AI 流式解析、批量补答案、题库专属提示词，以及 JSON / 可打印 HTML 导出。
- 题库可挂靠课程章节，课程详情页与阅读页可直达章节刷题。

### 思维导图

- React + SVG 自研画布：缩放平移、折叠展开、跨分支带箭头关系连线与概念网络高亮。
- AI 生成导图，Markdown / JSON 双向导入导出；Agent 支持自然语言控图与节点上下文问答。

![内置示例导图，从计算机系统与现代软件架构展开四组知识分支](docs/screenshots/mindmap.png)

### 学习者画像

- 持久化认知画像与易错盲区，按编程 / 数理 / 理论 / 通用学科隔离注入；盲区附证据链，错题独立做对后自动击破。
- 画像注入大纲、讲义、问答、助教与错题解析全链路，可另配「后台轻模型」。

### 代码运行与函数绘图

- 讲义内 Python / C++ 代码块可直接编辑运行：单次限时 10 秒、内存上限 256MB、stdin 关闭、一次性临时目录；Python 使用内置隔离环境，C++ 依赖本机 g++/clang++。
- `plot` 代码块解析函数表达式绘制 SVG 图像，支持多函数对比与奇点断线。

### 代码题验证与绘图修正

- 代码题落库前先在本地沙箱实测，输出不符由 AI 带报错修正一次，编译运行均失败则弃用。
- 函数绘图异常时可点「AI 修正」就地修复表达式并重绘。

### 多设备同步与独立 Web 端

- 本地电脑无需公网 IP，通过 `/ws/relay` 反向隧道连接自建服务端；配对后可分别授权模型推理与数据同步。
- 三种 AI 算力模式：`auto`（已配对且在线的桌面节点优先本地，否则使用云端；流式中断不会中途转云）、`cloud`（仅云端模型）、`local`（仅桌面节点，离线明确报错，不静默改云）。
- 开启同步后，18 个域双向合并至云端每账号独立 SQLite；手机 / 平板可通过纯 Web 独立学习。未同步项与 Web 限制见[数据存储与备份](#数据存储与备份)。

---

## 安装与运行

### 快速体验（无需配置模型）

首次启动桌面端时，打开「C++ 指针入门（示例课程）」，进入「指针与内存」，点击顶部的「闯关」，就能在讲义旁边答题。首页的「思维导图」里也有一份可直接打开的示例。

想用自己的笔记试试，可以从[示例课程](demos/README.md)开始。

1. 将 [Python 基础语法](demos/python-basics.md) 或 [C++ 基础语法](demos/cpp-basics.md) 保存为 `.md` 文件。
2. 在首页点击「导入课程」→「上传 Markdown」，选择文件，点击「下一步：切章确认」。
3. 修改课程标题，勾选需要的章节并确认导入。以 Python 示例为例，取消勾选仅含简介的第一项，就能从「变量与数据类型」开始读。

<details>
<summary>查看 Markdown 导入时的章节预览</summary>

![导入 Python 示例时，按标题识别出的章节可单独勾选和重命名](docs/screenshots/import.png)

</details>

导入和阅读无需配置模型。要运行讲义中的 Python 示例，请使用桌面安装版。运行 C++ 还需要编译器。

### 方式一：下载桌面安装包（推荐，开箱即用）
从 [Releases](https://github.com/zxxhz/LearnFlow/releases) 下载最新 `LearnFlow_x.x.x_x64-setup.exe` 安装运行。
- 安装包已内置完整运行环境，**电脑无需安装 Python 或 Node.js**；
- 运行 C++ 代码块需要编译器：本机已有 g++/clang++ 会直接使用；若没有，可在设置页「代码运行环境」一键下载便携版 MinGW-w64。

### 方式二：自建云端中转与 Docker 一键部署（支持手机平板纯 Web 学习）
通过 GitHub Packages 官方预编译双镜像（`learnflow-web` + `learnflow-server`），在 VPS 上启动包含**静态公开首页、`/app/` Web SPA 与 FastAPI 中转后端**的独立部署：

#### 1. 使用双镜像 Compose 与固定 digest 发布清单
仓库提供 `server/docker-compose.yml`（`learnflow-web` + `learnflow-server` 双业务镜像，Web 为唯一对外入口，Server 独占数据卷），不再使用旧的一体化容器与全局 Watchtower 更新入口。

```bash
# 按发布清单全新安装（镜像固定 image@sha256:<digest>，逐步校验健康与版本）
python scripts/deploy_components.py install --manifest updates/version.json

# 本地源码联调
docker compose -f server/docker-compose.yml up -d --build --wait
```

#### 2. 启动服务
启动后直接用手机/平板或电脑浏览器打开 `http://<你的VPS_IP>:8421` 即可体验纯 Web 学习！公开首页备案信息由 Web 容器的 `SITE_*` 环境变量配置。完整部署、独立发布（`server-v*` / `web-v*`）、单组件/联动更新与回滚见 [批次 6 文档](docs/LearnFlow-Web批次6-独立发布更新与回滚.md)。

> **独立 Web 端不支持运行代码**，即使已配对桌面节点也一样。推理模式选为 `local` 时，桌面节点离线会导致模型不可用。详见 [配对与推理契约](docs/LearnFlow-Web批次5-配对与推理契约.md)。

### 方式三：从源码运行
依赖环境：Python 3.11+（使用 [uv](https://docs.astral.sh/uv/) 管理）与 Node.js 18+（构建前端）：

```bash
# 1. 构建前端（产物输出至 backend/app/static）
cd frontend && npm install && npm run build && cd ..

# 2. 启动服务（uv run 会同步依赖，应用首次启动时初始化数据库）
cd backend && uv run python -m app.main
```

启动后默认监听 `http://127.0.0.1:8420` 并自动打开浏览器；数据与配置位于 `backend/data/`。

---

## 模型配置

打开客户端「设置」页配置大语言模型：
- **标准协议**：兼容所有 OpenAI 规范 API（Base URL、API Key 与模型名称，支持一键点击「测试连接」）；
- **常用预设**：内置智谱 GLM、DeepSeek、OpenAI、Moonshot、Ollama、Gemini 等一键配置预设；
- **场景分工**：支持为「通用生成」、「对话问答」、「后台轻任务」与「视觉模型」（拍照解题、扫描 PDF 与图片转写，留空自动回退）单独指定不同模型；
- **云端大模型在线修改**：支持在 Web 端与桌面端设置页直接修改远端 VPS 的大模型 API，并持久化保存至服务端。

---

## 局域网访问与 PWA

- **局域网访问**：在设置页「局域网访问」中直接开启开关，控制台与设置页均会展示本机局域网访问链接及安全访问令牌（Token）；平板或手机连入同一 Wi-Fi 后即可在浏览器中使用。
- **PWA 桌面化体验**：移动端或平板浏览器访问局域网或 VPS 地址时，可点击浏览器菜单「添加到主屏幕」或「安装应用」，获得全屏无边框的独立 Native 体验，离线资源由内置 Service Worker 自动托管。
- **远程访问**：在异地网络下亦可配合 [Tailscale](https://tailscale.com/) 使用，享受端到端加密访问。

---

## 版本更新与在线管理

### 组件版本与 API 兼容对照表

| 组件 | 当前版本 | API 版本 / 兼容范围 | 镜像 / 发布入口 |
| :--- | :--- | :--- | :--- |
| 桌面端（Windows） | `v0.7.1` | — | [GitHub Releases](https://github.com/zxxhz/LearnFlow/releases/tag/v0.7.1)（`LearnFlow_0.7.1_x64-setup.exe`） |
| 云端服务端（Server） | `server-v1.0.0` | 提供 API `1.0`（兼容 `1.0`） | `ghcr.io/zxxhz/learnflow-server:latest` / `:1.0.0` |
| 独立 Web 端（Web） | `web-v1.0.1` | 要求 Server API `1.0` | `ghcr.io/zxxhz/learnflow-web:latest` / `:1.0.1` |

> `learnflow-server:latest` 与 `learnflow-web:latest` 始终指向最新配套的同一代 API，日常更新可直接同时拉取两个 `:latest` 镜像；如需锁定具体版本或回滚，可使用版本号标签或通过 `updates/version.json` 清单部署。

- **桌面端自动更新**：客户端启动时自动静默检测 GitHub Releases，发现新版弹出更新提示，支持通过国内加速镜像极速下载与断点续更；桌面 `v*` 发布与 Server/Web 独立发布解耦。
- **云端 Server / Web 独立发布与只读检查更新**：Server 使用 `server-v*`、Web 使用 `web-v*` 独立 tag（或手动联合触发）构建 GHCR 镜像，成功后写入固定镜像 digest、版本、兼容 API、更新顺序与说明的组件清单（`server-updates/version.json`、`web-updates/version.json`、`updates/version.json`）。管理后台与设置页只读检查更新和发布说明；旧全局 Watchtower / Docker Socket / 自定义命令在线一键更新已停用。
- **部署侧按清单更新与回滚**：使用 `python scripts/deploy_components.py update|rollback --manifest <清单>` 执行兼容性检查、仅目标组件 `--no-deps` 更新、每步健康与版本校验、失败即停；仅更新 Web 不会重启 Server。详见 [docs/LearnFlow-Web批次6-独立发布更新与回滚.md](docs/LearnFlow-Web批次6-独立发布更新与回滚.md)。

---

## 数据存储与备份

### 本机数据
- **源码模式**：存放于 `backend/data/`（数据库、课程 Markdown 与上传文件等）；
- **打包安装版**：存放于系统应用数据目录（Windows 下为 `%APPDATA%\com.learnflow.desktop\`）；
- 默认仅保存在本机，局域网访问需手动开启并携带访问令牌；设置页「数据与安全」支持一键 zip 备份与恢复（含题库与配置，恢复前自动校验完整性），也可直接复制数据目录迁移。

### 同步与云端数据（可选，默认关闭）
- 仅在桌面端与自建服务端完成配对，并显式开启「数据同步授权」后，才通过反向隧道双向合并同步 18 个域（课程、讲义正文与版本、批注、知识点、练习与小测、题库与作答记录、会话消息、学习者画像等）至云端每账号独立 SQLite；关闭授权或解除配对即停止。
- 云端服务端数据持久化于 `learnflow-server` 独占卷（`learnflow-data` / `DATA_DIR`），包含 `admin.db`、每账号 `users/<user_id>/learnflow.db` 及受管 `files/`；纯 Web 端直接读写该云端账号数据。
- 未纳入同步：模型密钥与设置、设备配对凭据、思维导图、附件 / 导入原件、代码执行记录、学习时长与用量统计等；题库配图随题目内联同步。详见 [配对与推理契约](docs/LearnFlow-Web批次5-配对与推理契约.md)。

### 外部模型数据
- 在桌面安装版中，未配置模型时，导入 Markdown、手动建课、阅读、批注、刷题、导出与代码沙箱均可离线使用；AI 生成、问答、切题、转写与解析等功能需调用模型。
- 调用 AI 功能时，相关提示词、学习内容与必要上下文会发送到你所配置的模型服务（第三方 OpenAI 兼容 API 或本地部署的 Ollama）；第三方模型的数据处理受其服务条款与隐私政策约束，使用本地 Ollama 时推理留在本机。
- 自建云端模式下，`cloud` 与 `auto` 回退由 VPS 配置的云端模型处理，`local` 仅经隧道交给已配对且开启推理授权的桌面节点；模型密钥保存在本机或服务端租户密钥中，不随同步下发。

---

## 路线图

- [x] PDF 格式教材/讲义自动提取与切章导入（已于 v0.4.69 落地，支持纯文本提取与扫描版转写）
- [x] 出题落库前本地沙箱实测自验闭环与函数图像 AI 自修（已于 v0.4.69 落地）
- [x] 自建云端中转服务端 (Relay Server) 与双向同步（已于 v0.4.68 落地）
- [x] Docker 容器多阶段打包与 Web/Desktop 双端在线热更新（已于 v0.4.70 落地）
- [x] 题库全真模拟考试与限时交卷模式（已落地：自定义题量与限时、答题卡、交卷确认与模考报告）
- [ ] 知识图谱跨课程全局概念关联网络

欢迎在 [Issues](https://github.com/zxxhz/LearnFlow/issues) 提出使用反馈与功能建议。

---

## 技术栈

- **后端**：Python 3.11+ / FastAPI / SQLAlchemy 2.0 (Async) / SQLite (WAL) / SymPy (代数化简与等价判题) / Matplotlib (矢量 SVG 绘图) / pypdfium2 (PDF 处理) / PyInstaller
- **前端**：React 18 / TypeScript / Vite / TailwindCSS / Lucide Icons
- **云端中转与容器**：Docker (Multi-stage Build) / Docker Compose / GitHub Packages (GHCR) / GitHub Actions / 组件清单固定 Digest 部署与回滚 / WebSocket 反向长连接隧道
- **解析与排版**：markdown-it / KaTeX / Shiki 代码高亮 / diff-match-patch (划线模糊容错重锚定)
- **桌面与移动端**：Tauri v2 (Rust) / NSIS / PWA (Service Worker + Web App Manifest)
- **AI 架构**：OpenAI 兼容协议客户端 / Server-Sent Events (SSE) 毫秒级打字机流式输出 / Agent Tool Calling 闭环 / 双算力平滑调度引擎

<!-- shields -->
[release-shield]: https://img.shields.io/github/v/release/zxxhz/LearnFlow?style=for-the-badge
[stars-shield]: https://img.shields.io/github/stars/zxxhz/LearnFlow?style=for-the-badge
[issues-shield]: https://img.shields.io/github/issues/zxxhz/LearnFlow?style=for-the-badge
[release-url]: https://github.com/zxxhz/LearnFlow/releases
[stars-url]: https://github.com/zxxhz/LearnFlow/stargazers
[issues-url]: https://github.com/zxxhz/LearnFlow/issues
