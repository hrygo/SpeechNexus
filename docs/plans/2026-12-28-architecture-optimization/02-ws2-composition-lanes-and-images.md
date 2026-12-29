---
title: "分册 02（WS-2）：组合根四平面归位、通道化网关目录与三 Target 镜像裁剪"
status: active
version: "3.0.0"
date: 2026-12-28
updated: 2026-12-29
parent: "../2026-12-28-architecture-optimization-blueprint.md"
slices: "S3.1, S3.2, S3.3"
---

# 分册 02（WS-2）：组合根四平面归位、通道化网关目录与三 Target 镜像裁剪

所属总纲：[全局架构收敛与工程优化总纲](../2026-12-28-architecture-optimization-blueprint.md) · 配套决策：[ADR 0017](../../decisions/0017-architecture-convergence-and-runtime-simplification.md) · 关联实施切片：[S3.1](07-execution-playbook-and-rollback.md#s31)、[S3.2](07-execution-playbook-and-rollback.md#s32)、[S3.3](07-execution-playbook-and-rollback.md#s33)

## 1. 现状诊断与根因

`backend/src/speechnexus_backend/` 顶层当前扁平放置了 **70 个 `.py` 模块**（含包根 `__init__.py`、`main.py` 及 **68 个** ASGI 装配工厂、后台 Worker、离线运维 CLI 与资源装配器，`backend/pyproject.toml` 注册了 **28 个 `[project.scripts]`**），`main.py` 固定指向 `transcription_runtime:create_app_from_env`，缺乏子包级 `import-linter` 物理边界；因单网关配置字段互斥，双机环境需部署两套 API Deployment，且实时 WebSocket 处理尚未拆为独立进程；`workbench/runtime.py`（配 `workbench/runtime_settings.py`）在 HTTP 进程生命周期内托管 4 个后台循环，其中 `workbench.export_jobs`（主键 `id`）仅认领 `queued` 任务，缺乏租约超期接管、最大尝试次数上限与全终态临时对象清理；`deploy/images/python.Dockerfile` 执行全包 `--all-packages --all-extras` 安装，使纯控制面容器携带 `av`（FFmpeg）与 `cpu-vad`（ONNX Runtime）。

## 2. 目标架构与契约设计

### 2.1 `backend` 顶层 70 个模块四平面无歧义归位

保持 `backend/src/speechnexus_backend/__init__.py` 与 `backend/src/speechnexus_backend/main.py`（共 **2 个**文件）留在包顶层作为唯一薄分发器（按 `SPEECHNEXUS_PROCESS_ROLE` 延迟导入 `composition/` 或既有 `workbench/runtime.py`，不新建冗余 `workbench_api.py`）。Phase 1–3 新增的 6 个模块自创建起直接落入对应目标子包（消除先建顶层再搬迁的二次变更）；现存 **68 个**扁平顶层 `.py` 模块在 `S3.3` 按下表 100% 穷举归位（`4 + 11 + 30 + 23 = 68`），并同步更新 `backend/pyproject.toml` 全部 `[project.scripts]`、`scripts/dev-env/portable-sql-exceptions.json` 路径键及 `tests/**`、`scripts/dev-env/{check-route-conformance,provision-job-roles}.py` 中的顶层导入（`deploy/` 目录经核验无 `python -m speechnexus_backend.<top>` 硬编码）：

| 目标子包 | 迁入的现存顶层模块（共 68 个）与本轮直接新建模块（共 6 个） | `import-linter` 新增边界规则 |
| --- | --- | --- |
| `speechnexus_backend/composition/` | **现存 4 个（ASGI 顶层应用工厂）**：`app.py`、`speech_runtime.py`、`transcription_runtime.py`、`realtime_session_runtime.py`；**S3.1 新建 1 个**：`realtime_gateway.py`（Workbench 继续使用 `speechnexus_backend/workbench/runtime.py`） | `composition` 内各入口互不导入；`domain` / `application` / `infrastructure` / `runtimes` / `workers` / `ops` 严禁反向导入 `composition` |
| `speechnexus_backend/workers/` | **现存 11 个（常驻后台循环入口）**：`admission_watch_worker.py`、`artifact_retention_worker.py`、`asr_settlement_worker.py`、`asset_worker.py`、`binding_disable_worker.py`、`job_cancellation_worker.py`、`job_dispatch_worker.py`、`lease_reconciler.py`、`runtime_delivery_worker.py`、`tts_settlement_worker.py`、`voice_evidence_worker.py`；**S2.4 / S3.2 新建 2 个**：`reconciler_worker.py`、`workbench_worker.py` | 仅依赖 `runtimes` 与 `application` / `infrastructure`，禁止导入 FastAPI HTTP 路由或 `ops` |
| `speechnexus_backend/ops/` | **现存 30 个（离线运维 CLI、资格探针与恢复工具）**：`approve_builtin_voice_source.py`、`attest_builtin_voice.py`、`backfill_binding_evidence.py`、`builtin_voice_publication.py`、`builtin_voice_revocation.py`、`builtin_voice_source_approval.py`、`completed_release_cli.py`、`controller_head.py`、`engine_readiness.py`、`engine_registration.py`、`generation_adoption.py`、`managed_runtime_intent.py`、`managed_runtime_observation.py`、`managed_runtime_renewal.py`、`operator_attested_qualification.py`、`publish_binding.py`、`publish_builtin_voice.py`、`qualification_probe_approval.py`、`qualification_probe_artifacts.py`、`qualification_probe_authorizer.py`、`qualification_probe_execution.py`、`qualification_provenance.py`、`quarantine_release_cli.py`、`record_voice_capability_evidence.py`、`recover_tts.py`、`restore_storage.py`、`restore_support.py`、`revoke_builtin_voice.py`、`run_builtin_voice_qualification.py`、`runtime_check.py`；**S1.3 新建 2 个**：`role_reconcile_cli.py`、`role_verify_cli.py` | 离线/一次性 CLI 层，常驻 `composition` 与 `workers` 禁止导入 `ops`（`runtime_check` 共享巡检纯判据下沉至 `speech/application/runtime_invariants.py`） |
| `speechnexus_backend/runtimes/` | **现存 23 个（6 个基础配置/预检模块 + 17 个单域资源装配器 `*_runtime.py`）**：`settings.py`、`environment.py`、`json_logging.py`、`pool_diagnostics.py`、`startup_privileges.py`、`realtime_cleanup_privileges.py` 及 `admission_watch_runtime.py`、`artifact_retention_runtime.py`、`artifact_runtime.py`、`asset_runtime.py`、`audit_reader_runtime.py`、`binding_list_runtime.py`、`binding_runtime.py`、`job_cancellation_runtime.py`、`job_dispatch_runtime.py`、`job_runtime.py`、`model_catalog_runtime.py`、`model_instance_runtime.py`、`profile_runtime.py`、`pronunciation_runtime.py`、`quarantine_release_runtime.py`、`resource_pool_runtime.py`、`workspace_writer_runtime.py`；**S1.2 新建 1 个**：`batch_privilege_verifier.py` | 仅管理基础设施资源池与适配器装配生命周期，不含 HTTP 路由或业务规则分支 |

### 2.2 `GatewayLaneCatalog` 与 `realtime-gateway` 独立代理路由契约

- **多通道网关目录与明文边界守卫**：支持通过 `SPEECHNEXUS_GATEWAY_LANE_CATALOG_FILE` 声明 `asr_file`、`tts_file`（含 `shared_realtime_slot: true`）、`realtime_stream` 多通道网关映射；所有通道 `origin` 在构造期逐一经 `speech/domain/gateway_origin.py` 校验（非 loopback 明文 HTTP 必须逐字列入 `SPEECHNEXUS_EXECUTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN`，同步接入 `tests/ci/test_gateway_origin_coverage.py` 与 `tests/ci/test_render_config_topologies.py`）。
- **反向代理精确路径分流与连接池边界表**（覆盖 `deploy/web/nginx.conf`、`deploy/cluster/app-plane/workbench-nginx.conf.template`、`deploy/cluster/app-plane/render-web-upstreams.py` 与本地代理）：

| 公开路径与 Nginx `location` 规则 | 目标部署单元（K8s `Service:8000`） | 代理协议与超时约束 | 数据库载体角色与持连接约束 |
| --- | --- | --- | --- |
| `location /v1/`（含 `POST /v1/realtime/sessions` 及全部 `/v1/*` REST / SSE） | `speech-api`（`Service/api`） | 标准 HTTP/1.1 JSON / SSE，常规请求超时 | `sn_api_mux` 读写复用池（`4+4+4=12`），短事务即用即还 |
| `location = /v1/realtime`（精确匹配 WebSocket `Upgrade`） | `realtime-gateway`（`Service/realtime-gateway`） | `proxy_http_version 1.1; Upgrade: websocket`，空闲超时与 `terminationGracePeriodSeconds` 排空对齐 | `sn_realtime_mux` 复用池（`2+2+2=6`，仅含 `sn_realtime_session` 等实时窄角色）；**握手核验与边界区间落盘短事务完成后立即释放 DB 连接**，PCM 持流期零 DB 连接占用 |

### 2.3 `speechnexus-workbench-worker` 独立化与 `workbench.export_jobs` 按尝试隔离桶租约

- **配置开关与启动恢复屏障**：在 `backend/src/speechnexus_backend/workbench/runtime_settings.py`（`env_prefix="SPEECHNEXUS_WORKBENCH_"`）新增 `WorkbenchSettings.embedded_workers: bool = False`（对应环境变量 `SPEECHNEXUS_WORKBENCH_EMBEDDED_WORKERS`）；独立 `speechnexus-workbench-worker`（`workers/workbench_worker.py`）启动时必须先以 `cleanup_database_url` 调用 `backend/src/speechnexus_backend/workbench/application/recovery.py` 的 `WorkbenchRecovery.run()` 完成删除账本重放屏障，失败即非零退出。
- **红线 III 授权隔离与租约列扩展**：对齐 `backend/src/speechnexus_backend/workbench/infrastructure/exports_schema.py` 既有 PG 原生类型与主键 `id text`（含既有检查约束 `CHECK ((status = 'failed') = (error IS NOT NULL))`），受控迁移新增不可变分桶列 `bucket_no integer NOT NULL`（存量行按主键 `id` 的 SHA-256 前 8 字节对 `65536` 取模确定性回填）与 4 个可变租约列 `claim_owner_id text`、`claim_version bigint NOT NULL DEFAULT 0`、`claim_until timestamptz`（租约 TTL `300s`，心跳续租间隔 `60s`）、`attempt_no integer NOT NULL DEFAULT 0`。严守红线 III（`workbench` 与 `speech` 授权表物理分离，不混入 `speech/infrastructure/role_grants.json`），**同步将 4 个可变租约列纳入 `exports_schema.py` 的 `UPDATABLE_COLUMNS` / `grant_exports_runtime_sql` 及 `workbench/runtime.py` 的 `_UPDATE_COLUMNS["export_jobs"]` 启动权限对账表**。
- **桶互斥认领、毒丸上限与全终态暂存清理规则**：`export_worker.py` 认领或超期接管候选行前，先在单事务内按候选行的 `bucket_no` 锁定 `workbench.keyed_locks`（`SELECT bucket_no FROM workbench.keyed_locks WHERE bucket_no = ? FOR UPDATE`，复用 `keyed_lock.py` 的 `KEYED_LOCK_TABLE` 模板）再二次核验行状态；对 `status = 'queued'` 或 `status = 'running' AND claim_until <= ?` 的任务，若 `attempt_no >= 3`（`max_attempts = 3`），接管事务**不再重跑导出，直接原子更新 `status = 'failed'` 并写入非空结构化 `error` JSON（`{"code": "export_lease_attempts_exhausted", "attempt_no": attempt_no}`，严格满足 `exports_schema.py` 非空 `error` 约束）**；若 `attempt_no < 3`，Worker 原子递增 `claim_version` 与 `attempt_no` 并写入按尝试隔离的临时对象路径 **`staging/exports/<id>/attempt-<attempt_no>`**，完成发布通过 `WHERE id = ? AND status = 'running' AND claim_version = ? AND attempt_no = ?` CAS 提交（若 CAS 返回 `rowcount == 0`，滞后旧 Worker 立即自删其当前 `attempt-<n>` 暂存前缀）；对 `status = 'cancelling' AND claim_until <= ?` 的超期取消任务直接收敛为 `'cancelled'`；**`export_worker.py` 在全部 4 类终态（`succeeded`、`failed`、`cancelled`、`expired`）流转成功后均异步删除 `staging/exports/<id>/attempt-*` 前缀，并在 `deploy/cluster/app-plane/minio-init.yaml` 为 `staging/exports/` 配置 `72h` 对象生命周期过期兜底规则**，阻止滞后旧 Worker 覆盖终态或因进程崩溃残留孤儿对象。

### 2.4 三 Target `python.Dockerfile` 裁剪（复用既有独立 `node-controller.Dockerfile`）

保留 `deploy/images/node-controller.Dockerfile`（及 `deploy/images/verify-node-controller-image.py`）作为节点控制器唯一镜像源，在 `backend/pyproject.toml` 将 `av>=19,<20` 移入可选依赖组 `media = ["av>=19,<20"]`，并将 `deploy/images/python.Dockerfile` 拆分为 3 个职责 Target（保留 `all-in-one` 兼容 target 供构建回切）：

- `runtime-control`：`uv sync --frozen --no-install-workspace --no-dev --no-editable --package speechnexus-backend --extra migrations --package speechnexus-contracts --package speechnexus-portable-sql`（**显式保留 `--extra migrations`** 确保纯 Python `alembic` 在迁移 Job 中可用，同时运行期由 `postgres_pool.py` 的 `require_non_owner_runtime_role` 强制零 DDL 权限）；
- `runtime-workbench-media`：在控制面基础上加装 `--extra media --package speechnexus-media`；
- `runtime-gateway`：安装 `--package speechnexus-execution-gateway --package speechnexus-contracts --package speechnexus-portable-sql --package speechnexus-media` 及 hash 锁定的 `deploy/engines/cpu-vad/requirements.txt`。

## 3. WS-2 验收判据与「注入即失败」反例

- **反例 1（导出 GC 脑裂、毒丸 `max_attempts=3` 上限与全终态暂存清理）**：Worker A 经 `workbench.keyed_locks(bucket_no)` 认领导出任务（`id='exp-1'`, `attempt_no=1`）后暂停越过 `claim_until`，Worker B 接管（`attempt_no=2`）写入独立 staging 路径并提交成功后，恢复的 Worker A 执行完成更新被 `(id, status, claim_version, attempt_no)` CAS（`rowcount == 0`）拒绝且 `attempt-1`/`attempt-2` 临时目录均被清理；连续 3 次租约超期的毒丸任务在第 4 次扫描时直接转为 `status='failed'` 且 `error` 非空；`status='cancelling'` 超期任务被接管后直接收敛为 `'cancelled'`。
- **反例 2（裁剪镜像依赖隔离与迁移可用性）**：在 `runtime-control` 容器内执行 `import av` 抛 `ModuleNotFoundError`，而执行 `speechnexus-job-migrate --help`、`speechnexus-reconcile-roles --help` 及全部已注册 CLI `--help` 均以退出码 `0` 通过。
- **反例 3（控制面滚动不中断实时流）**：在受控切流窗口内执行 `kubectl rollout restart deployment/speech-api`，经 `location = /v1/realtime` 连接到独立 `realtime-gateway` 的在途双工 WebSocket 会话保持连续收发。

[← 上一分册：WS-1 连接池与权限预检](01-ws1-db-pool-and-privilege-preflight.md) · [返回总纲](../2026-12-28-architecture-optimization-blueprint.md) · [查看 S3.1–S3.3 实施规格](07-execution-playbook-and-rollback.md#s31) · [下一分册：WS-3 Schema 授权同源与迁移屏障 →](03-ws3-schema-grants-and-migrations.md)
