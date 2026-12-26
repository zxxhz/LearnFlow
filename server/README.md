# LearnFlow 云端中转服务端 (LearnFlow Relay Server)

> 自建云端中转与独立学习服务端：公开首页（白色背景 LearnFlow 悬浮卡片，底部悬挂 ICP/公安备案信息）、管理后台（密码 + 2FA）、多用户 API Key 与每用户独立数据/私有 LLM 配置、反向隧道 Worker 隔离、云端 SQLite 数据同步与 Docker 一体化部署。

---

## 核心特性

- **公开首页 `/`**：白色背景上居中展示 LearnFlow 立体悬浮卡片（始终悬浮的柔和投影；鼠标靠近卡片周围 84px 范围时，卡片按连续指针位置朝相反方向轻微倾斜躲开，离开后阻尼回正），无导航；页面底部固定显示管理后台配置的 ICP 备案号与公安备案号（带链接）。登录后的网页 SPA（`/app/`）与管理后台（`/admin`）不显示备案信息。
- **管理后台 `/admin`**：
  - 首次启动使用一次性初始化码（仅进程内存生成并输出到启动日志，不写入磁盘；可用环境变量 `ADMIN_SETUP_TOKEN` 固定）创建管理员并强制绑定 TOTP 2FA；
  - 登录：密码（scrypt 加盐哈希）+ TOTP 动态验证码，支持一次性恢复码；
  - CSRF 校验 + 同源校验 + 登录/验证码限速 + 会话 Cookie（HttpOnly / SameSite=Lax，HTTPS 下 Secure）；
  - 支持修改密码、重新生成 2FA 恢复码、查看服务端版本并触发在线更新（Watchtower / Docker Socket / 自定义命令）。
- **多用户 API Key（手动添加）**：
  - 每个用户绑定一把访问 Key，类似大模型 API Key；普通用户**没有管理后台登录权限**；
  - 后台添加用户时默认生成 `lfk_` 开头的高强度随机 Key，也支持自定义 Key（16-128 位字母/数字/下划线/点/波浪线/短横线）；
  - 数据库只保存 Key 的 SHA-256 哈希，完整 Key 仅在创建/重新生成时显示一次；
  - 支持编辑备注、禁用/启用、重新生成 Key；禁用或轮换后旧 Key 立即失效，并主动断开该用户已连接的 Worker；
  - 列表展示每个用户的**最后使用时间**（任意有效 API / Worker 请求刷新，节流写入）与最近 IP。
- **每用户独立数据空间**：
  - 每个用户一个独立 SQLite 文件：`data/users/<user_id>/relay.db`；
  - 课程、讲义、题库、作答、错题、思维导图、批注、学习者画像、墓碑与 AI 解析缓存全部按用户隔离；
  - 反向隧道 `/ws/relay` 的 Worker 绑定所属用户，请求只会派发给同用户的 Worker，云端 AI 回退也只读取该用户的数据。
- **每用户私有 LLM 配置与 AI 用量**：
  - 每个 Key（账号）可在网页/桌面端设置页单独配置自己的云端 LLM Base URL、API Key 与 Model（`/api/relay/ai-mode`），**管理后台不展示、不读取**；
  - 每个账号自己的云端 AI 用量（调用次数、输入/输出 tokens、按天/按模型）仅本人可见：`/api/relay/ai-usage`，并显示在设置页云端大模型配置卡片中；
  - 旧的全局 `RELAY_SERVER_TOKEN` 与 `SERVER_LLM_API_KEY` / `server_config.json` 不再作为新账号默认配置；旧版 `data/relay.db` 可用 CLI 手动导入指定用户。
- **三种 AI 执行模式（按用户配置）**：`auto`（本地 Worker 在线优先，离线自动回退该用户配置的云端 LLM）、`cloud`、`local`。
- **安全更新**：业务容器不挂载 `docker.sock`，由内部 Watchtower 容器响应管理后台触发的更新。

---

## 快速部署 (Docker Compose 推荐)

```yaml
services:
  learnflow-relay:
    image: ghcr.io/zxxhz/learnflow-server:latest
    container_name: learnflow-relay
    restart: unless-stopped
    pull_policy: always
    ports:
      - "${SERVER_PORT:-8421}:${SERVER_PORT:-8421}"
    environment:
      - SERVER_PORT=8421
      # 可选：固定首次初始化码；不设置则首次启动在内存中自动生成并只输出到启动日志（不落盘）
      # - ADMIN_SETUP_TOKEN=your_one_time_setup_token
      # 可选：管理员会话有效期（小时），默认 12
      # - ADMIN_SESSION_HOURS=12
      - WATCHTOWER_URL=http://watchtower:8080/v1/update
      - WATCHTOWER_TOKEN=learnflow_update_secret
    volumes:
      - ./data:/app/data
    labels:
      - "com.centurylinklabs.watchtower.enable=true"
    healthcheck:
      test: ["CMD", "python", "-c", "import os, urllib.request; p=os.getenv('SERVER_PORT','8421'); urllib.request.urlopen(f'http://127.0.0.1:{p}/health')"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 5s

  watchtower:
    image: containrrr/watchtower:latest
    container_name: learnflow-watchtower
    restart: unless-stopped
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
    environment:
      - DOCKER_API_VERSION=1.44
      - WATCHTOWER_CLEANUP=true
      - WATCHTOWER_LABEL_ENABLE=true
      - WATCHTOWER_HTTP_API_UPDATE=true
      - WATCHTOWER_HTTP_API_TOKEN=learnflow_update_secret
      - WATCHTOWER_POLL_INTERVAL=86400
```

