# LearnFlow 云端中转服务端 (LearnFlow Relay Server)

> 自建云端中转与独立学习服务端：公开首页（白色背景 LearnFlow 悬浮卡片，底部悬挂 ICP/公安备案信息）、管理后台（密码 + 2FA）、多用户 API Key 与每用户独立数据/私有 LLM 配置、反向隧道 Worker 隔离、云端 SQLite 数据同步与 Docker Compose 双镜像部署（`learnflow-web` + `learnflow-server`）。

---

## 核心特性

- **公开首页 `/`**：白色背景上居中展示 LearnFlow 立体悬浮卡片（始终悬浮的柔和投影；鼠标靠近卡片周围 84px 范围时，卡片按连续指针位置朝相反方向轻微倾斜躲开，离开后阻尼回正），无导航；页面底部固定显示管理后台配置的 ICP 备案号与公安备案号（带链接）。登录后的网页 SPA（`/app/`）与管理后台（`/admin`）不显示备案信息。
- **管理后台 `/admin`**：
  - 首次启动使用一次性初始化码（仅进程内存生成并输出到启动日志，不写入磁盘；可用环境变量 `ADMIN_SETUP_TOKEN` 固定）创建管理员并强制绑定 TOTP 2FA；
  - 登录：密码（scrypt 加盐哈希）+ TOTP 动态验证码，支持一次性恢复码；
  - CSRF 校验 + 同源校验 + 登录/验证码限速 + 会话 Cookie（HttpOnly / SameSite=Lax，HTTPS 下 Secure）；
  - 支持修改密码、重新生成 2FA 恢复码、只读查看 Server/Web 组件版本、发布说明与部署侧更新指引（在线一键更新已停用，不再触发 Watchtower / Docker Socket / 自定义命令）。
- **多用户 API Key（手动添加）**：
  - 每个用户绑定一把访问 Key，类似大模型 API Key；普通用户**没有管理后台登录权限**；
  - 后台添加用户时默认生成 `lfk_` 开头的高强度随机 Key，也支持自定义 Key（16-128 位字母/数字/下划线/点/波浪线/短横线）；
  - 数据库只保存 Key 的 SHA-256 哈希，完整 Key 仅在创建/重新生成时显示一次；
  - 支持编辑备注、禁用/启用、重新生成 Key；禁用或轮换后旧 Key 立即失效，并主动断开该用户已连接的 Worker；
  - 列表展示每个用户的**最后使用时间**（任意有效 API / Worker 请求刷新，节流写入）与最近 IP。
- **每用户独立数据空间**：
  - 每个用户一个独立 SQLite 文件：`data/users/<user_id>/learnflow.db` 及同级受管 `files/` 目录；
  - 课程、讲义、题库、作答、错题、思维导图、批注、学习者画像、墓碑与 AI 解析缓存全部按用户隔离；
  - 反向隧道 `/ws/relay` 的 Worker 绑定所属用户，仅提供经授权的节点推理与双向同步。
- **每用户私有 LLM 配置与 AI 用量**：
  - 每个 Key（账号）可在网页/桌面端设置页单独配置自己的云端 LLM Base URL、API Key 与 Model（`/api/settings`），**管理后台不展示、不读取**；
  - 旧的全局 `RELAY_SERVER_TOKEN`、`SERVER_LLM_API_KEY` / `server_config.json` 与旧版 `data/relay.db` 已废弃，不再支持 `import-legacy` 迁移。
- **三种 AI 执行模式（按用户配置）**：`auto`（本地 Worker 在线优先，离线自动回退该用户配置的云端 LLM）、`cloud`、`local`。
- **安全更新**：业务容器不挂载 `docker.sock`；旧全局 Watchtower 更新入口已禁用。Server 与 Web 各自独立版本（`server-v*` / `web-v*`）与固定镜像 digest 清单，由部署侧运行 `scripts/deploy_components.py` 按清单单组件或按序联动更新，详见 `docs/LearnFlow-Web批次6-独立发布更新与回滚.md`。

