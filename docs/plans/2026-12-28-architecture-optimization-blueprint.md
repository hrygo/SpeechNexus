---
title: "SpeechNexus 全局架构收敛与工程优化总纲（1+7 文档群主入口）"
status: active
version: "3.0.0"
date: 2026-12-28
updated: 2026-12-29
scope: "packages/portable-sql, backend, execution-gateway, node-controller, deploy, web, contracts, packages/media"
---

# SpeechNexus 全局架构收敛与工程优化总纲（1+7 文档群主入口）

本文是 SpeechNexus 完成首轮 Kubernetes 化与双物理宿主（MacBook + MegaCube GB10）核心语音链路联验后的**下一阶段架构收敛总纲与 `1+7` 文档群主入口**。本文不替代 [PRD](../prd.md) 的产品范围定义，也不改写已冻结的公共契约语义，而是针对全仓演进中暴露出的**连接池碎片化、组合根职责耦合、双轨 Schema/授权脱节、跨面代次同步脆弱、高频数据库空轮询及前端手写状态机膨胀**六项结构性问题，确立统一的架构红线、全局目标拓扑与总控 `#336` MECE 排期真源，并将详细设计规格与 14 个独立 PR 实施手册按单一职责拆解为 7 份正交分册。

## 1. `1+7` 文档群导航矩阵（Document Cluster Map）

遵循 [AGENTS.md](../../AGENTS.md)「不变量只有一个定义点，主文档给出职责与入口，分册维护详细契约」原则，本文档群由 **1 份全局总纲（本文）+ 6 份专题架构设计分册（WS-1 至 WS-6）+ 1 份 14 刀 PR 实施与回退手册**组成：

| 文档角色与编号 | 文档入口 | 单一职责与权威定义范围 | 关联 PR 切片 | 适用读者 / 触发任务 |
| --- | --- | --- | --- | --- |
| **总纲（1）** | **本文**（`2026-12-28-architecture-optimization-blueprint.md`） | 五大工程方针、六条架构红线、核心术语速查、全局目标拓扑、14 切片 MECE Epic 唯一归属真源、备选方案取舍与全局 DoD | `S1.1`–`S4.4` 全局 | 项目统筹、架构评审、跨模块边界核对 |
| **分册 01（WS-1）** | [单事务角色多路复用连接池与批量权限预检](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md) | `PsycopgRoleScopedPool` 五大不变量、受控代理游标、单中心（`68+6N`）/双中心（`158+12N`）连接预算、`BatchPrivilegeVerifier` 与前置 `role_grants.json` 结构 | [S1.1](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s11)、[S1.2](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s12) | `packages/portable-sql` 与 `speech-api` 连接池/启动预检改造 |
| **分册 02（WS-2）** | [组合根四平面归位、通道化网关目录与三 Target 镜像裁剪](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md) | `backend` 顶层 70 模块四平面穷举归位、`GatewayLaneCatalog`、`realtime-gateway` 物理剥离、`workbench.export_jobs` 桶锁租约与 3 Target `python.Dockerfile` | [S3.1](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s31)、[S3.2](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s32)、[S3.3](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s33) | 服务拆分、Nginx 路由、Workbench 导出恢复、目录重构与镜像构建 |
| **分册 03（WS-3）** | [PG `role_grants.json` 同源授权编译与 Expand/Contract 迁移屏障](2026-12-28-architecture-optimization/03-ws3-schema-grants-and-migrations.md) | 跨库 `logical.json` 8 表纯净边界、10 个 `*_grants.py` 薄投影收敛、`_generated_columns.py`、容器凭据隔离 `migrate-job` 与 `#1095` 4 处咨询锁归零 | [S1.3](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s13)、[S4.1](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s41) | PG DDL 迁移、角色列级 `GRANT/REVOKE` 对账与可移植桶锁收敛 |
| **分册 04（WS-4）** | [网关动态代次投影、两级 `HMAC` 子密钥、K8s 有界回执与 `reconciler_leases` 守护](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md) | `LedgerGenerationProjector`（`JOIN engine_instances`）、两级 `HMAC-SHA256` 测试向量、K8s `<=63` 字符 ConfigMap 回执、双运行时镜像成对核验与双副本 `speechnexus-reconciler` | [S2.1](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s21)、[S2.2](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s22)、[S2.3](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s23)、[S2.4](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s24) | 执行网关、节点控制器、双运行时镜像门禁与后台协调守护开发 |
| **分册 05（WS-5）** | [可丢失唤醒总线、短锁 CAS 退避准入与版本化媒体管线](2026-12-28-architecture-optimization/05-ws5-wakeup-admission-and-media.md) | `WakeupBus`（`inprocess` / K8s `pg_notify`）、配额短锁 + `run_with_cas_backoff`、`object_version_id` 6/7 键演进、`1.5s` LCS 交叠合并与 8 说话人连续性状态机 | [S4.2](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s42)、[S4.3](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s43) | 任务派发唤醒、高并发配额准入、S3 对象版本冻结与 `packages/media` |
| **分册 06（WS-6）** | [前端 TanStack Query 底座、实时音频隔离与校验器按需分包](2026-12-28-architecture-optimization/06-ws6-frontend-query-and-contracts.md) | `web/shared` TanStack Query（`5.66.0`）、`useDurableEventStream` 单调水位、`useCasMutation`、两大千行模块拆分、`AudioWorklet` 隔离与 Ajv 动态懒加载 | [S4.4](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s44) | `web/shared`、`web/workbench`、`web/admin` 与 `packages/contracts` 前端改造 |
| **分册 07（实施手册）** | [14 个独立 PR 实施手册、全专题风险回退矩阵与全局完成判据](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md) | 全专题风险与独立回退开关总表、四阶段排期依赖、`S1.1`–`S4.4` 逐切片精确文件白名单（`[Create]`/`[Modify]`/`[Delete]`）、验收断言与验证命令 | `S1.1`–`S4.4` 逐刀执行 | 按切片建卡、派工、编码、CR 写边界核对、门禁自检与线上回退 |