启动后：

1. 查看日志中的一次性初始化码：`docker compose logs learnflow-relay | grep 初始化码`
   （初始化码只保存在进程内存中，不会写入文件；也可自行配置 `ADMIN_SETUP_TOKEN` 固定）；
2. 打开 `https://你的域名/admin`，输入初始化码创建管理员并绑定 TOTP 验证器，保存一次性恢复码；
3. 在管理后台「用户与 Key」中添加用户并复制生成的访问 Key；
4. 在管理后台「备案设置」中填写 ICP 备案号/链接与公安备案号/链接，对外首页 `/` 底部立即生效；
5. 普通用户使用 `https://你的域名/app/`（网页 SPA，首次输入访问 Key）或桌面端配置服务器地址 + 访问 Key；
6. 用户在设置页「云端服务端大模型 API 配置」中填写自己的 LLM Base URL / API Key / Model，并查看自己的 AI 用量。

> 旧版数据迁移：`docker compose exec learnflow-relay python -m server.admin_cli import-legacy --user-id <用户ID>` 可将旧 `data/relay.db` 复制到指定用户的租户目录（原文件保持不动）。旧 `RELAY_SERVER_TOKEN` 不自动导入。

---

## 环境变量

| 变量名 | 默认值 | 说明 |
| :--- | :---: | :--- |
| `SERVER_HOST` | `0.0.0.0` | 服务端监听地址 |
| `SERVER_PORT` | `8421` | 服务端监听端口 |
| `DATA_DIR` | `server/data`（容器内 `/app/data`） | 持久化目录：`admin.db`、`users/<id>/relay.db` 等（初始化码不落盘） |
| `STATIC_DIR` | 自动探测 | 前端构建产物目录（容器内 `/app/static`，前端以 `/app/` 基路径构建） |
| `ADMIN_SETUP_TOKEN` | 空 | 可选：固定首次初始化码；不设置则在进程内存中自动生成并输出到启动日志 |
| `ADMIN_SESSION_HOURS` | `12` | 管理员登录会话有效期（小时） |
| `WATCHTOWER_URL` / `WATCHTOWER_TOKEN` | 空 | 内网 Watchtower 更新触发端点与密钥 |
| `UPDATE_COMMAND` | 空 | 可选：自定义在线更新命令（管理后台触发） |
| `MAX_RELAY_BODY_BYTES` / `MAX_PROXY_BODY_BYTES` | 50MB / 25MB | 请求体上限 |
| `CORS_ORIGINS` | 空 | 跨源白名单（逗号分隔，默认不放行跨源） |

> `RELAY_AUTH_REQUIRED` / `RELAY_SERVER_TOKEN` / `AI_MODE` / `SERVER_LLM_API_KEY` 等旧环境变量在新版中不再用于用户鉴权与用户 LLM 配置，可移除；旧 `data/server_config.json` 不再自动载入。

---

## 路由与权限

| 路径 | 访问要求 | 说明 |
| :--- | :---: | :--- |
| `/` | 公开 | 公开首页（LearnFlow 悬浮卡片）+ 底部备案信息（无导航） |
| `/health`、`/api/relay/health` | 公开 | 轻量探针，供 Docker/反代健康检查 |
| `/api/relay/system/version` | 公开 | 服务端版本信息 |
| `/admin`、`/admin/assets/*` | 公开壳 + 管理登录 | 独立管理后台静态界面 |
| `/api/admin/session`、`/api/admin/setup*`、`/api/admin/login*` | 公开（限速 + 同源） | 初始化/登录/2FA 验证 |
| `/api/admin/*`（其余） | 管理员会话 + CSRF | 用户/Key、备案设置、管理员安全、系统更新 |
| `/app/*` | 用户访问 Key | LearnFlow 网页 SPA（未鉴权时显示 Key 录入页；静态资源公开） |
| `/api/*`（除上述公开/管理路径） | 用户访问 Key | 同步、课程/题库查询、AI 问答等（按用户隔离） |
| `/ws/relay` | 用户访问 Key | Worker 反向隧道（绑定用户，按用户派发） |

Key 可通过 `x-server-token` / `x-access-token` 请求头、`?token=` 查询参数或 `lf_server_token` Cookie 传递；`POST /auth/verify` 用于网页录入 Key 后下发 HttpOnly Cookie。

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

# 手动迁移旧版 relay.db 到指定用户租户目录
python -m server.admin_cli import-legacy --user-id <用户ID>
```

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
