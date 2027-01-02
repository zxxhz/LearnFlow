# LearnFlow Web 拆分实施与验收记录

2027-01-01 · 本机工作区，尚未发布

Web 在 `/` 提供公开首页，在 `/app/` 提供学习应用。独立使用需要云端 Server。学习数据按账号写入独立的 `learnflow.db` 和受管文件目录，桌面上线不会切换数据源。桌面保留本地和局域网模式。网页登录后可在设置生成配对码，桌面管理员完成配对后，再分别授权模型推理和数据同步。

| 批次 | 已接入内容 | OpenChamber 实现会话 |
|---|---|---|
| 1 | 课程、Markdown 导入、批注、搜索与导出 | `ses_d2f7408d1ffeELJrbHhohZkA66` |
| 2 | 生成任务、恢复、PDF 与图片、修订及知识点 | `ses_d2f59d8baffejf6dnknaVC1x7u` |
| 3 | 练习、题库、错题、复习、画像与统计 | `ses_d2f32d2c1ffeHFbplpSUiFzKmi` |
| 4 | 助教确认、导图、数学与拍照解题 | `ses_d2f1275d3ffeLUrRGUUJd9Y06T` |
| 5 | 配对、推理、同步、备份恢复与升级 | `ses_d2ee54b5cffeB17GvpDGCLkxD9` |
| 6 | 独立版本、构建、更新检查与部署脚本 | `ses_d2e452009ffeE6aMn5RhgdlOQb` |

## 已验证

- 本机 Windows Nginx、临时 Server 和无头 Edge 验证禁用 JS 的首页、登录、缓存隔离、手工建课、两章导入与刷新、题库、仪表盘、错题、导图、配对码。重启后核对导出和第二账号隔离。
- 临时双端数据库和回环 WebSocket 验证换绑、撤权、并发编辑、冲突与删除，18 个同步域按相反顺序合并，再次同步零新增。备份恢复和逐账号升级测试 5 项通过。
- Web 和桌面前端生产构建通过。发布与部署相关 23 项测试通过，含单独补跑的首页生成脚本。Nginx 实测 Web 和 Server 分别报告 1.0.0，API 1.0。发布工作流做了 YAML 和 Bash 语法检查。

## 边界与运维

- [配对、授权及同步范围](LearnFlow-Web批次5-配对与推理契约.md) 说明了未同步的数据。网页代码运行按计划暂缓。模型链路使用模拟响应，未连接真实付费模型。
- [备份恢复与升级](LearnFlow-Web批次5-备份恢复与升级说明.md) 仅恢复到隔离目录。恢复后需重新登录和配对。未导入历史 relay.db。
- [独立发布与回滚](LearnFlow-Web批次6-独立发布更新与回滚.md) 说明标签和部署命令。按用户要求跳过 Docker 实机验收，部署命令使用模拟执行器验证。未运行线上 CI、发布镜像或部署。需两个组件成功发布并取得真实摘要后才能按清单全新安装。没有执行桌面安装包升级或卸载。

## 2027-01-02 独立审核后的修复

下表对应 2027-01-01 审核的 16 个编号。OpenChamber 课程功能会话为 `ses_d2e1cdbdaffebYwurTdcxbdhRk`，缺陷修复由 Codex 在同一工作区完成。

