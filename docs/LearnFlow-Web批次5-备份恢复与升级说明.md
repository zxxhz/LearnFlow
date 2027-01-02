# LearnFlow-Web 批次 5：备份、恢复与 schema 升级说明

对应 `docs/LearnFlow-Web独立运行与前后端拆分方案.md` §6.2、§6.4。仅针对新系统 `admin.db` + 每租户 `learnflow.db` + 受管 `files/`，不导入旧版 `relay.db`。

## 备份

```bash
python -m server.admin_cli backup --out /path/to/new-backup-dir
```

- 目标目录必须不存在，不会覆盖已有备份；失败时清理 staging，上一次有效备份保持不动。
- 备份内容：
  - `admin.db` 一致快照（账号映射、启用/禁用、删除中状态、设备与会话等管理数据）；
  - 每个账号 `learnflow.db` 一致快照（SQLite backup API + `integrity_check`）；
  - 每个账号受管 `files/` 目录（含正文版本、原件等）；
  - 备份时点的 `deletion_manifest.json` 删除清单快照；
  - `manifest.json`（各数据库/受管文件 SHA-256、租户列表、统计摘要）。
- 正文版本固定：先对租户库做一致快照，再复制版本文件并逐个校验 `document_versions.content_hash`；文件缺失/摘要不匹配/受管文件复制失败都会使备份明确失败。

## 离线恢复到全新隔离目录

```bash
python -m server.admin_cli restore \
  --backup /path/to/backup-dir \
  --target /path/to/new-isolated-dir
```

可选参数：`--data-dir <当前数据目录>`（读取当前 `admin.db`/`deletion_manifest.json` 以重放备份之后的删除清单）、`--deletion-manifest <文件或目录>`（可重复，用于离线机器补充删除清单）。

- 目标必须不存在或为空目录，且不能是当前数据目录本身或位于当前 `data/users/` 内；不会自动替换线上数据目录。
- 先写同父目录 staging，校验通过后再原子改名；任何失败都不生成半成品目标。
- 校验内容：备份清单与全部文件摘要、管理库与租户映射、`schema_version`、`workspace_id`、正文版本摘要、设置（`tenant_settings` 中 `preferences`/`llm_meta` JSON 与 `tenant_secrets` 元数据完整性，不读取/解密密钥明文）、模型用量（`model_attempts`/`ai_usage` 数值合法性及汇总）。
- 重放删除清单：合并备份内清单、备份内管理库清单、当前线上 `admin.db` 删除清单、当前 `deletion_manifest.json` 及额外指定清单；从恢复出的管理库和租户目录中移除已注销用户，并把清单写回恢复目录，防止旧备份复活已注销账号。
- 禁用/删除中状态保持：恢复出的账号启用状态必须与备份快照一致，删除清单之外的用户不会被重新启用。

## schema_version 逐库升级

- 打开租户库前读取 `schema_meta.schema_version`：
  - 等于当前支持版本：正常打开并做同版本幂等补列；
  - 低于当前版本：先对该租户库做升级前一致快照，保存到 `data/backups/upgrades/<user_id>/learnflow-v<旧>-to-v<新>-<时间>.db`，再在单事务内按版本逐级迁移；
  - 高于当前版本（未来版本）：直接拒绝打开，不修改该库，并记录失败提示升级服务端或恢复兼容备份。
- 升级失败：释放该租户引擎、尝试用升级前快照还原原库，在 `admin.db.tenant_upgrade_failures` 记录失败与备份路径，之后该租户被隔离拒绝写入，其他租户不受影响。
- 恢复/清除隔离：

```bash
python -m server.admin_cli list-upgrade-failures
python -m server.admin_cli clear-upgrade-failure --user-id <user_id>
```

## 禁用与删除（§6.4）

- 禁用：先取消并等待该租户在途生成任务，再原子更新 `enabled=0`、递增 `session_gen`、撤销会话；断开节点、关闭事件流；旧代次与旧凭据失效。
- 删除：先持久化 `deleting=1`、递增代次并撤销会话；断开节点与事件流，排空生成任务，等待该租户在途上传/导出/同步请求退出；关闭租户引擎池连接后删除租户目录；最后删除管理库账号并写入可靠删除清单（`admin.db.deletion_manifest` + `deletion_manifest.json`）。
- 删除失败（如文件句柄未释放、目录清理异常）保留 `deleting` 状态和账号记录，返回可重试错误；重试成功后才写入删除清单并移除账号。
- 回调、重启恢复、模型调用/用量写入在打开租户库或创建目录前重新校验账号存在、已启用、未删除中且代次一致。

## 边界与限制

- 不导入旧版 `relay.db`，也不对低于当前版本的旧 schema 做备份/恢复迁移（恢复要求备份内租户库为当前支持版本）。
- 升级前备份仅备份租户数据库快照（表结构迁移只涉及数据库）；受管文件不在升级备份中重复复制。
- `tenant_secrets` 以密文随库备份，恢复环境仍需配置相同的密钥封装主密钥才能解密模型 API Key；备份不包含环境变量/主密钥明文。
- 受管文件复制包含租户 `files/` 下全部文件（含临时导入预览目录）；备份期间若正文版本文件被并发清理导致缺失，备份会明确失败而不是生成不一致备份。
- 恢复仅产出隔离目录与校验报告，不自动切换线上服务；需运维确认后手动替换/切换并重启。
- 备份与恢复不替代账号导出接口；账号导出仍只输出白名单学习数据，不含模型密钥与私有配置。

### 恢复后的访问权限

恢复必须提供当前管理库或最新的外部删除清单。异机恢复前单独保管并核对清单的新鲜度，同时核对备份后禁用的账号。能读取当前管理库时，恢复会同时保留备份后新增的禁用状态。恢复会清除管理员会话、用户会话、待验证登录、配对码和设备授权，启用恢复库后需重新登录和配对。密码和令牌仍来自备份，切换前请轮换备份后曾撤销的凭据。