## 2. 指导方针、既有文档联动关系、红线与范围边界

### 2.1 与既有核心文档的职责分工及联动拓扑

| 联动文档 | 既有职责定位 | 本文档群对其的承接、收敛与演进动作 |
| --- | --- | --- |
| [AGENTS.md](../../AGENTS.md) | 跨模块边界、十条判据纪律与七条工程卫生 | 落实「不变量单点定义」「断言注入即失败」「启动校验给独立恢复出口」「授权面随迁移同批发布」四项工程约束 |
| [PRD](../prd.md) 与 [需求交付矩阵](delivery-tracking.md) | 总控 `#336` 下十个 MECE Epic（`#337`–`#346`）及 66 项稳定需求 | 全部 **14 个实施切片（S1.1–S4.4）** 逐一映射至唯一主 Epic 与唯一主需求代号，数据源对齐 [delivery-issues.json](delivery-issues.json) |
| [整体技术方案](../architecture/technical-blueprint.md) | 系统分层、内部协议、执行配方、可移植事务与 Web/观测基线 | 兑现规划中的 `TanStack Query` 服务端状态缓存、版本化 VAD 交叠合并、对象版本冻结输入与 Prometheus 协调指标 |
| [部署单元与平台规划](../architecture/deployment-units.md) | 独立服务角色、平台隔离边界与同构开发约束（[ADR 0011](../decisions/0011-distributed-deployment-and-platform-boundaries.md)、[ADR 0014](../decisions/0014-development-environment-isomorphism.md)） | 收敛多套 API Deployment，剥离独立 `realtime-gateway` 与 `speechnexus-workbench-worker`，将 `python.Dockerfile` 按职责拆为 3 个裁剪 Target 并复用独立 `node-controller.Dockerfile`（详见 [分册 02](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md)） |
| [可移植数据契约](../architecture/database-portability.md) | [ADR 0016](../decisions/0016-database-portability-core.md) 共同 SQL 子集、逻辑 Schema、桶租约与持久 grant / 本地 credit | 将单事务角色复用池封装在 `packages/portable-sql` 驱动层；保持 `logical.json` 8 表跨库定义纯净，由 PG `role_grants.json` 同源派生列元组与列级授权；遵守探针池容量不变量与「禁用 `SUM` 实时余量推导」（详见 [分册 01](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md)、[分册 03](2026-12-28-architecture-optimization/03-ws3-schema-grants-and-migrations.md)、[分册 05](2026-12-28-architecture-optimization/05-ws5-wakeup-admission-and-media.md)） |
| [双中心生产架构优化方案](2026-11-21-architecture-optimization.md) | 单主异步备库、跨中心连接预算、单一写端点切换与 RPO 大于 0 的全量对账 | 将单 `speech-api` 副本连接上限收敛至 `12` 条（单中心常驻池按 `68 + 6N`、双中心双活共享单主库峰值按 `158 + 12N` 有界核算）；以有界 K8s 节点回执配合灾备切换后的强制重观测 |
| [双机下一迭代规划](2026-11-21-dual-host-next-iteration.md) 与 [集群部署手册](../../deploy/cluster/README.md) | MacBook + MegaCube 双宿主集群拓扑与现场联验（共享单槽 Vivian TTS、双槽 0.6B 实时 ASR、CPU 文件 ASR） | 吸收双机联验暴露的配额 CAS 冲突、双 API 互斥、SQLite `+00:00`/`Z` 摘要错配、镜像双口径摘要与换代重启开销 |
| [Kubernetes 迁移收尾复盘](../reviews/2026-11-29-kubernetes-migration-closeout.md) | 双代次漂移 31 小时（`#1282`）、列级授权漏跑 `42501`（PostgreSQL `insufficient_privilege`）、拓扑渲染盲区 | 用网关动态账本代次投影、Expand/Contract 分阶段迁移授权屏障与 CI 拓扑渲染测试收敛同类配置漂移与权限失配风险 |
| [拟议架构决策 ADR 0017](../decisions/0017-architecture-convergence-and-runtime-simplification.md) | 本方案配套的架构决策记录 | 冻结单事务会话角色复用池、账本单点代次投影、两级 `HMAC-SHA256` 目标子密钥、PG 同源授权编译与非权威唤醒旁路的正式边界 |

