# LearnFlow-Web 批次 6：独立发布、部署更新与回滚

对应 `docs/LearnFlow-Web独立运行与前后端拆分方案.md` §7.2。本批次把 **发布** 与 **部署更新** 解耦：Server 与 Web 各有独立版本源、独立 tag、独立镜像与组件清单；应用内只提供检查更新与发布说明，不再触发旧的全局 Watchtower / Docker Socket / 自定义命令更新。

## 1. 版本源与独立 tag

| 组件 | 版本源 | API 兼容声明 | 镜像 | 独立 tag | 单组件清单 |
|---|---|---|---|---|---|
| Server | `server/VERSION`（初始 `1.0.0`），`server/config.py` 的 `SERVER_VERSION` 同步 | `server/api-compat.json`：`api_version`、`supported_api` | `ghcr.io/zxxhz/learnflow-server` | `server-v1.0.0` | `server-updates/version.json` |
| Web | `web/VERSION`（初始 `1.0.0`） | `web/api-compat.json`：`api_version`、`requires_server_api` | `ghcr.io/zxxhz/learnflow-web` | `web-v1.0.0` | `web-updates/version.json` |
| 桌面 | 既有 `sync_versions.py` 七处版本源 | 不参与 Server/Web API 协商 | 桌面安装包 | `v*` | 桌面 `latest.json` |

- 桌面 `v*` 与 `backend/scripts/sync_versions.py` 不再修改 `server/config.py`，也不会触发 Server/Web 镜像构建；桌面发布只发桌面 Release。
- 组件版本使用 `scripts/sync_component_versions.py` 单独更新：
  ```bash
  python scripts/sync_component_versions.py server 1.0.1 --dry
  python scripts/sync_component_versions.py server 1.0.1
  python scripts/sync_component_versions.py web 1.0.1
  ```
- Web 构建会把 `web/VERSION` 与 `web/api-compat.json` 写入 `/app/version.json`，供部署脚本与检查更新读取；Server `/health` 与 `/api/relay/system/version` 返回 `component`、`version`、`api_version`、`supported_api`。
- `learnflow_core.API_VERSION` 当前为 `1.0`，与 `server/api-compat.json`、`web/api-compat.json` 保持一致；修改 API 契约时同时调整两处兼容范围。

## 2. 组件清单（固定镜像 digest）

清单格式见 `scripts/learnflow_release.py`：

- `server-updates/version.json`：Server 单组件清单。
- `web-updates/version.json`：Web 单组件清单。
- `updates/version.json`：可联合触发的发布计划，包含 `order`（例如 `["server", "web"]`）与 `components` 内各组件清单。

关键字段：

| 字段 | 含义 |
|---|---|
| `format` / `schema` | `learnflow-component-release-v1` 或 `learnflow-release-manifest-v1` |
| `component` / `version` / `tag` | 组件、独立版本号与独立 tag（`server-v*` / `web-v*`） |
| `image` / `digest` / `image_ref` | 镜像名、固定 `sha256:<64位>` digest、`image@digest` |
| `api_version` / `supported_api` / `requires_server_api` | 组件 API 版本与兼容范围 |
| `order` / `order_index` | 联动更新顺序；部署脚本按此顺序逐步执行 |
| `notes` / `release_notes` / `published_at` | 发布说明与发布时间 |
| `published` / `source_commit` / `workflow_run` | 发布状态与构建来源 |

仓库初始提交的 `1.0.0` 清单是 `published: false` 的占位清单（占位 digest 全零），用于展示结构与启动检查；**部署脚本拒绝占位 digest 与未发布清单**。正式清单只能由构建工作流在镜像构建成功后写入真实 digest。

## 3. 发布流程（GHCR 构建工作流）

工作流：`.github/workflows/docker-build.yml`。

触发方式：

1. **独立 tag**：
   - 推送 `server-v1.0.0` → 只构建并推送 Server 镜像，成功后更新 `server-updates/version.json` 与 `updates/version.json`。
   - 推送 `web-v1.0.0` → 只构建并推送 Web 镜像，成功后更新 `web-updates/version.json` 与 `updates/version.json`。
   - 触发前必须先用 `scripts/sync_component_versions.py` 把对应版本源改成与 tag 一致，工作流会校验 tag 与版本源。
2. **联合触发**：GitHub Actions 手动运行 `workflow_dispatch`，`components` 选择 `both` / `server` / `web`，可填写发布说明；`both` 会构建两个镜像并按 `server,web` 顺序写入同一份 `updates/version.json`。任一镜像构建失败时，清单发布 job 不会执行。

发布成功后的动作：