---

## 快速部署 (Docker Compose 双镜像推荐)

仓库根提供 `server/docker-compose.yml`（Web 与 Server 双业务镜像、同一入口）：

```bash
# 正式安装：按发布清单固定镜像 digest 部署（不运行旧 Watchtower 更新入口）
python scripts/deploy_components.py install --manifest updates/version.json
```

本地联调可使用 `docker compose -f server/docker-compose.yml up -d --build --wait`。公开首页由 Web 镜像按 `SITE_*` 环境变量生成，Server 独占数据卷；详见 `server/双镜像联调.md` 与 `docs/LearnFlow-Web批次6-独立发布更新与回滚.md`。

启动后：

1. 查看日志中的一次性初始化码：`docker compose -f server/docker-compose.yml logs learnflow-server | grep 初始化码`
   （初始化码只保存在进程内存中，不会写入文件；也可自行配置 `ADMIN_SETUP_TOKEN` 固定）；
2. 打开 `https://你的域名/admin`，输入初始化码创建管理员并绑定 TOTP 验证器，保存一次性恢复码；
3. 在管理后台「用户与 Key」中添加用户并复制生成的访问 Key；
4. 公开首页备案信息通过 Web 容器的 `SITE_ICP_NUMBER` / `SITE_ICP_URL` / `SITE_POLICE_NUMBER` / `SITE_POLICE_URL` / `SITE_SHOW_APP_ENTRY` 配置；
5. 普通用户使用 `https://你的域名/app/`（网页 SPA，首次输入访问 Key）或桌面端配置服务器地址 + 访问 Key；
6. 用户在设置页「云端服务端大模型 API 配置」中填写自己的 LLM Base URL / API Key / Model，并查看自己的 AI 用量。

---

## 环境变量

| 变量名 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `SERVER_HOST` | `0.0.0.0` | 服务端监听地址 |
| `SERVER_PORT` | `8421` | 服务端监听端口 |
| `DATA_DIR` | `server/data`（容器内 `/app/data`） | 持久化目录：`admin.db`、`users/<id>/learnflow.db` 与受管 `files/` 目录（初始化码不落盘） |
| `STATIC_DIR` | 自动探测 | 仅用于单进程本地回退；双镜像部署下静态页面由 `learnflow-web` 提供 |
| `SERVER_SECRET_KEYS` | 空 | 密钥封装主密钥（如 `k1:<base64>,old:<base64>`）；未配置时拒绝保存模型密钥 |
| `TRUSTED_PROXIES` | `172.28.0.10/32` | Server 信任的代理 IP/CIDR（双镜像默认仅信任 `learnflow-web` 容器） |
| `TRUSTED_HOST_PROXIES` | 空 | `learnflow-web` 信任的宿主机前置反代 IP/CIDR（存在 TLS 终结反代时配置） |
| `SITE_*` | 空 / 默认值 | `learnflow-web` 公开首页环境变量：`SITE_ICP_NUMBER`、`SITE_ICP_URL`、`SITE_POLICE_NUMBER`、`SITE_POLICE_URL`、`SITE_SHOW_APP_ENTRY` |
| `ADMIN_SETUP_TOKEN` | 空 | 可选：固定首次初始化码；不设置则在进程内存中自动生成并输出到启动日志 |
| `ADMIN_SESSION_HOURS` | `12` | 管理员登录会话有效期（小时） |
| `UPDATE_MANIFEST_BASE_URL` | `https://raw.githubusercontent.com/zxxhz/LearnFlow/main` | 组件发布清单基地址（只读检查更新；不访问 GitHub Releases API） |
| `LEARNFLOW_SERVER_IMAGE` / `LEARNFLOW_WEB_IMAGE` | 本地镜像 | 部署脚本注入的 `image@sha256:<digest>` 固定镜像引用 |
| `LEARNFLOW_SERVER_PULL_POLICY` / `LEARNFLOW_WEB_PULL_POLICY` | `never` | 部署脚本设为 `always`；本地构建保持 `never` |
| `MAX_RELAY_BODY_BYTES` / `MAX_PROXY_BODY_BYTES` | 50MB / 25MB | 请求体上限 |
| `CORS_ORIGINS` | 空 | 跨源白名单（逗号分隔，默认不放行跨源） |