| 编号 | 当前处理 | 验证情况 |
|---|---|---|
| 1 | 解决冲突前在写事务内复查正文，冲突内容变化时替换冲突 ID，历史解决记录不能再直接重放正文。 | 双端均在 v5 冲突后保存 v6，旧请求返回 409，刷新冲突可合并为 v7。 |
| 2 | 设置页仅保留双向同步。桌面单向请求返回 400，云端也拒绝非双向模式。 | 两侧各有独有课程时，拒绝旧请求且两侧均未传入对端课程。未实现真正的单向传输。 |
| 3、14 | 双端有序分片、摘要校验、限制完整响应及操作记录。 | 覆盖 10 章、每章 6 万字符及后续回传。仍使用完整快照，单次逻辑消息上限 64 MiB，超限拒绝。缓存上限未做长期压力测试。 |
| 4、5 | 清空助教消息写入墓碑。桌面历史文件与当前正文分开，删除推迟到提交后，全文索引初始化不再提前提交。 | 云端清空后检查桌面消息为零。历史回放后手动回滚，原正文及版本仍可读取。 |
| 6 | WebSocket 同步计入在途工作，写入提交前检查账号和设备授权。库仍被占用时保留删除中状态。 | 覆盖授权、客户端并发变化和关闭超时。未穷举提交瞬间撤权的全部时序。 |
| 7、8、9 | 单章确认限制重试范围，失败步骤不再报告成功，部分失败保留可读章节。模型流报错或提前结束保留 partial。 | 模拟双章全部失败后重试一章只增加一次调用，验证流内错误、长度截断和意外 EOF。 |
| 10、11 | 新增 Web 普通课程重命名、删除、章节高亮对比和整课问答。 | 5 项隔离测试覆盖账号隔离、关联与墓碑、在途生成删除、对比和整课问答。 |
| 12、13 | 前端按认证能力启用管理和执行入口，缓存请求绑定发起时的代次。 | Edge 模拟三种本地权限验证设置页请求，另有 Web 登录和缓存隔离联调。未做跨标签页切换期间的延迟响应注入。 |
| 15、16 | 发布前对照 main，拒绝版本倒退和同版本更换摘要。管理后台从同源 Web 读取实际版本并带入更新查询。 | 清单单测、工作流和管理脚本语法检查通过，本地 Nginx 读取两个版本成功。未在线发版。 |

前端类型检查、平台测试、双端生产构建和本机 Edge 学习流程通过。此轮为定向回归，未执行 Docker、真实付费模型、线上部署或安装包验收。同步范围和传输限制见[配对与推理契约](LearnFlow-Web批次5-配对与推理契约.md)。

## 2027-01-02 第二轮独立审核修复与全量回归

依据[第二轮独立审核报告](LearnFlow-Web第二轮独立审核报告.md)，已完成报告所列全部缺陷修复（P0 × 2、P1 × 12、P2 × 13）及 8 组发布前架构清理，并补充三端回归测试。

### 主要改动

- **服务端与共享内核**：补全 `has_model_config_readonly` 的 `tunnel_manager` 导入并记录异常（P0-1）；统一 `cloud_features`/`local_features` 与桌面只读配置探测，返回 `ready`/`needs_model`（P1-11）；完善分片组装超时与字段校验、请求 ID 长度上限与错误回传（P1-4）；生成入口先查 `course_generate` 并核对文档状态，流式调用与 worker 校验 `finish_reason` 与 `message_end` 完整性（P1-1、P1-2）；设备列表暴露真实 `worker_online` 并在撤销同步授权时断开连接，删除中账号拒绝启用或轮换密钥（P1-8、P2-5）；删除课程/文档/批注级联写入对话与消息墓碑，版本文件注册回滚清理，`sync_operations` 上限收敛至 512 条（P2-3、P2-4、P2-5）；跳过 `unsupported` 题目的复习排期与错题/薄弱点统计（P1-10）；桌面 `_tool_trigger_sync` 迁移至新同步引擎并拒绝非双向请求（P2-2）；云端助教补齐 `render_math_plot`、`list_mindmaps`、`get_mindmap` 与图表持久化（P2-11）；`vision` 场景支持回退至 `chat`/`generation`；`import-legacy` 标记废弃（P1-12）；`x-learnflow-web-version` 正则校验（P2-7）；收敛流式异常与课程状态聚合（P2-6）。
- **前端与隔离**：新增 `userStorage.ts` 按用户隔离 5 处私有浏览器存储并在登出时清理（P1-9）；移除废弃 `getRelayConfig`/`isRelayServer` 调用，能力判定收敛至 `capabilities.features.course_generate === "ready"`（P0-2、P1-11）；补齐 `isApiVersionCompatible` 主版本校验（P2-9）；`sse.ts` 统一抛出 `ApiError`（P2-10）；`saveBlobAs` 改用 `isDesktopShell` 确保 Web 产物不含 `__TAURI`（P2-8）；拆分 `canPlot` 与 `canRunCode`，恢复云端章节摘要与设置项入口（P1-5、P1-6、P1-7）；调整文案、折叠运维命令并补齐 `nginx.conf` 静态路径（P2-12、P2-13）。
- **发布与清理**：单组件发布合并另一组件已发布字段，CI 推送镜像前执行 `precheck`（P1-3、P2-1）；`.dockerignore` 排除测试与文档，`server/docker-compose.yml` 移除 `watchtower`；修正 `frontend/package.json`、`backend/pyproject.toml`、`server/requirements.txt` 依赖；桌面构建删除 `sw.js`；移除 `server/admin_db.py` UTF-8 BOM；清理 `server/main.py`、`server/tenancy.py`、`server/tunnel.py`、`backend/app/api/relay.py` 旧逻辑并删除 12 个废弃文件；更新 `quality-gate` 脚本并新增 `server/test_batch8_audit2_fixes.py`、`backend/tests/test_batch8_audit2_fixes.py`、`frontend/tests/audit2-fixes.test.mjs`。

