---
title: 架构收敛：单事务角色多路复用连接池、账本代次投影与两级 HMAC 目标子密钥、PG 同源授权编译及非权威唤醒
status: proposed
date: 2026-12-28
updated: 2026-12-29
---

# ADR 0017 架构收敛：单事务角色多路复用连接池、账本代次投影与两级 HMAC 目标子密钥、PG 同源授权编译及非权威唤醒

## 背景

在完成 Docker 向 Kubernetes 迁移（MegaCube k3s 应用/数据/引擎面 + 算力面执行网关）及双物理宿主（MacBook + MegaCube GB10）同步/异步/实时双工语音联验后，SpeechNexus 的核心分布式安全不变量（单一 PostgreSQL 协调权威、完整配方单事务准入、先落 `submit_intent` 后外发、凭真实停止证据释放预算、列级最小权限与内网内容边界）已经过真机与故障注入检验。

同时，基础设施与运维装配层暴露出四类结构性摩擦：

1. **连接池物理倍增与探针池失衡**：为实施按用例隔离的列级最小权限，`speech-api` 全特性单进程装配声明了 23 个独立 DSN、打开 17 个连接池（峰值约 76 条物理连接），并在启动期执行数百次单列权限查询，挤压多副本与双中心主备架构的连接预算。
2. **跨面三方代次漂移与控制器本地 SQLite 状态脆弱**：实例代次（`instance_generation`）同时维护在协调账本、节点控制器本地 SQLite 文件和宿主机静态端点 JSON 三处。引擎每次换代均需串联文件渲染、`config-init` 与网关重启；控制器 Pod 重建导致本地 SQLite 丢失或 `+00:00`/`Z` 时间戳格式差异易引发摘要拒签与 `quarantine`。
3. **PG 授权分散维护与滚动期收权风险**：`speech/infrastructure` 内 88+ 个 PG 迁移、52 个 schema 模块、10 个 `*_grants.py` 及 10+ 个局部 `--*-only` 授权开关分散维护；加列迁移若漏跑对应授权开关会导致线上 `42501`（`insufficient_privilege`），而若在滚动发布前直接回收旧列权限又会影响在服旧版 Pod。
4. **高频空轮询与单行配额 CAS 冲突**：`0.25s` 固定轮询在空闲期持续消耗数据库查询预算，而多通道并发准入在同一工作区 `workspace_quotas` 单行 CAS 上缺乏全入口统一的短锁探针预取与有界退避重试。

## 决定

在保留既有六项安全与正确性红线（包括 [ADR 0005](0005-complete-execution-and-data-lifecycle-contracts.md)、[ADR 0006](0006-cluster-coordination-and-storage-portability.md)、[ADR 0011](0011-distributed-deployment-and-platform-boundaries.md)、[ADR 0016](0016-database-portability-core.md)）的前提下，采取以下四项架构收敛决定：