### 2.2 下一阶段五大工程指导方针

1. **权限不放大、基础设施复杂度下沉**：不得通过合并高权限账号、向网关下放节点根密钥、放宽停止证据校验或在领域层引入数据库品牌分支来换取开发便利；保持全部 `sn_*` 窄角色列级最小授权与 fail-closed 语义不变，将连接复用与批量预检下沉至 `packages/portable-sql` 与受控部署工具链。
2. **单一定义源取代手工多处同步**：数据库角色 `GRANT/REVOKE` 期望图、仓储 `INSERT/UPDATE` 列元组、网关活跃实例代次及跨容器运行时镜像摘要只保留唯一声明源，由构建期编译器或运行时只读投影派生并接入 CI 门禁。
3. **控制面去本地状态、媒体流物理隔离**：HTTP 控制面（`speech-api`、`workbench-api`、K8s 模式 `node-controller`）不在进程内存或容器本地 SQLite 文件中保存不可重建的协调状态，不在同一进程内并置后台轮询协程或长连接 WebSocket PCM 流。
4. **权威账本定终态、旁路信号加速发现**：任务派发、同步等待与 SSE 推送以关系数据库持久记录为唯一完成依据；低延迟唤醒通过事务提交后的可丢失 `WakeupBus` 实现，当唤醒通道丢包或断开时不影响持久化状态收敛（仅任务发现与事件通知轮询间隔回退至 `<= 2.5s` 持久轮询周期，不含推理执行耗时）。
5. **独立 PR 切片、反例先行与有界回退**：每个切片由单一 PR 完整交付且合入后保持仓库可构建、可测试；新增守卫与核心逻辑附带故障或越权注入失败测试，并提供明确的配置开关、镜像回切或提交级回退路径。

### 2.3 不可触碰的六条架构红线（Hard Invariants）

- **红线 I（单事务完整准入）**：工作区配额（`workspace_quotas`）、宿主机父物理内存（`host_nodes`）、全部阶段实例槽位（`engine_instances`）、租约与 `coordination_jobs` 必须在同一关系数据库事务内按固定锁序原子提交，不得拆为跨服务补偿或通过 `SUM` 聚合估算实时可用量。
- **红线 II（先落意图后外发与可信停止释放）**：执行网关必须先持久化 `submit_intent` 并通过入口独占锁与池 fencing 校验后才可外发引擎；取消或客户端断连不释放容量，仅凭 `EngineTerminalResponse`、`not_dispatched` 零外发自证或带审计的 `operator_verified_instance_terminated` 归还预算。
- **红线 III（单向分层依赖）**：`interfaces | infrastructure -> application -> domain`；`domain` 不导入 FastAPI、Pydantic Settings、`speechnexus_contracts` 或存储 SDK；`workbench` 只经公开语音协议消费底座，不共写 `speech` schema（授权定义亦与 `speech/infrastructure/role_grants.json` 物理隔离）。
- **红线 IV（机器契约冻结先行）**：任何公开或内部 HTTP / WebSocket 协议改动必须先按 [契约目录规则](../../contracts/AGENTS.md) 修改 `contracts/` 并重生成 `packages/contracts`，通过 `make contracts-check` 与 `scripts/dev-env/check-openai-contract-compat.py`。
- **红线 V（内网内容边界与独立沙箱解码）**：音频、转写、书稿、声音特征与内网 LLM 请求不得离开部署网络，前端不加载外部资源；上传音频解码继续由无 `CAP_SYS_ADMIN`、只读根、无出站网络的独立 `asset-inspector` 部署单元执行。
- **红线 VI（删除预检与启动恢复屏障）**：内容删除须经版本/摘要固定的预检与持久删除账本，不删除计量、租约和 fencing 证据；进程启动或灾备恢复必须在重放完成删除账本后才开放内容查询与后台任务消费。

### 2.4 核心术语、权威表与隔离角色速查表