### 本轮验证结果

- `packages/learnflow_core/tests`：23/23 通过（0.311s；同步修正 `test_learnflow_core.py` 模板数 26→27 与 `course_generate` 预期 `needs_model`，并在 `test_bank_logic.py` 屏蔽 `openpyxl` 验证标准库降级路径）。
- `backend/tests`：28/28 通过。
- `server` 全量单测：117 项运行，OK（skipped=1，70.234s）。
- `server/test_admin.py`：6/6 独立测试全部通过。
- 前端：`typecheck` 通过，`platform-environments.test.mjs` 与 `audit2-fixes.test.mjs` 共 8/8 通过，桌面端与 Web 端生产构建通过（桌面静态产物无 `sw.js`，Web 产物无 `__TAURI`）。
- 严格 UTF-8 Python AST 扫描：0 错误。

### 仍未验证边界

- 未执行 Docker 实机验收、真实付费模型调用、线上 GHCR CI 发布与部署、桌面 NSIS 安装包升级/卸载。
- 未穷举跨库撤权瞬间时序、64 MiB 弱网长期压测及跨标签页切换期间的延迟响应注入。
- 尚未执行 `git commit`、`git push` 或任何发版标签操作。

## 发布准备核对与整理（未发版、未提交）

- **锁文件同步**：`frontend/package-lock.json` 已同步 `frontend/package.json`（补入 `@tauri-apps/api: ^2.12.1`，移除 `zustand`）；`backend/uv.lock` 已同步 `backend/pyproject.toml`（纳入 `websockets`），`uv lock --check` 通过。
- **发布/更新缺陷修补**：桌面更新器（`backend/app/services/update.py`）新增桌面 tag 正则过滤，忽略 `server-v*` / `web-v*` 组件 Release 并在仅剩组件 Release 时回落 `/releases/latest`；CI 单组件发布清单合并新增 `--existing-root ..`（`scripts/learnflow_release.py`、`scripts/release_manifest.py`、`.github/workflows/docker-build.yml`），从 `main` 现有清单保留另一已发布组件。
- **文档与操作手册对齐**：同步修正 `README.md`、`server/README.md`、`docs/LearnFlow-Web批次6-独立发布更新与回滚.md`、`server/双镜像联调.md` 及 `.agents/skills/release-learnflow/SKILL.md` 中双镜像部署、同步边界、鉴权方式、7 处桌面版本号、已移除 Watchtower、`import-legacy` 废弃与新同步测试路径。
- **版本与清单基线**：桌面 `0.6.8`（7 处 `--dry` 校验通过）、Server `1.0.0`（`server/VERSION` 与 `server/config.py` 一致）、Web `1.0.0`（`web/VERSION` 一致）、API `1.0`；三份清单结构合法且保持 `published: false` 占位状态。
- **验证结果**：`uv lock --check` 退出 0、前端依赖键与 lockfile 一致、严格 UTF-8 AST 5/5 通过、`backend/tests` 30/30 通过、`server.test_batch6_release_update` + `server.test_batch8_audit2_fixes` 27/27 通过、前端 `typecheck` 与 8/8 测试通过。
- **工作区盘点**：共 263 项变更（`M 109` / `D 39` / `?? 115`，无异常临时未跟踪文件）；`server/data/` 含 62 项 gitignore 文件（59 个 `lf-stats-test-*` 目录、`admin.db`、`relay.db`、`server_config.json`），未做删除。未执行 `git commit`、`git push` 或打标发版。