1. **单事务封锁的会话角色多路复用（`RoleScopedPool`）与 1 次批量权限预检**：
   - 保持全部业务窄角色（`sn_*`）的列级最小授权不变，在首发 PostgreSQL 路径引入零直接表/列权限且无 `TEMP` 建临时表权限的进程载体登录角色（`sn_api_mux`、`sn_realtime_mux`、`sn_reconciler_mux`，均设为 `LOGIN NOINHERIT`）；
   - 在 `packages/portable-sql` 驱动层按读写与时间探针分离维护有界物理池（单 `speech-api` 副本固定 `api-read-mux=4`、`api-write-mux=4`、`time-probe-pool=4`，合计 `12` 条连接，全部写单元满足 [可移植数据契约](../architecture/database-portability.md) §7.1 `time_probe_pool_max_size >= write_mux_pool_max_size` 不变量；单中心常驻池按 `68 + 6N`、默认 `max_connections=200` 下单中心 `N<=4` 峰值 `86 + 6N <= 110` 及双中心双活共享单主库每中心 `N<=3` 峰值 `158 + 12N <= 194` 有界核算，双中心 `N>=4` 须先调高 `max_connections >= 158 + 12N + 16`）；
   - 底层连接以 `autocommit=True` 配合受控代理游标（`ContractCursor` / `PortableCursor(dict_row)`）与 `CHECK_BORROWED_CONNECTION`，每次借出经单次流水线执行显式 `BEGIN [READ ONLY]` 与 `set_config('role', ..., true)`、`set_config('statement_timeout', ..., true)` 并强断言生效角色与 `INTRANS` 状态，兼容 `savepoint()` / `insert_if_absent()`（拦截禁止非 `LOCAL` 会话 `SET`、会话级 `pg_advisory_lock` 及 `savepoint()` 内角色/超时切换），禁止上下文退出时隐式 `commit()`（未显式提交一律 `ROLLBACK`，提交期传输异常翻为 `CommitUnknownError`，单次 `commit()`/`rollback()` 后立即封锁句柄，异常脏连接分步复位或直接销毁）；
   - 高敏与人工审批角色（`sn_quarantine_release`、`sn_managed_runtime_budget`、`sn_operator_attestation`、`sn_builtin_source_approver`）严禁并入任何 `sn_*_mux` 载体；启动期权限预检合并为单条批量 Catalog 查询。

2. **账本 `JOIN` 代次预筛投影、两级 `HMAC-SHA256` 目标子密钥、K8s 有界无状态控制器与 `reconciler_leases` 锁后时间探针守护**：
   - `speech.runtime_instance_heads` 联合外键关联的 `speech.engine_instances` 为运行实例 `(current_generation, binding_revision_id)` 的唯一权威源；严守 `engine_credentials.py`「仅控制器/置备侧持节点根密钥 `SPEECHNEXUS_CONTROLLER_ENGINE_AUTH_ROOT_KEY`」边界，采用标准库两级 `HMAC-SHA256`：置备期按 `(host_node_id, gateway_id, pool_id, instance_id)` 派生单实例目标子密钥注入对应网关（支持可选 `{current, previous}` 双槽平滑过渡根密钥轮换），运行期由 `LedgerGenerationProjector` 经既有只读角色 `sn_gateway_query` 执行 `runtime_instance_heads JOIN engine_instances` 投影 `(current_generation, binding_revision_id)` 同源派生 `v2` 引擎令牌（`pinned_generation_override` 仅覆盖预筛投影，绝不绕过 `sn_gateway` 写角色在 `submit_intent` 屏障写事务内对 `gateway_binding_barrier` 与 `runtime_readiness_voids` 的实时校验）；
   - 在 Kubernetes 模式下，`node-controller` 仍不直写 PG 权威库，移除对本地 SQLite 的必需依赖，直接复用 `uv.lock` 已锁定且受镜像守卫允许的零编译纯 Python 轮子 `rfc8785`（统一 UTC 微秒 `Z` 时间格式）将意图摘要写入引擎 Pod 不可变 Annotations，并以每实例有界保留最近 `N=4` 代带 `app.kubernetes.io/managed-by=speechnexus-node-controller` 标签与 `speechnexus.io/settled-at-us` 已结算标记的 RFC 1123 命名（`sn-{ready-obs|stop-receipt}-<slug12>-<sha12>-g<gen>[-r<obs_seq>]`，严格 `<= 63` 字符）`immutable: true` ConfigMap 持久化观测与停止回执；目标 Pod 外部消失且无停止回执时严格 fail-closed 返回 `stop_evidence_unverified`；
   - `deploy/cluster/app-plane/workers.yaml` 中的 6 个定时 CronJob 收敛为基于单行表 `speech.reconciler_leases` 选主、分离暴露 `/livez` 与 `/readyz`、并在每笔协调写事务（`statement_timeout = 10000ms`）内按全局锁序先 `SELECT ... FOR UPDATE` 锁定 `reconciler_leases`、完成 DML 后在 `COMMIT` 前读取预取专用连接完整 [ADR 0016](0016-database-portability-core.md) §7.1 权威探针 `(CURRENT_TIMESTAMP, schema_rev, schema_fingerprint, authority_epoch)` 核验 `lease_until > t_probe` 且指纹/纪元一致的常驻双副本 `speechnexus-reconciler`（与短事务互斥桶锁 `coordination_keyed_locks` 物理分离）。