- 以 `docker/build-push-action` 输出的真实 `digest` 生成清单，镜像引用固定为 `ghcr.io/zxxhz/learnflow-server@sha256:...` / `ghcr.io/zxxhz/learnflow-web@sha256:...`；
- 校验 `server-updates/version.json`、`web-updates/version.json`、`updates/version.json`；
- 提交并推送清单到 `main`（`server-updates/`、`web-updates/`、`updates/`）；
- 创建/更新独立组件 Release（`server-v*` / `web-v*`）并上传对应 `version.json` 资产，指定 `--latest=false` 保留桌面 Latest。

更新检查读取的是 `main` 分支的 `*-updates/version.json`（可用 `UPDATE_MANIFEST_BASE_URL` 覆盖基地址），**不访问 GitHub Releases API `/releases/latest`，不依赖桌面 Release 翻页**。

## 4. 全新安装

首次部署使用 `updates/version.json`（或同时传入两个单组件清单）：

```bash
python scripts/deploy_components.py install \
  --manifest server-updates/version.json --manifest web-updates/version.json \
  --compose-file server/docker-compose.yml \
  --project-name learnflow \
  --base-url http://127.0.0.1:8421
```

脚本行为：

- 校验清单 `published`、固定 digest（拒绝 `:tag`/占位 digest）、`image_ref == image@digest`；
- 检查 Server `supported_api` 覆盖 Web `requires_server_api`；
- 按清单 `order`（默认 `server → web`）逐组件执行 `docker compose pull <service>` 与 `docker compose up -d --no-deps --force-recreate --wait <service>`，通过 `LEARNFLOW_SERVER_IMAGE` / `LEARNFLOW_WEB_IMAGE` 注入固定 `image@digest`，`pull_policy` 设为 `always`；
- 每一步都校验健康与目标版本：Server 检查 `/health`（`status=ok`、版本），全新安装时通过容器内 curl 检查，避免依赖尚未启动的 Web；Web 检查 `/` 与 `/app/version.json`（`version`）；失败立即停止后续步骤并返回非零退出码；
- 全新安装不依赖旧服务、旧数据或桌面客户端；首次初始化码仍从 Server 日志获取。

预演（不执行 Docker）：

```bash
python scripts/deploy_components.py install --manifest server-updates/version.json --manifest web-updates/version.json --dry-run
```

## 5. 按清单更新

### 5.1 单组件更新

```bash
# 仅更新 Server（兼容性要求新 Server 支持当前 Web 所需 API）
python scripts/deploy_components.py update --manifest server-updates/version.json

# 仅更新 Web（兼容性要求当前 Server 支持新 Web 所需 API；不会重启 Server）
python scripts/deploy_components.py update --manifest web-updates/version.json

# 也可以从联动清单中只选一个组件
python scripts/deploy_components.py update --manifest updates/version.json --component web
```

- 所有 `up` 命令都带 `--no-deps`，只操作目标 service；仅更新 Web 时不会对 `learnflow-server` 执行 pull/up/restart，Server 容器 ID 保持不变。
- 兼容性预检在**任何 Docker 操作之前**执行：
  - 更新 Web 前探测当前 Server 的 `api_version` / `supported_api`，校验是否覆盖新 Web 的 `requires_server_api`；不兼容则中止并提示先更新 Server 或使用联动清单。
  - 更新 Server 前探测当前 Web 的 `requires_server_api`，校验新 Server 的 `supported_api` 是否覆盖；不兼容则中止并提示联动更新 Web。
  - 无法探测对端当前 API 时默认中止（可用 `--current-state <json>` 显式提供离线状态）。
- 每一步更新后校验健康与版本，失败即停，不继续后续组件。

### 5.2 按序联动更新

```bash
python scripts/deploy_components.py update --manifest updates/version.json
```

- 按 `updates/version.json` 的 `order` 顺序执行（联合发布默认 `server → web`）。
- 预检同时检查目标版本互相兼容以及每一步中间态（例如先更新 Server 时新 Server 必须仍兼容旧 Web；否则拒绝该顺序）。
- 每步完成后验证健康与目标版本，再进入下一步；任何一步失败立即停止，后续组件不会执行。

### 5.3 常用选项

