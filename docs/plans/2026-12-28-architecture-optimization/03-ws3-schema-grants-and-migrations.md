---
title: "分册 03（WS-3）：PG role_grants.json 同源授权编译与 Expand/Contract 迁移屏障"
status: active
version: "3.0.0"
date: 2026-12-28
updated: 2026-12-29
parent: "../2026-12-28-architecture-optimization-blueprint.md"
slices: "S1.3, S4.1"
---

# 分册 03（WS-3）：PG `role_grants.json` 同源授权编译与凭据隔离的 Expand/Contract 迁移屏障

所属总纲：[全局架构收敛与工程优化总纲](../2026-12-28-architecture-optimization-blueprint.md) · 配套决策：[ADR 0017](../../decisions/0017-architecture-convergence-and-runtime-simplification.md) · 关联实施切片：[S1.3](07-execution-playbook-and-rollback.md#s13)、[S4.1](07-execution-playbook-and-rollback.md#s41)

## 1. 现状诊断与根因

`speech/infrastructure` 内现有 88+ 个 PG Alembic 迁移、52 个 `*_schema.py`、10 个手写 `*_grants.py`（`admission_grants.py`、`builtin_voice_grants.py`、`coordination_grants.py`、`gateway_query_grants.py`、`generation_adoption_grants.py`、`public_job_admission_grants.py`、`qualification_admission_grants.py`、`readiness_renewal_grants.py`、`readiness_void_grants.py`、`realtime_session_grants.py`）及 `deploy/cluster/provision-roles.py` 中的十余个局部 `--*-only` 授权开关并存；同时 `packages/portable-sql/schema/logical.json` 严格承载 8 张跨库核心表。如 [Kubernetes 迁移收尾复盘](../../reviews/2026-11-29-kubernetes-migration-closeout.md) §16 所示，PG 业务表新增列后若漏跑局部授权开关或漏改手写列元组，会导致线上写入报 `42501`；此外，`scripts/dev-env/portable-sql-exceptions.json` 中仍留有 `#1095` 跟踪的 4 处 `pg_advisory_xact_lock` 基线条目。

## 2. 目标架构与契约设计

### 2.1 保持 `logical.json` 8 表跨库定义不动，建立 PG `role_grants.json` 同源编译管线

- **严守跨库与 PG 边界**：保持 `packages/portable-sql/schema/logical.json` 与 `packages/portable-sql/src/speechnexus_portable_sql/logical_schema.py` 纯净校验 8 张跨库可移植表（不混入 52 张含 `bigint`/`timestamptz`/`boolean`/`jsonb` 的 PG 表，确保 `logical_schema.py` 的 `ALLOWED_TYPES` 类型白名单守卫与 8 表逻辑 DDL 规范摘要 `schema_meta.schema_fingerprint` 不变）。
- **前置声明与过渡期一致性守卫**：在 Phase 1（[S1.2](07-execution-playbook-and-rollback.md#s12)）前置创建并校验 `backend/src/speechnexus_backend/speech/infrastructure/role_grants.json` 结构（规定 `UPDATE` 必须显式枚举列名、禁止 `"*"` 通配符），并自 `S1.2` 起在测试门禁中启用 `role_grants.json` 与 10 个 `*_grants.py` 模块的一致性对拍断言。
- **编译器闭合与 10 个遗留模块薄投影收敛**：在 Phase 4（[S4.1](07-execution-playbook-and-rollback.md#s41)）提供构建与 CI 编译守卫 `uv run python -m speechnexus_backend.speech.infrastructure.role_grant_compiler --check`，并将全部 **10 个遗留 `*_grants.py` 模块**改为从 `role_grants.json` 读取的薄投影函数（消除第二份手写授权表列字面量）：
  1. 对照 Alembic Head / 52 个 `*_schema.py` 表列清单、`logical.json` 8 表字段以及 `LIVE_JOB_STATES` 等领域状态常量做完整性闭合校验，新增非 `owner_only` 列未登记角色访问面即编译失败；
  2. 自动生成只读列常量模块 `backend/src/speechnexus_backend/speech/infrastructure/_generated_columns.py` 供仓储复用；
  3. 导出统一的 `DesiredRoleGraph`，同时供给 `BatchPrivilegeVerifier`、`speechnexus-reconcile-roles` 与 `speechnexus-verify-roles`。

### 2.2 镜像内置 CLI、参数/退出码契约与 Expand / Contract 两阶段角色收敛

将角色收敛与双向探针核心逻辑收入 `speechnexus_backend/ops/` 并注册为 `${PYTHON_IMAGE}` 内置 CLI（`deploy/cluster/provision-roles.py` 与 `deploy/cluster/app-plane/verify-roles.py` 保留为调用同一库函数的宿主机薄包装）：

- **参数与退出码规范**：`--grants-only` 表示仅对账 `carrier_memberships` 与 schema/表/列 `GRANT/REVOKE` ACL，跳过需要 `CREATEROLE` 权限的 `CREATE ROLE` / `ALTER ROLE ... PASSWORD` 语句（适配集群内最小权限角色管理员）；退出码固定为 **`0`**（已收敛或校验通过）、**`1`**（数据库错误或高敏角色越权安全阻断）、**`2`**（`--check` 只读模式下检测到权限漂移）。
- **`speechnexus-reconcile-roles --phase=expand [--grants-only]`（发布前默认阶段）**：在单事务内读取目标 schema 现存表/列 ACL 与 `pg_auth_members`；若检测到高敏隔离角色混入任何 `sn_*_mux` 或窄角色持有 `TEMP` 权限立即抛 `UnsafeRoleGraphError`（退出码 `1`）；对业务表列**仅执行增量 `grants_to_apply = desired - actual`（`GRANT`）**，对多余历史权限 `actual - desired` 输出结构化待回收清单日志但**不执行业务列 `REVOKE`**，避免因前置 `REVOKE` 触发在服旧版 Pod 报 `42501`。
- **`speechnexus-reconcile-roles --phase=contract [--grants-only]`（旧 ReplicaSet 排空归零后的收尾阶段）**：单事务执行 `grants_to_revoke = actual - desired`（`REVOKE`）回收已下线列或历史漂移宽权限，随后必跑一次 `speechnexus-verify-roles --strict` 闭环确认。
- **`speechnexus-verify-roles --strict`（基于 `SAVEPOINT` + `SET LOCAL ROLE` 的免密码集群内双向探针）**：复用角色管理连接在回滚 `SAVEPOINT` 内依次切换 `SET LOCAL ROLE <sn_role>`，实测已授权表列最小读写通过、未授权列更新与 DDL 返回 `42501` 后立即 `ROLLBACK TO SAVEPOINT`，无需在集群 Job 内挂载 23 个业务角色明文密码或宿主机 `.runtime/cluster/compose.env`。

### 2.3 凭据物理隔离的发布前迁移与增量授权编排（`deploy/cluster/app-plane/migrate-job.yaml`）

拒绝在单一容器内并置迁移 DDL owner 与角色管理凭据，按容器边界隔离 Secret：

- **Stage 1（`initContainer: migrate-ddl`）**：仅挂载 `SPEECHNEXUS_MIGRATION_DATABASE_URL`（schema owner），运行 `speechnexus-job-migrate --schema speech`，在每笔迁移事务内显式设置 `SET LOCAL lock_timeout = '3000ms'; SET LOCAL statement_timeout = '30000ms';`（仅当捕获 SQLSTATE `55P03` `lock_not_available` 时按 `1s -> 2s -> 4s` 最多退避重试 3 次，其他 DDL 异常立即失败退出）；
- **Stage 2 & 3（主容器 `reconcile-and-verify-roles`）**：仅挂载 `SPEECHNEXUS_ROLE_ADMIN_DATABASE_URL`（具备目标 schema `GRANT OPTION` 与受管角色成员管理权限、无业务数据写入职责），依次执行 `speechnexus-reconcile-roles --phase=expand --grants-only` 与 `speechnexus-verify-roles --strict`；任一步非零退出均阻断后续应用 Deployment 滚动；待新 ReplicaSet 就绪且旧 ReplicaSet 归零后，运维收尾执行 `--phase=contract --grants-only` 与 `--strict` 双向复核。

### 2.4 归零 `#1095` 4 处咨询锁并同步更新 Statement Manifest 与摘要

直接复用 `packages/portable-sql/src/speechnexus_portable_sql/keyed_lock.py` 既有的确定性键构造函数（`catalog_lock_key`、`voice_lock_key`、`binding_lock_key`，将 `speechnexus:catalog:<kind>:<object_id>` 等命名空间字符串经 `bucket_for_key` 哈希映射至 `65,536` 桶）与 `backend/src/speechnexus_backend/speech/infrastructure/catalog_keyed_lock.py`（`lock_catalog`）的 `SELECT bucket_no FROM coordination_keyed_locks WHERE bucket_no = ? FOR UPDATE` 短事务桶锁，逐一替换 `scripts/dev-env/portable-sql-exceptions.json` 中的 4 处 `advisory-lock`（同一事务内若同时已知多个目录锁键，按 `bucket_for_key` 升序加锁消除撞桶逆序死锁）：

- `ops/builtin_voice_publication.py`：`catalog_lock_key("builtin_voice_intent", key_digest)`；
- `ops/builtin_voice_source_approval.py`：对已知 `(catalog_lock_key("source_approval", source_approval_id), voice_lock_key(voice_id))` 按 `bucket_no` 升序加锁；
- `speech/infrastructure/binding_lifecycle_postgres.py`：对已知 `(binding_lock_key(command.binding_id), catalog_lock_key("idempotency", command.key_digest))` 按 `bucket_no` 升序加锁；
- `speech/infrastructure/publications_postgres.py`：对已知 `(catalog_lock_key(publication.kind, publication.object_id), catalog_lock_key("publish_intent", intent.key_digest))` 按 `bucket_no` 升序加锁；

若新增登记语句则同步更新 `packages/portable-sql/statements/manifest.json` 与 `packages/portable-sql/statements/manifest.digest`，通过 `check-statement-manifest.py` 与 `check-portable-sql.py` 单调压降豁免基线。

## 3. WS-3 验收判据与「注入即失败」反例

- **反例 1（新列漏配权限编译即失败且 `logical.json` / `manifest.digest` 守卫通过）**：在 PG `*_schema.py` 模拟新增业务列但未在 `role_grants.json` 声明访问角色（且未标 `owner_only`），`role_grant_compiler --check` 非零退出并点名表名与列名；同时 `check-logical-schema.py` 与 `check-statement-manifest.py` 校验通过。
- **反例 2（Expand 兼容旧查询、Contract 精确回收漂移与 `--check` 退出码 `2`）**：向只读角色手工多授一列 `UPDATE` 后执行 `speechnexus-reconcile-roles --phase=contract --check` 返回退出码 `2`；先跑 `--phase=expand --grants-only` 补齐新列权限且保留旧列兼容，再跑 `--phase=contract --grants-only` 自动 `REVOKE` 越权 `UPDATE`，`speechnexus-verify-roles --strict` 验证越权更新返回 `42501` 且不残留测试数据。
- **反例 3（DDL `55P03` 锁超时有界重试与安全退让）**：测试会话持有目标表共享锁不释放，启动 `migrate-job` Stage 1 在 3 次 `55P03` 退避重试后快速非零退出，不阻塞无锁表正常事务。

[← 上一分册：WS-2 组合根四平面与三 Target 镜像](02-ws2-composition-lanes-and-images.md) · [返回总纲](../2026-12-28-architecture-optimization-blueprint.md) · [查看 S1.3 / S4.1 实施规格](07-execution-playbook-and-rollback.md#s13) · [下一分册：WS-4 跨面代次投影与协调守护 →](04-ws4-cross-plane-control-and-reconciler.md)