3. **PG `role_grants.json` 同源授权编译与凭据隔离的 Expand/Contract 迁移屏障**：
   - 保持 `packages/portable-sql/schema/logical.json` 纯净承载 8 张跨库核心表（不改 `ALLOWED_TYPES` 与 `schema_meta.schema_fingerprint`），独立以包内声明式 `role_grants.json` 对齐 PG 业务表列与 Alembic Head（自 `S1.2` 起强制与 10 个 `*_grants.py` 对拍一致，并在 `S4.1` 将 10 个遗留 `*_grants.py` 收敛为同源薄投影），派生仓储只读列常量 `_generated_columns.py` 与角色期望权限图 `DesiredRoleGraph`；
   - 将角色对账与基于 `SAVEPOINT` + `SET LOCAL ROLE` 的免密码双向探针封装为镜像内置 CLI（`speechnexus-reconcile-roles` / `speechnexus-verify-roles --strict`），在 K8s `migrate-job.yaml` 中按容器隔离 DDL owner 凭据（`initContainer`，带 `lock_timeout = '3000ms'` 与 SQLSTATE `55P03` 有界重试）与角色管理凭据（主容器仅跑 `--phase=expand --grants-only` 增量 `GRANT`，待旧 ReplicaSet 排空归零后再执行 `--phase=contract --grants-only` 回收废弃或漂移权限）。

4. **可丢失唤醒旁路（`WakeupBus`）与遵循 ADR 0016 的短锁退避准入**：
   - 在固定 `2.5s` 关系数据库持久保底轮询之上叠加 `speech` 平面事务 `COMMIT` 后的非权威 `WakeupBus`（首轮实现单进程 `inprocess` 与 K8s 多 Pod 跨进程边缘 `pg_notify`，保持 `execution-gateway` 与 `pg_notify` 解耦），唤醒通道丢包或断开时由持久轮询推进终态收敛；
   - 遵守 ADR 0016「不通过 `SUM` 推导实时可用量」原则：首轮采用零新表碎片的探针池容量对齐、最短行锁临界区与四个准入入口统一的已确认回滚后 `run_with_cas_backoff`。

## 明确不做边界（Non-Goals）

- 首轮不实现非 PostgreSQL 数据库的会话角色切换驱动或增量 DDL 生成器；
- 首轮不引入 Redis `WakeupBus` 后端或动态自适应自检轮询状态机、不引入二级 `workspace_quota_grants` 预借表、不引入跨面多 `kid` 在线双密钥协议状态机；
- 不向执行网关下放节点根密钥 `SPEECHNEXUS_CONTROLLER_ENGINE_AUTH_ROOT_KEY`，不向零依赖的 `packages/portable-sql` 引入任何第三方依赖，也不在 `deploy/images/python.Dockerfile` 中增设第 4 个纯迁移 Target 或重复构建已有独立 `deploy/images/node-controller.Dockerfile` 的控制器镜像。

## 替代方案