| 术语 / 表 / 角色标识 | 项目内精确定义与运行边界 |
| --- | --- |
| `Vivian` / `shared_realtime_slot` | 双机现役 `Qwen3-TTS-12Hz-1.7B-CustomVoice` 实例（`5840 MiB / 400m`）；同步文件 WAV 与实时流式 PCM 共享该单并发槽位及 `tts_slot_waiters` 队列 |
| `submit_intent` 与三类可信停止证据 | `submit_intent` 为网关调用引擎前在 PG 持久化的唯一执行提交记录；仅 `EngineTerminalResponse`（引擎返回明确终态）、`not_dispatched`（屏障自证从未向引擎外发请求）与 `operator_verified_instance_terminated`（运维核实原容器/Pod 已终止并签发审计回执）可释放配额与物理预算 |
| `quarantine`（容量隔离态）与池 `fencing` | 停止结果未知（`stop_evidence_unverified`）时账本将实例占用的配额与物理预算冻结为 `quarantine`；池级围栏（`resource_pools.fencing_token` 与 `gateway_fencing_barriers`）以单调递增令牌阻断旧调度器或旧入口的滞后提交 |
| `runtime_instance_heads` / `engine_instances` / `runtime_readiness_voids` | `speech.runtime_instance_heads` 记录 `(instance_id, current_generation, generation_high_water, current_prepare_intent_id, current_stop_intent_id, version)` 并外键引用 `speech.engine_instances(instance_id, instance_generation)`（其中 `binding_revision_id` 存于 `engine_instances`，表示已发布模型绑定配置的不可变修订标识，独立于容器运行代次 `instance_generation`）；`runtime_readiness_voids` 记录被撤销或失联作废的实例代次 |
| `gateway_binding_barrier` | 网关与后端共享的绑定禁用栅栏机制：在停用模型绑定前通过 `coordination_keyed_locks` 与栅栏表封锁新 `submit_intent`，阻止迟到请求落入已停用绑定 |
| `coordination_keyed_locks` vs `reconciler_leases` | 前者（`packages/portable-sql/src/speechnexus_portable_sql/keyed_lock.py`）仅含 `(bucket_no, version)` 65,536 桶，专用于**单事务 `SELECT ... FOR UPDATE` 行锁互斥**（替代 `#1095` 咨询锁）；后者为 `S2.4` 新增的单行持久选主租约表 `(lease_key, owner_id, lease_until, fencing_token, version)` |
| `workspace_quotas` 列名双层映射 | 现役 PG `speech.workspace_quotas` 表列为 `(workspace_id, max_attempts, held_attempts, quarantined_attempts, policy_revision, version)`；`packages/portable-sql/schema/logical.json` 跨库多计量表列为 `(workspace_id, meter_kind, limit_units, held_units, committed_units, version)` |
| `LIVE_JOB_STATES` / `text_credit` | `speech/domain/public_jobs.py` 定义的未终结任务状态集合（用于索引与清理边界校验）；`text_credit` 为 [实时执行流契约](../../contracts/internal/execution-stream.schema.json) 定义的流式 TTS Unicode 字符背压额度 |
| `approved-templates.json` / `config-init` / `warmup-deadline-us` | `approved-templates.json` 为控制器唯一允许启停的受控引擎容器模板白名单；`config-init` 为渲染静态端点配置的一次性初始化作业/容器；`warmup-deadline-us` 为控制器准备引擎代次的 UTC 微秒级热身截止水位 |
| `ALLOWED_MUX_ROLES` 与四类高敏隔离角色 | `ALLOWED_MUX_ROLES` 为 `role_grants.json` `carrier_memberships` 声明的可授予 `sn_api_mux` / `sn_realtime_mux` / `sn_reconciler_mux` 的业务窄角色白名单，显式排除 `sn_quarantine_release`（隔离容量释放）、`sn_managed_runtime_budget`（同代预算修订）、`sn_operator_attestation`（内置音色人工证明签发）、`sn_builtin_source_approver`（内置音色源材料审批）及全部 schema owner |
| `sn_gateway` / `sn_gateway_query` / `cleanup_database_url` | `sn_gateway` 为执行网关写 `submit_intent` 并核验 `gateway_binding_barrier` 与 `runtime_readiness_voids` 的屏障写角色；`sn_gateway_query` 为执行网关只读控制查询角色（已具 `engine_instances` 绑定列 `SELECT`）；`cleanup_database_url` 为 Workbench 启动期独占重放删除账本的专用 DSN |
| 总控 `#336`、`#337`–`#346`、`#1095` / `#1100` | [需求交付矩阵](delivery-tracking.md) 顶层总控与十个正交 MECE Epic；`#1095` 跟踪 `portable-sql-exceptions.json` 中剩余 4 处 `pg_advisory_xact_lock` 全部替换移除，`#1100` 跟踪产品路径剩余非共同子集 SQL 收敛 |

### 2.5 本阶段目标与明确不做边界（Goals & Non-Goals）