| 选项 | 说明 |
|---|---|
| `--manifest` | 清单路径，可重复；支持单组件清单或 `updates/version.json` |
| `--component` | 仅目标组件 `server` / `web` / `both`（可重复或逗号分隔） |
| `--compose-file` | 默认 `server/docker-compose.yml` |
| `--project-name` | Compose 项目名，部署时应保持稳定 |
| `--env-file` | 传给 `docker compose --env-file` |
| `--base-url` | 健康/版本探测入口，默认 `http://127.0.0.1:8421`（或 `WEB_PORT` 对应端口） |
| `--timeout` / `--interval` | 单步健康与版本校验超时/重试间隔，默认 90s / 2s |
| `--dry-run` | 只打印计划与命令，不运行 Docker |
| `--current-state` | 离线/测试用当前组件状态 JSON |

部署前建议先配置 `.env` 中的 `SITE_*`、`SERVER_SECRET_KEYS`、`TRUSTED_PROXIES`、`TRUSTED_HOST_PROXIES` 等；Compose 默认仍保留本地构建模式（`WEB_TAG`/`SERVER_TAG=local`、`pull_policy=never`），发布部署通过清单与注入镜像变量使用 GHCR 固定 digest。

## 6. 检查更新与说明（只读）

- Server `GET /api/relay/system/version`（公开只读）读取 `server-updates/version.json` 与 `web-updates/version.json`（带 10 分钟内存缓存），返回：
  - `current_version` / `latest_version` / `has_update` / `release_notes` / `published_at` / `html_url`；
  - `components.server`、`components.web`（版本、固定 digest、`api_version`、兼容范围、顺序、发布说明）；
  - `update_order`、`update_instructions`、`deploy_command`、`manifest_url`；
  - `can_auto_update: false`、`update_driver: "disabled"`。
- 管理后台「系统更新」页面与设置页「云端组件版本与更新说明」卡片只展示检查更新、组件版本、兼容顺序、发布说明与部署命令；不再显示/调用在线一键更新。
- `POST /api/relay/system/update` 与 `POST /api/admin/system/update` 保留鉴权但只返回 `status: "disabled"` 和部署侧指引；旧的 Watchtower HTTP API、Docker Socket、`UPDATE_COMMAND` 入口及 `server/docker-compose.yml` 中的 `watchtower` 服务均已移除，业务容器不再带 `watchtower.enable` 标签，也没有 `WATCHTOWER_URL` / `WATCHTOWER_TOKEN`。

## 7. 回滚

回滚同样通过部署侧按**固定 digest 清单**执行，不依赖镜像可变 tag，不调用应用内更新：

1. **保留旧清单**：每次发布后保存上一版 `server-updates/version.json`、`web-updates/version.json`、`updates/version.json`（或从 git 历史 / 独立 Release 资产取回），回滚时直接指定旧清单：
   ```bash
   # 示例：回滚上一版本联动清单（按旧清单 order 逐组件校验）
   python scripts/deploy_components.py rollback --manifest /path/to/previous/updates/version.json
   # 示例：只回滚 Web（不重启 Server）
   python scripts/deploy_components.py rollback --manifest /path/to/previous/web-updates/version.json --component web
   ```
2. **先看兼容再执行**：回滚同样执行兼容性预检与逐步健康/版本校验；失败即停。若回滚 Web 后旧 Web 需要旧 Server API，应先回滚 Server（或使用旧联动清单按序回滚），顺序错误会在执行前被拒绝。
3. **部分失败处理**：脚本失败后不会自动继续；查看输出的 `failed_component` 与退出码，先修复镜像/健康检查/入口探测问题，再按旧清单从失败组件继续执行（或按反向顺序回滚已更新的组件）。不要用 `:latest` 或未固定 digest 的镜像覆盖。
4. **数据与 schema**：Server 回滚涉及租户库 schema 时，先按 `docs/LearnFlow-Web批次5-备份恢复与升级说明.md` 做升级前备份；若新 Server 已升级 schema，旧 Server 会因未来版本拒绝打开对应租户库，此时应优先恢复旧 Server 版本对应的兼容数据或保持新 Server。Web 回滚不触碰 Server 数据与进程。
5. **只更新 Web 的验证**：回滚/更新 Web 前后记录 `docker compose ps -q learnflow-server`，容器 ID 必须保持不变；验证 `/`、`/app/version.json` 与 `/health`。

## 8. 限制与验收

- 本批次不运行真实 Docker、不发布镜像、不打 tag、不推送 GitHub；发布工作流与部署执行器通过静态校验和模拟执行器测试（`server/test_batch6_release_update.py`）验证。
- 应用内独立一键更新在执行器完成目标隔离验收前不启用；当前仅支持部署侧脚本按清单执行。
- 旧 Watchtower 全局更新入口已禁用；不要再通过 Watchtower 更新业务容器。
- 兼容性判断依据 `api_version` / `supported_api` / `requires_server_api`；节点协议版本不参与 Web 与 Server 的 API 兼容判断。