| 方案 | 结论 | 原因 |
| --- | --- | --- |
| 将 23 个窄角色合并为单一宽权限账号，或仅靠外部 PgBouncer 分池 | 拒绝 | 宽账号破坏列级最小权限；PgBouncer 按 `(user, db)` 分池仍需维护 23 组后端连接池 |
| 在 `RoleScopedPool` 退出时隐式自动 `commit()` 或在 `autocommit=False` 连接上手工发 `BEGIN` | 拒绝 | 隐式提交违背 ADR 0016 显式事务语义并掩盖 `commit_unknown`；`autocommit=False` 下手工 `BEGIN` 与 `psycopg3` 状态机冲突 |
| 向网关下放节点级根密钥、向 `runtime_instance_heads` 冗余复制绑定列，或在锁前读取选主时间探针 | 拒绝 | 节点宽域密钥扩大爆炸半径；`JOIN engine_instances` 已零冗余覆盖绑定列；锁前读探针违背 ADR 0016 §7.1 并存在锁等待越期双写窗口 |
| 在发版前 `migrate-job` 单容器并置三类凭据并同步执行 `REVOKE` | 拒绝 | 违背凭据最小权限分离，且在服旧版 Pod 访问待下线列会立即触发 `42501` |
| 把 52 张 PG 表写入 `logical.json`、手写 UTF-16 JCS 排序器或无界创建每代 K8s ConfigMap | 拒绝 | 改动 `logical.json` 破坏跨库 `schema_fingerprint`；`uv.lock` 已锁定零编译 `rfc8785`；无界 ConfigMap 膨胀 Kubernetes `etcd` |

## 影响

- **正面收益**：单 `speech-api` 副本常驻连接上限从约 76 条压至 `12` 条（单中心常驻 `68 + 6N`、双中心双活共享单主库峰值 `158 + 12N` 有界可控）；引擎换代无需重跑 `config-init` 或重启网关且保持单实例密钥隔离；控制器 Pod 支持无本地磁盘依赖的重建恢复且 `etcd` 已结算回执对象有界（`<= 4`、名称 `<= 63` 字符）；收敛加列漏授权与滚动期提前收权两类 `42501` 风险；空闲数据库轮询开销下降 `>= 85%`。
- **迁移与回退路径**：按 `1+7` 文档群分四阶段 14 个独立 PR 切片推进（总纲见[全局架构收敛与工程优化总纲](../plans/2026-12-28-architecture-optimization-blueprint.md)，逐切片规格与风险回退矩阵见[分册 07：14 个独立 PR 实施与回退手册](../plans/2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md)）；保留 `SPEECHNEXUS_DB_POOL_MODE=dedicated`、`pinned_generation_override`、`SPEECHNEXUS_WAKEUP_BACKEND=none`、`SPEECHNEXUS_EMIT_OBJECT_VERSION_ID=false`、`SPEECHNEXUS_ASR_CHUNKING_STRATEGY=vad_sequential_v0` 与 `all-in-one` 镜像 target 等独立回退路径。

## 验收条件

本 ADR 从 `proposed` 转为 `accepted` 须逐项具备以下实测证据：

1. `RoleScopedPool` 通过 `autocommit=True` 1-RTT 流水线（含生效角色与 `INTRANS` 返回值强校验）、`dict_row`/`savepoint` 受控游标兼容、未显式提交自动回滚、提交后二次执行封锁、异常分步净化/销毁及单次批量预检越权/`TEMP` 注入测试，且全部写单元满足 `time_probe_pool_max_size >= write_mux_pool_max_size`。
2. 隔离集群实测网关仅持实例 `target_key` 经 `runtime_instance_heads JOIN engine_instances` 免重启接管新代次、拦截旧代次；删除重建 `node-controller` Pod 后现役引擎观测与停止结算通过且单实例已结算 RFC 1123（`<= 63` 字符、带 `managed-by` 标签校验）ConfigMap 数量 `<= 4`；`reconciler_leases` `FOR UPDATE` + 提交前完整 §7.1 探针校验成功拦截锁等待失租旧主提交。
3. `role_grant_compiler --check`、`check-logical-schema.py`、`check-statement-manifest.py`、容器内 `speechnexus-reconcile-roles --phase={expand,contract} --grants-only` 与 `speechnexus-verify-roles --strict` 在滚动兼容与越权回收正反注入下均通过验证。
4. `WakeupBus` 全丢包注入下全部同步/异步/SSE 用例在 `<= 2.5s` 保底轮询间隔内收敛通过；目标测试环境（`max_attempts=16`）下 16 并发同工作区准入 `0` 路 `version_conflict` `503` 且 24 并发超额请求严格零超发。