- **Goals（本轮 14 个 PR 交付范围）**：
  1. 在 PostgreSQL 首发路径将单 `speech-api` 副本常驻连接数封顶至 `12` 条（`4+4+4`）并将启动权限预检收敛为 `1` 次批量查询（[分册 01](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md)）；
  2. 合并文件/实时双分裂 API Deployment、剥离独立 `realtime-gateway` 与 `speechnexus-workbench-worker`、完成 `backend` 顶层 68 个业务与运维模块四子包归位及 3 Target `python.Dockerfile` 裁剪（[分册 02](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md)）；
  3. 前置声明式 PG `role_grants.json` 建立列元组与列级授权同源编译及凭据隔离的 Expand/Contract 迁移屏障（保持 `logical.json` 8 表跨库定义纯净，并将 `#1095` 4 处咨询锁归零，见 [分册 03](2026-12-28-architecture-optimization/03-ws3-schema-grants-and-migrations.md)）；
  4. 落地执行网关 `runtime_instance_heads JOIN engine_instances` 动态代次投影与两级 `HMAC-SHA256` 目标子密钥派生、K8s 节点控制器基于锁定 `rfc8785` 的有界回执去 SQLite 化、双运行时镜像清单成对核验与基于 `reconciler_leases` 锁后时间探针围栏的双副本 `speechnexus-reconciler`（[分册 04](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md)）；
  5. 落地 `inprocess`/`pg_notify` 可丢失 `WakeupBus`、探针池容量对齐与短锁 CAS 退避、`$defs/ArtifactStorageReference.object_version_id` 先网关后生产端渐进冻结与交叠切分合并（[分册 05](2026-12-28-architecture-optimization/05-ws5-wakeup-admission-and-media.md)），以及前端 `web/shared` TanStack Query 底座与 Ajv 校验器按需懒加载（[分册 06](2026-12-28-architecture-optimization/06-ws6-frontend-query-and-contracts.md)）。
- **Non-Goals（遵循 YAGNI 原则，防止范围膨胀）**：
  1. **不实现 MySQL / Oracle / OceanBase 的 `RoleScopedPool` 会话切换或增量 DDL 编译器**：遵循 [ADR 0016](../decisions/0016-database-portability-core.md)「PostgreSQL 唯一首发数据库」边界，非 PG 目标仅在未来明确激活资格时接入。
  2. **不引入 `WakeupBus` 的 `redis_pubsub` 后端或动态自适应自检轮询状态机**：当前双机与单主 PG 部署无 Redis 基础设施，首轮仅交付 `inprocess` 与边缘 `pg_notify`（配固定 `2.5s` 持久保底轮询）。
  3. **不预先新建二级 `workspace_quota_grants` 分布式预借租约表**：首轮仅交付零表变更的 Tier-1（探针池扩容对齐 + 1-RTT 短锁 + 全入口 `run_with_cas_backoff`）；仅当后续压测证实在 16+ 并发下 Tier-1 CAS 退避耗尽率 `> 1%` 时，再单独立项评估配额块预借。
  4. **不引入跨面多 `kid` 在线双密钥协议状态机**：控制器根密钥 `SPEECHNEXUS_CONTROLLER_ENGINE_AUTH_ROOT_KEY` 派生的网关目标子密钥属于内部组件凭据；根密钥低频轮换仅通过网关子密钥映射文件的可选 `{current, previous}` 双槽过渡（或维护窗口排空后随 `generation + 1` 重建）完成，不引入跨面 `kid` 协商协议。

## 3. 六大瓶颈定量基线与全局目标拓扑

### 3.1 问题陈述与六大专题定量基线（Problem Statement）

截至 2026-12-28 源码与双机集群核验，核心语音业务协议与安全不变量已就位，但支撑层存在下表所示的六项结构性扩展阻力：