> `RELAY_AUTH_REQUIRED` / `RELAY_SERVER_TOKEN` / `AI_MODE` / `SERVER_LLM_API_KEY` 等旧环境变量在新版中不再用于用户鉴权与用户 LLM 配置，可移除；旧 `data/server_config.json` 不再自动载入。

---

## 路由与权限

| 路径 | 访问要求 | 说明 |
| :--- | :---: | :--- |
| `/` | 公开 | 公开首页（LearnFlow 悬浮卡片）+ 底部备案信息（无导航） |
| `/health`、`/api/relay/health` | 公开 | 轻量探针，供 Docker/反代健康检查 |
| `/api/relay/system/version` | 公开 | Server/Web 组件版本、发布说明与部署指引（只读；不触发更新） |
| `/admin`、`/admin/assets/*` | 公开壳 + 管理登录 | 独立管理后台静态界面 |
| `/api/admin/session`、`/api/admin/setup*`、`/api/admin/login*` | 公开（限速 + 同源） | 初始化/登录/2FA 验证 |
| `/api/admin/*`（其余） | 管理员会话 + CSRF | 用户/Key、备案设置、管理员安全、系统更新 |
| `/app/*` | 用户访问 Key | LearnFlow 网页 SPA（未鉴权时显示 Key 录入页；静态资源公开） |
| `/api/*`（除上述公开/管理路径） | 用户访问 Key | 同步、课程/题库查询、AI 问答等（按用户隔离） |
| `/ws/relay` | 用户访问 Key | Worker 反向隧道（绑定用户，按用户派发） |

Web 登录通过 `POST /auth/verify` 校验访问 Key 并下发 HttpOnly `lf_user_session` Cookie（HTTPS 下 `Secure`），Cookie 写操作与 `/auth/logout` 强制同源 CSRF 校验；API / CLI 可通过 `x-server-token` / `x-access-token` 请求头携带访问 Key；旧版 `?token=` 查询参数与 `lf_server_token` Cookie 已拒绝；反向隧道 `/ws/relay` 使用已配对设备凭据请求头 `x-device-id` / `x-device-token`。

---

## 管理后台 CLI

```bash
# 打印首次初始化码（内存生成或读取 ADMIN_SETUP_TOKEN，不落盘）
python -m server.admin_cli setup-token

# 创建/重置管理员（密码至少 8 位；create-admin 首次登录会要求绑定 2FA）
python -m server.admin_cli create-admin --username admin
python -m server.admin_cli reset-password --username admin
python -m server.admin_cli reset-2fa --username admin

# 用户与 Key
python -m server.admin_cli list-users
python -m server.admin_cli create-user --name "小明" --note "手机/桌面"

# 备份、离线恢复到隔离目录与租户 schema 升级失败管理
python -m server.admin_cli backup --out /path/to/new-backup-dir
python -m server.admin_cli restore --backup /path/to/backup-dir --target /path/to/new-isolated-dir
python -m server.admin_cli list-upgrade-failures
python -m server.admin_cli clear-upgrade-failure --user-id <用户ID>
```

> 说明：旧版 `relay.db` 与 `import-legacy` 命令已废弃，不再执行旧库迁移。

---

## 反向代理示例（Nginx）

```nginx
server {
    listen 80;
    server_name your.domain;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl http2;
    server_name your.domain;

    ssl_certificate /etc/nginx/ssl/your.domain.crt;
    ssl_certificate_key /etc/nginx/ssl/your.domain.key;

    location / {
        proxy_pass http://127.0.0.1:8421;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
    }
}
```

Caddy 示例：

```caddy
your.domain {
    reverse_proxy 127.0.0.1:8421
}
```