| 专题分册 | 关键现状量化指标（2026-12-28 源码核验） | 根因定位 | 优化后设计目标指标 |
| --- | --- | --- | --- |
| **[WS-1 连接池与权限预检](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md)** | `Settings` 含 **23 个 DSN**；全特性单进程装配打开 **17 个 Runtime**、峰值约 **76 条连接**；启动期数百次单列权限查询 | 窄角色与物理连接池 1:1 绑定，多副本与双中心部署易逼近 PG 连接上限 | **2 个读写复用池 + 1 个时间探针池（`4+4+4=12` 条连接/副本）**；启动预检 **1 次批量 SQL** |
| **[WS-2 组合根与镜像裁剪](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md)** | `backend` 顶层扁平放置 **70 个 `.py`（22,384 行）**、**28 个 `[project.scripts]`**；运行 **2 套互斥 API Deployment**；Workbench 内嵌 **4 个后台循环** | 职责平面未物理分包、网关配置单通道互斥、Web 进程含后台状态、`python.Dockerfile` 全量安装 `av` 与 `cpu-vad` | **4 子包分层**（保留顶层 `__init__.py` 与 `main.py`，归位 68 个模块）；**1 套无状态 `speech-api`** + 独立 `realtime-gateway` + 独立 `workbench-worker`；**3 Target `python.Dockerfile`** |
| **[WS-3 Schema 与授权同源](2026-12-28-architecture-optimization/03-ws3-schema-grants-and-migrations.md)** | `speech/infrastructure` **88+ PG 迁移**、**52 个 schema 模块**、**10 个 grant 模块**；10+ 个局部 `--*-only` 授权开关；4 处剩余 `advisory-lock` 基线 | PG 表结构、列元组与列级 `GRANT` 分散维护，加列漏跑局部授权易触发线上 `42501` | 保持 `logical.json` 8 表纯净，新增 PG **`role_grants.json`** 同源产出列元组与 `DesiredRoleGraph`（收敛 10 个 `*_grants.py`）；**凭据隔离的 Expand/Contract 授权收敛**；4 处咨询锁迁至 `coordination_keyed_locks` |
| **[WS-4 跨面代次与控制器](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md)** | 实例代次分存 **3 处**（PG 账本 / Controller SQLite / 网关静态 JSON）；`workers.yaml` 含 **6 个 CronJob**（5 个分钟级 + 1 个每小时）；跨运行时摘要需手工对账 | 引擎换代需手工渲染 + `config-init` + 重启网关；本地 SQLite 丢失致 `quarantine`；`+00:00`/`Z` 摘要分叉 | **网关 `JOIN` 账本代次投影 + 两级 `HMAC-SHA256` 目标子密钥（换代免重启网关）**；K8s 控制器 **Pod 注解 + 有界 `N=4` RFC 1123 `<=63` 字符回执 ConfigMap + 锁定 `rfc8785` 规范摘要**；**`reconciler_leases` 锁后时间探针围栏双副本 `speechnexus-reconciler`** |
| **[WS-5 唤醒、配额与媒体流](2026-12-28-architecture-optimization/05-ws5-wakeup-admission-and-media.md)** | 同步等待与派发 **250ms 固定轮询**；同工作区并发准入偶发 `workspace_quotas` CAS 冲突；执行命令未带 `object_version_id` 且无交叠合并 | 空闲期高频轮询数据库；探针池偏小且部分入口缺退避重试；长音频硬切段边界易漏字 | **可丢失 `WakeupBus`（零业务流量 60s 采样窗空闲轮询降 `>= 85%`，K8s 多 Pod `pg_notify` 唤醒发现目标 `5–20 ms`，待硬件压测核验）**；**探针池对齐 + 短锁 + 有界 CAS 退避**；先网关后生产端冻结 `object_version_id` + **`1.5s` 前缀交叠合并** |
| **[WS-6 前端 Query 与契约按需加载](2026-12-28-architecture-optimization/06-ws6-frontend-query-and-contracts.md)** | 未接入 TanStack Query；`file-task-session.ts` **1,710 行**、`RenderUnitPanel.tsx` **1,246 行**；Ajv 校验器随主包同步解析 | 离线退避、75s 字节看门狗、`Last-Event-ID` 水位与 CAS 冲突在业务模块重复手写 | `web/shared` 统一 **TanStack Query（`5.66.0` 精确锁定）+ `useDurableEventStream`**（`file-task-session.ts <= 500` 行、`RenderUnitPanel.tsx <= 600` 行）；PCM 严留 `AudioWorklet`；复用 33 子路径并懒加载校验器 |

### 3.2 目标运行时组件布局与控制/数据流全局拓扑（Proposed Architecture）

```mermaid
flowchart LR
    Web["Admin / Workbench 前端 (TanStack Query + AudioWorklet)"] --> Proxy["反向代理 (REST / WS 分流)"]
    Proxy -->|"HTTP REST / SSE"| API["speech-api (无状态, sn_api_mux 4+4+4)"]
    Proxy -->|"WS Upgrade /v1/realtime"| RTG["realtime-gateway (持流零 DB 占用, sn_realtime_mux 2+2+2)"]
    Proxy -->|"/workbench/*"| WBAPI["workbench-api (embedded_workers=false)"]
    WBW["speechnexus-workbench-worker (导出 attempt<=3 隔离)"] --> WBDB[("PG workbench schema")]
    WBAPI --> WBDB
    API --> PG[("PG speech 权威账本")]
    RTG --> PG
    REC["speechnexus-reconciler ×2 (reconciler_leases 锁后探针围栏)"] --> PG
    SW["asr / tts 结算与派发提交侧"] --> PG
    API & SW -.->|"COMMIT 后可丢失通知"| WU["WakeupBus (K8s pg_notify / 单进程 inprocess + 2.5s 保底轮询)"]
    WU -.-> API & JDW["job-dispatch-worker"]
    API & RTG & JDW -->|"内部执行协议 + GatewayLaneCatalog"| EGW["execution-gateway (LedgerGenerationProjector + target_key)"]
    EGW -->|"sn_gateway_query 只读 JOIN 预筛 + sn_gateway 屏障写事务"| PG
    REC -->|"runtime-control 内部协议"| NC["node-controller (Pod 注解 + N=4 RFC1123 ConfigMap 回执)"]
    NC -.->|"启停受控引擎 Pod (VLLM_API_KEY v2)"| ENG["ASR / TTS 推理引擎 + S3 版本化对象"]
    EGW --> ENG
```

## 4. 14 个独立 PR 切片与总控 `#336` MECE Epic 唯一归属真源表

本文档群（含各专题分册与 [分册 07：实施手册](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md)）以此表作为唯一排期与归属真源：

| 阶段 | 切片编号 | 切片名称（单一 PR 边界与实施规格跳转） | 所属设计分册 | 唯一主 Epic | 唯一主需求代号 |
| --- | --- | --- | --- | --- | --- |
| **Phase 1** | **[S1.1](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s11)** | `packages/portable-sql` 单事务 `RoleScopedPool`（`autocommit=True` 流水线、`dict_row`/`ContractCursor` 兼容与分步复位） | [WS-1](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md) | `#342` 工程、部署与运维 | `O-DB-PORTABLE` |
| **Phase 1** | **[S1.2](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s12)** | 前置 `role_grants.json`、`runtimes/batch_privilege_verifier.py` 单次预检与 `speech-api` 复用池暗发布（默认 `dedicated`） | [WS-1](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md) | `#342` 工程、部署与运维 | `O-ROLE` |
| **Phase 1** | **[S1.3](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s13)** | 包内 `ops/role_{reconcile,verify}_cli.py`（Expand/Contract）、凭据分离 `migrate-job` 及 `multiplexed` 启用 | [WS-3](2026-12-28-architecture-optimization/03-ws3-schema-grants-and-migrations.md) | `#342` 工程、部署与运维 | `O-RELEASE` |
| **Phase 2** | **[S2.1](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s21)** | 执行网关 `LedgerGenerationProjector`（`runtime_instance_heads JOIN engine_instances`）与两级 `HMAC-SHA256` 目标子密钥派生 | [WS-4](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md) | `#338` 执行、算力与停止结算 | `X-GATEWAY` |
| **Phase 2** | **[S2.2](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s22)** | `node-controller` K8s 有界 `N=4` RFC 1123 已结算回执去 SQLite 化、复用锁定 `rfc8785` 规范摘要与 `--adopt-live-pods` 在线收养 | [WS-4](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md) | `#338` 执行、算力与停止结算 | `X-NODE` |
| **Phase 2** | **[S2.3](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s23)** | 基于既有 `(runtime, digest_kind, digest)` 的 `speechnexus-python` 双运行时成对完整性校验与 `test_render_config_topologies.py` 扩展 | [WS-4](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md) | `#342` 工程、部署与运维 | `O-RELEASE` |
| **Phase 2** | **[S2.4](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s24)** | `speech.reconciler_leases` 单行选主表、锁后时间探针围栏双副本 `speechnexus-reconciler` 与 6 个 CronJob 收敛 | [WS-4](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md) | `#338` 执行、算力与停止结算 | `X-RECOVER` |
| **Phase 3** | **[S3.1](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s31)** | `GatewayLaneCatalog` 多通道网关目录（合并双 API Deployment）与独立 `composition/realtime_gateway.py`（`sn_realtime_mux`）部署入口 | [WS-2](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md) | `#342` 工程、部署与运维 | `O-UPSTREAM` |
| **Phase 3** | **[S3.2](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s32)** | 独立 `workers/workbench_worker.py`、删除重放屏障与 `workbench.export_jobs`（主键 `id`、`max_attempts=3`）按尝试隔离桶租约 | [WS-2](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md) | `#343` 复合场景与内网智能助手 | `W-BOOK-EXPORT` |
| **Phase 3** | **[S3.3](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s33)** | `backend` 68 个现存顶层模块四平面原子归位（保留顶层 `main.py`，同步豁免与测试导入）与 `python.Dockerfile` 三 Target 裁剪 | [WS-2](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md) | `#342` 工程、部署与运维 | `O-PORTABLE` |
| **Phase 4** | **[S4.1](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s41)** | PG `role_grants.json` 对齐 Alembic Head 编译器、10 个 `*_grants.py` 同源收敛、`_generated_columns.py` 派生与 `#1095` 4 处咨询锁归零 | [WS-3](2026-12-28-architecture-optimization/03-ws3-schema-grants-and-migrations.md) | `#342` 工程、部署与运维 | `O-DB-PORTABLE` |
| **Phase 4** | **[S4.2](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s42)** | 可丢失 `WakeupBus`（`inprocess` / `pg_notify`）与四个准入等待路径短锁及 `run_with_cas_backoff` 统一接入 | [WS-5](2026-12-28-architecture-optimization/05-ws5-wakeup-admission-and-media.md) | `#338` 执行、算力与停止结算 | `X-ADMIT` |
| **Phase 4** | **[S4.3](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s43)** | `$defs/ArtifactStorageReference.object_version_id` 先网关后生产端兼容演进、`OverlappedVadChunker` 交叠合并与 8 说话人连续性状态机 | [WS-5](2026-12-28-architecture-optimization/05-ws5-wakeup-admission-and-media.md) | `#337` 文件语音与底座内容任务 | `F-ASR` |
| **Phase 4** | **[S4.4](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md#s44)** | `web/shared` TanStack Query + `useDurableEventStream` 底座、`file-task-session.ts` / `RenderUnitPanel.tsx` 重构拆分与校验器动态分包 | [WS-6](2026-12-28-architecture-optimization/06-ws6-frontend-query-and-contracts.md) | `#341` 管理界面与基础工作台 | `U-SHARED` |

## 5. 核心架构备选方案取舍与全局门禁入口

### 5.1 核心架构备选方案取舍总览（Alternatives Considered）

| 决策域 | 评估过的备选方案 | 裁定结论与技术取舍依据 |
| --- | --- | --- |
| 数据库连接收敛（[WS-1](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md)） | 方案 A：合并 23 个窄角色为单一宽权限账号；方案 B：外部部署 PgBouncer 代理 23 个不同用户 | **均拒绝**：方案 A 破坏列级最小权限边界；方案 B 中 PgBouncer 按 `(user, db)` 隔离后端池仍占用 23 组连接，采用 `NOINHERIT` 载体 + 单事务 `SET LOCAL ROLE` 更直接 |
| 进程与镜像边界（[WS-2](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md)） | 方案 A：继续在 `speech-api` / `workbench-api` 同进程并置 WS 流与后台循环并使用单一全量镜像；方案 B：拆分为多个独立代码仓库或增设第 4 个 `runtime-migrations` 镜像 Target | **均拒绝**：方案 A 导致控制面滚动重启打断实时流且控制镜像携带 `av`/ONNX；多仓拆分与额外剥离纯 Python `alembic` Target 徒增契约与双运行时镜像清单维护成本，单仓四子包 + 3 Target `python.Dockerfile` 边界最简 |
| Schema 与滚动授权（[WS-3](2026-12-28-architecture-optimization/03-ws3-schema-grants-and-migrations.md)） | 方案 A：在发版前 `migrate-job` 内同步 `REVOKE` 旧列并并置三套凭据；方案 B：把 52 张 PG 原生表写入跨库 `logical.json` | **均拒绝**：前置 `REVOKE` 会令在服旧 Pod 报 `42501`；改动 `logical.json` 会破坏 `ALLOWED_TYPES` 与 `schema_fingerprint`，故拆为凭据隔离的 Expand/Contract 与独立 PG `role_grants.json` |
| 网关代次与凭据派生（[WS-4](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md)） | 方案 A：控制器换代主动 Webhook 推网关；方案 B：将节点根密钥下放网关；方案 C：给 `runtime_instance_heads` 冗余复制 `binding_revision_id` 列 | **均拒绝**：方案 A 存在推送丢失脑裂；方案 B 违背 `engine_credentials.py` 根密钥隔离边界；方案 C 制造双表冗余写一致性负担，直接 `JOIN engine_instances` 复用既有 `sn_gateway_query` 列授权零冗余 |
| 控制器回执、JCS 与选主围栏（[WS-4](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md)） | 方案 A：手写标准库 UTF-16 JCS 编码器或无限创建每代 ConfigMap；方案 B：在 `coordination_keyed_locks` 上跑 TTL 选主或在加锁前读取时间探针 | **均拒绝**：`uv.lock` 已锁定零依赖纯 Python 轮子 `rfc8785-0.1.4` 且为 `verify-node-controller-image.py` 所允许，手写 JCS 易引入规范漂移；锁前读时间探针违背 [ADR 0016](../decisions/0016-database-portability-core.md) §7.1 并存在锁等待越期提交窗口，故采用有界 `N=4` 回执 + `reconciler_leases` 锁后时间探针校验 |
| 配额并发与唤醒通道（[WS-5](2026-12-28-architecture-optimization/05-ws5-wakeup-admission-and-media.md)） | 方案 A：分片表 `SELECT SUM(held)` 或首轮上线 `workspace_quota_grants` 二级预借表；方案 B：首轮引入 Redis Pub/Sub 或基于周期自检 `NOTIFY` 的动态轮询状态机 | **均拒绝/延后**：`SUM` 违反 [ADR 0016](../decisions/0016-database-portability-core.md)，二级预借在小配额下易致碎片假 `429`；自检 `NOTIFY` 持续注入写流量与状态翻转复杂度，固定 `2.5s` 保底轮询对应理论空轮询频次下降 90%（稳态验收目标 `>= 85%`） |
| 前端状态与契约校验（[WS-6](2026-12-28-architecture-optimization/06-ws6-frontend-query-and-contracts.md)） | 方案 A：继续在各业务面板手写 SSE 游标/退避/CAS 状态机并全量同步导入 Ajv 校验器；方案 B：将实时 24 kHz PCM 帧放入全局状态库 | **均拒绝**：方案 A 造成千行重复状态代码与首屏脚本膨胀；方案 B 引发高频组件重渲染，采用 `web/shared` TanStack Query 管控制态 + `AudioWorklet` 管音频流职责正交 |

### 5.2 风险回退矩阵与全局完成判据入口

全专题线上故障回退矩阵、14 个独立 PR 切片的精确目标文件白名单与全局完成判据（Definition of Done）统一维护于 **[分册 07：14 个独立 PR 实施手册、全专题风险回退矩阵与全局完成判据](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md)**，与本总纲及 [ADR 0017](../decisions/0017-architecture-convergence-and-runtime-simplification.md) 的验收条件严格一一对应。

[进入分册 01（WS-1 连接池与权限预检）→](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md) · [直达分册 07（14 刀实施与回退手册）→](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md) · [架构索引](../architecture/README.md) · [ADR 0017](../decisions/0017-architecture-convergence-and-runtime-simplification.md) · [实施计划索引](README.md)
