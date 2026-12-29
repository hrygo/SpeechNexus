---
title: 执行网关：提交、屏障与未知执行恢复
status: active
version: "1.18.0"
date: 2026-11-03
---

# 执行网关：提交、屏障与未知执行恢复

网关的第一个生产事务是 `create_submit`：先持久化唯一 intent，再向外发引擎请求；重放沿用原
intent，不能再次外发。PostgreSQL adapter 已按[应用事务方案与契约](../architecture/coordination-transactions.md)
的锁序、摘要比较和未知结果规则实现，使用[生产协调存储基线](../operations/production-coordination-storage.md)
冻结的表与网关最小权限角色。`record_stop` 已原子保存停止证据与执行终态；
`GatewayIngress` 已将完整外发段与入口屏障串行，`seal_barrier` 已保存实际封锁后的最低 token。
`mark_execution_unknown`、`record_execution_observation`、受信命令正文清理
与自身 submit/interval 分支的 `query_outcome`、`append_interval` 已实现；
认证 HTTP 屏障、只读执行查询与提交/中止路由已接入生产组合根。
[文件 ASR 默认装配](../operations/file-asr-runtime.md)可按显式私有配置接现有 worker 与引擎 adapter；
未配置时提交/中止仍拒绝执行。实例 `drain` 路由已服务，但在没有该 adapter 的组合根里只报告
在途事实，不停止任何执行。真实计量采集器仍待后续单元。本页区分已实现、已验证与未交付。

语音处理侧另有 [CPU VAD](cpu-vad.md)、[有界文件媒体](file-asr-audio.md)和
[原生文件识别](file-asr-recognition.md)：已实现 VAD 门禁、源样本时钟与真实 vLLM 调用，
通过固定模型/授权录音探针。文件持久 dispatch 可按私有配置装配，确定性自动测试中的模型使用替身；
公开实时入口和完整业务链资格仍待验证；受控同步 TTS 的真实公开链证据见[窗口记录](../archive/audits/2026-11-03-controlled-tts-prepare.md)，
不改变本页的提交与停止证据、预算和屏障语义。
文件侧另有[原命令消费者](frozen-execution-inputs.md#原命令驱动的文件-asr-消费者)，
将同源校验后的参数接到核验输入、媒体/VAD和识别；仍须由已持久授权的执行者调用，
不能在短提交握手中运行整个文件，也不产生停止或释放事实。
该消费者也可将完整结果写入[私有结果存储](file-asr-results.md)，返回读回核验后的固定版本和摘要；
[原事务登记与版本查询](execution-staging-results.md)可持久保存完整回执，
文件 worker 和默认配置装配复用该事务，不改变终态或预算权威。
文件 lane 的成功终态已由 worker 在登记回执后按引擎终态事实调用 `record_stop`
（见第 5 节）；完整 ASR 公开异步发布与消费仍须验收，
存储回执本身仍不作停止或释放证明。

## 1. 代码位置与依赖

| 职责 | 位置 | 约束 |
| --- | --- | --- |
| 请求身份、状态/清理矩阵、停止证据裁决、租约校验规则 | `speechnexus_gateway.domain.submission` | 纯值对象与函数；不导入 SQL、驱动或生成 DTO |
| 提交/停止应用服务、重放与隔离对账 | `speechnexus_gateway.application.submit_execution` | 通过 domain 端口访问外部系统，不自己发 SQL |
| 未知转换与只读执行快照 | `domain.recovery`、`application.query_execution` | 独立 recovery/query 端口；查询不调用引擎、不触发对账或状态转换 |
| 观察裁决与受信事务边界 | `domain.observation`、`application.observe_execution`、`interfaces.observation_transactions` | 完整身份、版本与状态检查；生成契约校验与完整 TransactionResult，不新增 HTTP 路由 |
| 提交/停止/未知的受信事务结果 | `interfaces.submit_transactions`、`interfaces.execution_payloads` | 与 HTTP 提交共用一份冻结请求翻译；重复事务报 `replayed`，终态不被降级，仍不释放预算 |
| 屏障封存的受信事务结果 | `interfaces.barrier_transactions`、`domain.ports.BarrierLedger` | 复用屏障行锁与入口锁；重复命令返回原证明，不新增 authority，也不确认在途中止 |
| 命令正文清理与许可端口 | `domain.command_redaction`、`application.redact_execution_command`、`interfaces.command_redaction_transactions` | 必须显式接入可信删除协调器；仅清正文并原子留 tombstone，不提供默认许可或 HTTP 入口 |
| 输出区间追加与原事实查询 | `domain.output_intervals`、`application.output_intervals`、`infrastructure.output_interval_sql`、`interfaces.output_interval_transactions` | 跨阶段/资源池按逻辑流串行；权威用量是区间长度，不是最大水位；受信原生入口，无 HTTP 计量路由 |
| 入口排序、屏障请求与证明 | `speechnexus_gateway.application.ingress`、`domain.fencing` | 同一个 guard 覆盖落 intent、完整外发握手与结果保存；网络期间不占数据库事务 |
| 屏障控制用例与 HTTP 边界 | `application.barrier_control`、`interfaces.http.{barrier_control,control_schemas,control_errors,control_security}` | 专用组件凭据；契约生成类型、离线校验和同源 OpenAPI；不伪造引擎服务 |
| 端口定义（`SubmissionLedger`、外发、观察） | `speechnexus_gateway.domain.ports` | 实现放 infrastructure 或测试 fake |
| SQL 语句、锁序、列映射与错误分类 | `speechnexus_gateway.infrastructure.{submit_sql,stop_sql,barrier_sql,recovery_sql,submit_postgres,postgres_pool}` | 一次调用一个短事务；不复制预算或证据策略 |
| 同宿主网关进程独占 | `speechnexus_gateway.infrastructure.process_ownership` | Linux/POSIX 文件锁；同身份的候选进程必须共用宿主锁目录 |
| 组合根与运行入口 | `speechnexus_gateway.app`、`main` | 显式配置后在 lifespan 中取得宿主进程锁并打开数据库池；默认只装配运营健康检查 |

网关是与 speech backend 独立的部署，因此不导入 backend 包；两边重复的只是已评审的池策略
（Read Committed、UTC、显式 `search_path` 且 `pg_temp` 置后、有界等待队列、导入时不连接）。

## 2. `create_submit` 事务

一次 `add(intent, request_document=…)` 就是一个 `create_submit`：

入口只接受 version=1 的新 submitting/pending intent：尚无外发、错误、输出或停止事实，
创建与更新时间一致。不能通过首次 INSERT 直接导入 executing、终态或 not_required 结论。

1. 按全局顺序取行锁：`resource_pools` → `runtime_instance_heads` → `engine_instances` →
   `admission_attempts` → `admission_leases`，每条语句都通过普通 `SELECT … FOR UPDATE`
   命中一行，否则按未知身份拒绝。不依赖无变化 UPDATE 的影响行数，避免 PG 与 InnoDB 的
   rowcount 差异。实例指针与代次先锁，drain 与 prepare 不能在本次校验之后改变运行资格。
2. 锁后重新读取租约/attempt 权威事实，逐字段核对身份：lease/operation/attempt/stage/workspace/
   pool/host/gateway/instance/binding/policy 不一致为 `invalid_execution_request`，generation 不一致为
   `instance_generation_mismatch`，token 不一致为 `stale_fencing_token`。
3. 租约必须处于 `reserved` 或 `executing`：`stopping`/`released`/`quarantined` 一律
   `lease_not_active`，不因请求已排队而放行。
4. 已封屏障 `gateway_fencing_barriers.min_fencing_token` 高于本次 token 时
   `gateway_barrier_fenced`。屏障行不存在时不假装入口已封锁；屏障与新任期由 `seal_barrier`
   和 `activate_owner` 负责。
5. 用**存储时钟**（同一事务内读取，不采信调用方时间）校验截止时间与运行资格，任一不满足
   即拒绝且一行不写：
   - 租约自身已过期（`admission_leases.deadline_at_us` 不晚于当前时刻）或清理状态不再是
     `pending`：`lease_not_active`；
   - 请求 `deadline_at` 已过期或晚于租约 deadline：`lease_not_active`；
   - `engine_instances.last_fencing_token` 已高于本次 token：`stale_fencing_token`；
   - 该实例当前代次不是 `ready`，或 `runtime_instance_heads.current_generation` 已越过本次
     generation：`instance_draining`。
   过期租约只拒绝新提交；它不构成停止证据，也不释放任何预算。
6. 写入一行 `submit_intents`（含规范正文与完整请求摘要），需要输出流时再写
   `output_stream_heads`。同一 (operation, attempt, stream) 已有流权威行时只校验并复用其
   采样率，不重复建行，也不按 submit ID 分开计量。
7. 提交。已存在的 intent 或已占用的租约让 INSERT 冲突，adapter 报
   `idempotency_conflict`（`query_original`），绝不把旧记录当作本次创建成功返回，调用方必须
   查询原身份；重放始终不再外发。

### 取消围栏与创建裁决

公开 Job 的取消受理先在同一事务写 `speech_job_cancellations` receipt 与
`speech_job_cancellation_fences` 投影，再返回受理结果。receipt 是唯一受理事实，围栏只
投影 `job_id`/`request_id`/受理时间，但 gateway 提交只读 `job_id` 判断存在性；两者都不是停止证据，也不释放预算。网关在 `create_submit` 内、身份
校验通过之后、任何创建执行的写入之前读取围栏：

1. 先取同一 job 的 canonical 行锁：`coordination_jobs.job_id` 的
   `SELECT … FOR UPDATE`。backend 受理事务取同一行锁后才写围栏，所以受理与提交只能有一方
   先提交。网关角色只需要该行的 `UPDATE (claim_version)` 行锁许可（`coordination_runtime_grants`
   授予），不写这一列。
2. 围栏存在时，不写 `output_stream_heads`，只写一行终态 intent：
   `execution_state=failed`、`cleanup_state=not_required`、
   `error_code=gateway_barrier_fenced`、`stop_evidence_kind=none`、无 engine 请求与外发
   时间。该行是可查询的“没有执行”事实，不是伪造的停止证据。
3. 调用方得到既有的 `gateway_barrier_fenced`（HTTP 409）；该错误码也与普通屏障拒绝共用，
   但只有本路径同时落下上述无外发终态 intent。重复提交读到同一终态 intent 并继续返回
   `gateway_barrier_fenced`，绝不触发引擎派发。
4. 围栏不存在时按原流程创建。若执行已经创建、随后才受理取消，网关不改写 intent 状态，
   由既有 abort / stop-evidence 路径推进；只有验证到 `aborted`、`cleanup_state=complete`
   且停在允许证据内，或确认上述“没有执行”事实，才允许 Job 进入 `cancelled`。
   如果受理发生在派发器 `mark_running` 之后、submit 之前，派发器持久记录
   not-submitted 观察；对账只有在该观察存在且本网关对固定 intent 返回 404 时，才把它
   当作“没有执行”，单独 404 不结算。

gateway 写角色在 `coordination_runtime_grants` 之外还须安装
`gateway_cancellation_fence_grants` 以获得围栏 `job_id` 列 `SELECT`（提交只判断存在性）；独立执行读取器使用同一函数。API Job writer 通过
`public_job_grants` 获得围栏 `SELECT/INSERT`，worker 使用
`cancellation_reconciliation_grants` 获得围栏列 `SELECT`、reconciliation 账本受限读写和
not-submitted `SELECT`；`job_dispatch_grants` 的取消围栏部分只授予派发器 not-submitted `INSERT`。
围栏、not-submitted 和 reconciliation 表由迁移 `0035_job_cancellation_fences` 创建
（`down_revision=0034_public_job_cancellations`），回滚在仍有围栏、not-submitted 观察或
账本行时拒绝删除。

`get` 用 `submit_intents ⋈ admission_leases ⋈ admission_attempts` 重建完整身份，行数不等于 1、
枚举或上限无法重新解释时按 `reconciliation_required` 报告，不猜测。`save` 是带版本条件的写入：
只有 `WHERE submit_intent_id = … AND version = 读取值` 命中一行才成功，否则
`version_conflict`（`query_current_authority`）。该写入助手只供受控事务内部复用；
提交服务与 adapter 不再提供通用 `save` 入口，外发结果与迟到观察都经第 9 节专用端口。

只对数据库已确认回滚的 deadlock/serialization 冲突重试，最多三次事务尝试（含首次）；抖动在连接归还后
发生、共享同一 deadline。连接断开、提交确认丢失或 `InterfaceError` 报 `outcome_unknown`
（`query_original`），不自动重发；池未发放连接或预算耗尽且未提交时报
`reconciliation_required`（`retry_transaction`）。每条语句按剩余预算设置 `statement_timeout`，
commit 前预算耗尽即回滚。事务内不做推理、HTTP、容器控制、对象写入和 sleep。

## 3. 存储映射

| `submit_intents` 列 | 来源或规则 |
| --- | --- |
| `submit_intent_id`、`lease_id`、`operation_id`、`attempt_id`、`command_digest`、`voice_revision_id`、`deadline_at_us` | 请求身份；`deadline_at` 以 UTC Unix 微秒存储，无时区或负值拒绝 |
| `request_digest`、`request_document` | RFC 8785 规范化的完整有效请求（`execution_request` + `output_stream_id`）及其 SHA-256 |
| `recorded_at_us`、`updated_at_us`、`version` | 应用服务首次记录时间；此后每次状态变化加一 |
| `execution_state`、`cleanup_state`、`engine_request_id`、`dispatched_at_us`、`error_code` | 状态矩阵与 `save` 条件写入的列 |
| `output_stream_id`、`sample_rate_hz`、`hard_output_ceiling_samples` | 只有发出 PCM 的阶段才有；上限为 `ceil(max_output_audio_ms × sample_rate_hz / 1000)`，反解要求整毫秒，否则拒绝改写冻结预算 |
| `terminated_at_us` | `record_stop` 保存证据的观察时间；`updated_at_us` 采用等待行锁后的数据库时间 |
| `staging_output_object_key`、`generated_pcm_samples`、正文清除列 | 分别由 staging 结果登记、输出区间计量和正文清理端口维护；结果登记不等于公开发布，正文清理须由可信删除协调器显式接入 |

规范正文只在创建时写入、不在读取投影中返回，避免把私有业务内容带进查询路径；它保留在
部署网络内，不写日志或公开投影。摘要比较针对**完整有效请求**，因此只改 deadline、token 或
输出流而不改命令的同 ID 重放同样按 `submit_intent_conflict` 拒绝。

## 4. 权限边界

运行使用非 owner 的 gateway 角色，只持有 `coordination_runtime_grants` 生成的清单：
`submit_intents`、`output_stream_heads`、`gateway_fencing_barriers`、`execution_stop_evidence`、
`output_sample_intervals` 的 SELECT/INSERT，`submit_intents` 与屏障的运行投影列 UPDATE，以及为
行锁所需的 `UPDATE (version)`。角色没有表级 UPDATE、DELETE、TRUNCATE 或 DDL；身份、摘要、
冻结输出边界不在 UPDATE 清单内；正文清除与 tombstone 列是删除端口的显式例外。集成测试对 `command_digest`、`output_stream_id`、
`DELETE`、`TRUNCATE` 逐条断言被拒绝。

## 5. `record_stop` 事务

`SubmissionLedger.record_stop(RecordStop)` 消费冻结的证据、终态和错误码；应用服务不再通过
独立的 `get`/`save` 来关闭执行。`RecordStop` 是 domain 值对象，fake 与 SQL 共用同一份
转换/重放规则。事务没有引擎调用，也不创建数据库函数、触发器或新表。

1. 只读定位 pool，按 `resource_pools` → `submit_intents` 取普通行锁，再重读完整执行；
   核对引用仍属于该 pool，与 owner 接管及其他受控写入者串行。
2. 按 evidence ID 和 submit ID 查询原证据。相同证据的**全部字段**（含 reason、观察时间）及
   相同终态/错误码返回原事实，不增加版本、不改时间。异请求同身份或跨执行复用证据 ID 报
   `idempotency_conflict`；全局唯一键还能拒绝不同池上的并发抢占。
3. 无原证据时，纯规则核对：四类受信证据、停止与资源释放均为 true、观察时间未早于外发且
   未晚于锁后的数据库时间。成功只接受 `engine_terminal_response`；失败必须有稳定错误码，
   其他终态必须没有错误码。缺失外发时间的 unknown 只允许凭整实例终止双证据中止，详见第 8 节；
   engine ack、执行中或成功仍须有真实外发事实。未知隔离态须先协调，或以已验证中止闭合。
   已有终态不能反转，version 耗尽拒绝写入。
4. 同事务 INSERT `execution_stop_evidence`，按原 version 更新 `submit_intents` 的终态、清理状态、
   错误、终止与更新时间、version。两步任一步失败都回滚；不修改 A 的 lease、quota、节点预算或槽位。
   Scheduler 后续独立事务读取这些证据，裁决何时归还预算。
5. 提交确认丢失报告 `outcome_unknown/query_original`，不自动重写；调用方可读原 submit，
   或以完全相同的停止请求重放，恢复已经提交的原事实。

所有 `cleanup_state=complete` 的写入都经该端口，包括成功完成。普通 `save` 在 pool/submit
锁下核对 version 和原始外发关联，拒绝绕过停止证据的关闭、终态复活和已发送执行改成
`not_required`。读取已清理终态却没有证据行时返回 `reconciliation_required`，不从成功状态
补造证据。状态查询只报告成功/失败而没有资源释放事实时，执行保留隔离与占用；迟到的
executing 观察可以对账并保存版本，但不触发再次外发。

### 成功终态的驱动者、时机与证据

- **谁记录**：文件执行 worker（`infrastructure/file_execution_worker.py`）在持有该执行的
  本地协程内，经 `application/execution_completion.py` 的 `ExecutionCompletionService`
  调用 `record_stop`。节点控制器不参与单个执行的成功终态，也不为该粒度出具事实。
- **何时记录**：`record_execution_observation` 已确认登记固定 staging 回执之后。顺序固定为
  “先结果、后停止”：进程若在两者之间退出，执行保持原占用并由恢复扫描按整实例终止证据收敛，
  不会因为结果对象已存在而被当成成功。
- **需要什么证据**：`EngineTerminalResponse`（`domain/terminal.py`）。只有发出引擎请求的
  adapter 才能构造它，条件是本执行派发的每个请求都返回并通过校验，且没有在途请求；它覆盖
  该执行的全部原始 request ID 与观察时刻。`domain/recovery.py` 的
  `engine_terminal_stop_evidence` 再按原身份与时间窗转成 `VerifiedStopEvidence`
  （kind=`engine_terminal_response`，`execution_stopped`/`resources_released` 均为真，
  摘要覆盖执行身份、全部响应 ID 与时刻，证据 ID 由执行身份派生因而可重放）。
- **证据强度与表义**：`execution_stop_evidence` 是“已验证停止”的账本，不是观察日志。
  表约束与 `RecordStop` 都要求两个确认同时为真，写入端也直接取自证据对象而不是常量；
  因此“停了但没释放”**不写成半真的一行**，而是不写行、执行保持隔离并继续占用容量。
  按[协调事务](../architecture/coordination-transactions.md)第 6 节，这两个标志只表示**该次执行停止及其
  增量资源归还**：`engine_terminal_response` 来自引擎自己的终态事件（ASR 须收到 `[DONE]`
  且此前已有 `finish_reason` 与最终 usage；TTS 须收到完整响应体），证明该执行的引擎调用
  已结束、不会继续生成，但不证明共享实例进程/容器退出，也不归还实例基线预算。后者仍只由
  节点控制器的 `instance_terminated_by_controller` 证据与 A 的独立释放事务处理。
- **缺证据时**：不调用 `record_stop`；`TerminalStopEvidenceUnavailableError` 是明确错误，
  worker 把该执行隔离为 `unknown_quarantined`，`error_code=execution_cleanup_pending`，
  容量不归还，恢复扫描仍只按整实例终止双证据闭合（第 8 节）。
- **边界**：不新增事务、表、字段或 HTTP 路由，`record_stop` 仍是唯一状态翻转点。staging 回执、
  对象存储 ACK、引擎连接断开、SSE 半途结束、TTS 响应体截断、本地线程退出与 HTTP 超时都
  不构成成功或释放证据；只有引擎自己的终态事件可以。
  整段没有引擎请求的执行（例如全程无语音）没有终态响应，因此不会进入 `succeeded`。
  整实例终止仍只由节点控制器出具，单个执行的终态事实不能外推为共享实例可释放。

## 6. 入口屏障与 `seal_barrier`

只把大 token 写入数据库不足以封住引擎入口：旧进程可能已经提交 intent，暂停在真正外发之前。
新 owner 若此时收到成功屏障并接管，旧进程恢复后仍可能发出旧请求。因此提交服务必须显式接收
一个 `GatewayIngress`，同 gateway/node 下所有提交与封锁共用它，不允许无 guard 构造服务。

### 6.1 本机外发排序

- 每个 pool 一把普通进程内锁，覆盖 `add` 提交 → adapter 外发 → `record_execution_observation` 提交。等待锁后再次查询
  原 intent，避免并发同身份再次外发；旧身份仍可重放查询并对账。
- 封锁先提高本地最低 token，再等已有外发段退出。等待默认 3 秒，可配置且最多 30 秒；
  超时报告 `reconciliation_required/retry_transaction`，不返回 `barrier_sealed=true`。
  新的低 token 请求不会延长等待；数据库失败或提交确认未知都保留本地最低 token。
- 拿到入口锁以后才保存屏障，数据库事务内没有引擎 I/O。事务返回成功才生成封锁确认。
  已进入引擎的执行仍由 inventory 列出；封入口不表示这些执行已经停止，更不归还预算。
- 该锁串行的是短提交握手；真实 adapter 必须有界，不能把整段长推理放进握手。吞吐与真实
  引擎超时尚未取得资格证据。

### 6.2 进程替换与集群边界

线程锁不能阻止另一个进程顶替暂停的旧进程。`ProcessIngressOwnership` 因此按 node/gateway
身份取得宿主本地 `flock`，不以 TTL 到期抢占。一个 owner 只能绑定一个入口 guard；身份只读，
fork 后不能使用或关闭父进程 lease。退出时等待仍在使用 lease 的外发/封锁段结束，再关闭 fd。

装配与部署必须满足以下条件，否则不能声明该入口具备屏障保证：

1. 同一 node/gateway 的所有候选进程、候选容器挂载**同一个宿主本地锁目录**；不能各用容器私有目录，
   不能删除或替换正在使用的锁文件。目录与引擎凭据只对受信网关进程开放。
2. node 与引擎凭据绑定该宿主；其他宿主使用独立 gateway 身份、凭据和本机 guard。
   本地文件锁不是全局协调权威，不代替数据库的 owner、租约或预算。
3. 新进程只能在旧进程真正释放锁后取得同身份；进程存活但暂停时替换失败并保持隔离。
   宿主丢失不表示 GPU 已停止，跨宿主接管仍需停止与资源释放证据。
4. 重启丢失本地 floor 时，`create_submit` 仍在 pool 锁下读取持久屏障，旧 token 在外发之前被拒绝。
   启动与恢复不能通过绕过 guard、改 gateway 身份或手工降低屏障恢复服务。

这些约束允许各节点独立外发，没有引入单例全局网关。当前已有同宿主进程排他、数据库
屏障与认证 HTTP 的验证；Compose 已配置宿主锁目录挂载及组件凭据，但仍须按上述条件核对引擎凭据与部署身份，不能据此宣称已验证跨节点集群或宿主故障接管。

### 6.3 屏障事务与重放

`BarrierLedger.seal_barrier(IngressFence)` 消费入口已排空外发段的事实：

1. 按 pool → gateway/pool 屏障行取普通行锁，锁后取数据库时间，核对当前未过期 owner ID/token。
   有活动引擎实例时，gateway 对应 node 也必须一致。
2. 保存单调递增的最低 token；同 token/同证明重放返回同版本，较低 token 拒绝，
   同 token/异证明报 `idempotency_conflict/query_current_authority`。不新建表、函数、触发器或预算权威。
3. 在 pool 锁保护下按固定顺序枚举该入口的 `submitting`、`executing`/`stopping` 与
   `unknown_quarantined` intent。此处普通 JOIN 读取，不在屏障行之后倒序锁 lease。
4. 证明摘要固定覆盖 gateway/node/pool/new owner/minimum/sealed。inventory 与 `enforced_at`
   是本次确认时的最新观察，不进入不可变证明摘要；同 token 重放可返回更新后的 inventory，
   不改持久屏障版本。A 激活时重读权威执行状态，不能把空 inventory 当作独立停止证明。
5. 提交确认丢失报告 `outcome_unknown/query_original`；不自动重做未知写入、不重新外发。
   完全相同的封锁请求可重新排空入口并恢复持久证明；本地 floor 始终保留。

当前只支持 `abort_in_flight=false` 的封入口与枚举。`true` 明确返回
`execution_cleanup_pending`；该屏障操作不确认已完成中止，也不能由其他文件执行适配器的存在推断它已支持批量中止。
事务只更新 B 的屏障表，不修改 A 的 lease/quota/节点预算。A 的激活事务已经通过合成执行
联调：活动执行存在时拒绝，可信停止事实保存后才可激活，激活本身不退预算。

## 7. 认证 HTTP 控制与运行装配

已实现 `POST /internal/v1/gateways/{gateway_id}/fencing-barrier`，operation ID 为
`enforceGatewayFencingBarrier`；只读 `GET /internal/v1/executions/{submit_intent_id}`
（`getExecution`）；`POST /internal/v1/executions/submit`（`submitExecution`）与
`POST /internal/v1/executions/{submit_intent_id}/abort`（`abortExecution`）；实例级
`POST /internal/v1/instances/{instance_id}/drain`（`drainEngineInstance`）。

`/abort` 与版本化 `/abort-intents` 共用持久取消接收：先校验完整原执行并以短事务按
pool→submit→abort 锁序提交原始取消，再等待发送锁、取得一次有界外发租约并调用 adapter。
接收回滚或提交结果未知时不 claim、不外发；超时后查询原身份。精确原意图重放保留首次
数据库接收时间；改变 reason 或 wait_timeout 的重放冲突。合法删除后的既有回执
可在验证墓碑、终态及已释放租约后只读重放；缺失原文不能作为创建新取消的依据。

私网 TLS 上的实时恢复使用 `GET /internal/v1/executions/realtime/{submit_intent_id}/recovery`
和 `POST /internal/v1/executions/realtime/{submit_intent_id}/abort-intents`。恢复查询要求版本化 recovery 媒体类型，
作用域由原 Gateway、宿主、实时 ASR 池或 TTS 准入连接共同核验。文件执行和其他落点返回 404。
中止入口沿用同一持久回执，实时清理由 Gateway 核验原阶段停止，回收进程按停止与资源释放事实结算。
旧版本缺少专用路由时，原执行仍待协调。 [内部执行契约](../../contracts/internal/execution-control.openapi.yaml)

`gateway_abort_intents` 保存每条原取消的首次接收和最近一次外发尝试：`dispatched_at_us`
固定首次尝试时间，`dispatch_attempt_id`、`dispatch_started_at_us`、
`dispatch_deadline_at_us`、`dispatch_outcome`（`acknowledged` / `unconfirmed` /
`exhausted`）、`dispatch_outcome_at_us` 与 `dispatch_attempts` 记录
这次尝试的租约和结果，回执同时固化原执行的 `instance_id` 与 `instance_generation`。
外发租约长度为 `wait_timeout + 1000ms`，上限 65 s；同一回执在租约内只允许一个持有者，
两个网关实例不会同时外发。租约到期、尝试未记录结果或进程在任意窗口退出后，后续轮次按
持久事实重新取得租约并只重发原身份，不新建执行。

未裁决的尝试按指数退避重试：第 n 次未确认后 `next_check_at_us = 事务数据库时钟 +
min(30s × 2^(n-1), 30min)`，不再按租约节奏紧循环；最多尝试 8 次（约 1 小时）。用尽后
写 `dispatch_outcome=exhausted` 并停止重试，执行继续隔离并占用预算，回执、尝试次数与
观察时间保留为可见证据。`exhausted` 是终态：不重发、不伪造停止，交由原 `record_stop`
证据路径或人工核验收敛。

外发结果的计数从两个既有出口导出，网关不新增抓取端点（服务面仍只有冻结的 `/healthz` 与
`/readyz`）。一是进程内按 outcome 聚合的计数，随恢复轮次在数值变化时输出一行结构化日志
（`abort dispatch outcomes since the last pass: acknowledged=… unconfirmed=… exhausted=…`，
标签只有有界的 outcome 名，不含执行、尝试或引擎身份）；二是只读查询角色可读的
`dispatch_outcome` 与 `dispatch_attempts` 持久列，按 outcome 分组即为权威计数。进程重启只重置
前者，持久列不重置；两者都不是 Prometheus / OpenTelemetry exporter，部署侧采集沿用日志与
数据库导出，不把本页当作指标端点已装配的证据。

engine adapter 对同一身份的外发必须幂等：重复调用不产生第二次资源效果，并给出可裁决的
acknowledgement（已中止 / 已终结）；无法确认时返回 unknown，绝不作为停止证据。
`record_stop` 先于外发结果落库，两者之间退出只会让本次尝试保持未决，重试重放同一证据身份。

组合根注入的 abort adapter 必须能对“已不在本进程内存、但引擎仍记得”的原身份作答，
这是恢复可用性的资格前提；只能取消本进程任务的 adapter 不满足该前提。默认文件 runtime
只对本进程任务返回 `aborted` / `already_terminal`，进程重启后对旧身份恒返回 unknown，
因此它的恢复终态是“未确认、退避重试至 `exhausted`、保留可见证据并继续隔离”，
不是“已停止”。

启用下述周期恢复配置、文件执行 runtime 和受限 abort 写权限时，恢复驱动也按持久
`next_check_at_us` 与尝试租约调度本网关未终结的原取消回执：已裁决结果、已终结执行、
有效租约内的尝试和终态用尽都不再入队。每批有界，逐条处理前将该条检查时间推后；
失败或重启后仍可接续，调度时间本身不授权外发。恢复时在同一进程所有权及 pool lane
内重读固定身份、摘要、引擎请求身份、取消参数和记录时的实例代次；任何不符都按冲突失败
并且不外发，见下节“回执身份不可变”。取消恢复与停止证据恢复逐轮交替优先，
单轮共用原有时间预算；在途有界调用结束后才停止，任一类用尽本轮预算也不会永久挤占
另一类的后续轮次。

### 回执身份不可变：没有 fenced 拒发状态

原执行的实例身份只存在于 `admission_leases.instance_id` 与 `instance_generation`：由后端准入在
同一事务里写入一次（`admission_sql.py` 的租约 INSERT 是唯一写入者），此后被更新的只有
`lease_state`、`cleanup_state`、隔离观察与预算归还列。`submit_intents` 只持有一个 `lease_id`
引用，不存这两列；网关读取 intent 时经租约取回身份，取消回执在接收事务里把这组值复制到自己
的行。因此“回执与权威执行不再匹配”在生产中不可达。把这种不一致做成持久 outcome 只会留下
一个只能靠直接改库产生的状态，并让运维误以为系统存在身份重绑路径。

持久取值只有 `acknowledged` / `unconfirmed` / `exhausted`，没有“拒发”这一类。真出现不一致时
按数据损坏处理：`claim_abort` 报 `ExecutionObservationConflictError`；领取前的身份校验分别报
`StaleFencingTokenError` 或 `InvalidExecutionRequestError`。三种情况都不外发，也不写
`dispatch_outcome`，回执和运行时事实保持可核验。恢复扫描逐条捕获这类失败、只记一条警告，
并按退避把该回执重新入队，因此损坏不会静默变成终态，也不会阻塞其他回执。按代次拒绝已外发
请求仍需尚不存在的引擎侧执行协议，网关当前不提供该保证。

部署升级先应用版本迁移到当前 head（`0039_public_job_progress`），再由管理员为 gateway 写角色
执行当前 `gateway_abort_grants`（新增尝试列与 `next_check_at_us` 的列级 UPDATE），
并对只读查询角色重跑 `gateway_query_grants`。两者都是幂等的追加式授权，可重复执行。
查询角色的授权集合按精确列集校验：不重跑 `gateway_query_grants` 时启动校验以
`invalid execution query reader authority` 硬失败，控制面不启动；写角色缺少尝试列时
持久 abort 能力以 fail-soft 方式关闭，启动继续但不再接收新取消。独立查询角色仍保持只读，公开回执仍只暴露
`received` / `claimed` 两个既有状态；只读角色另可读取 `dispatch_outcome` 与
`dispatch_attempts`，便于运维查看末次结果与重试次数，它们不进入公开回执。候选同一
node/gateway 的进程必须共用宿主锁目录，
持有原进程锁直到所有在途发送退出；不能以 TTL 代替该前提。

自定义声音 TTS 的内部命令在 `TtsEffectiveParameters` 追加可选 `reference_text`。该字段是
前向兼容：**只有 custom 命令包含它**，builtin 命令保持旧版形状。旧网关对含未知字段的封闭
命令抛基类 `InvalidExecutionRequestError`；worker 在任何外发之前捕获它，按确定性未外发拒绝
落 `INVALID_EXECUTION_REQUEST`，不会静默回退 builtin，也不会保留容量。部署顺序必须先升级
execution gateway，再升级 backend/worker；回退时先停用自定义声音 TTS 或回退 backend，不得
保留“新 backend + 旧 gateway”的组合。

custom 命令缺少 `voice_material` 或 `reference_text`、参数形状不符，或旧网关不认识新字段时，
`validate_request` 在准备期抛 `InvalidExecutionRequestError`（`FileCommandInvalidError` 是其
子类）；`FileExecutionWorker.dispatch` 把它归为 `DispatchResult.REJECTED` 并记录
`INVALID_EXECUTION_REQUEST`，intent 终态为 `failed` / `invalid_execution_request` /
`not_required`、`dispatched_at` 为 `None`，不占用容量，也不需要停止证据。通过准备期后，
`stage_result` 在调用引擎前发现参考音频不是合法 WAV 形状、参考文本密度与片段时长不匹配或
`VoiceCloneRequest` 拒绝时，worker `_run` 捕获同一异常并调用 `_reject_without_quarantine`：
该阶段仍持有请求、尚未外发，终态同样是 `failed` / `invalid_execution_request` /
`not_required`。

### 终码与终态形状

每个由提交或恢复路径自动写入的 execution 终码只对应一种外发/占用形状。消费方只看
`error_code` 即可判定“是否可能已外发、是否仍占容量、是否需要协调”：

| `error_code` | 典型触发 | `execution_state` | `cleanup_state` | `dispatched_at` | 占用容量 | 需要协调 |
| --- | --- | --- | --- | --- | --- | --- |
| `invalid_execution_request` | 调用方结构无效；冻结请求与 intent 不符；准备期或阶段在调用引擎前证明内容无效；结果存储未配置 | `failed` | `not_required` | NULL | 否 | 否 |
| `lease_not_active` | 本地截止时间已过，worker 未外发 | `failed` | `not_required` | NULL | 否 | 否 |
| `policy_or_resource_disabled` | worker 未接受或队列已满；本地 guard 评估故障；本地命令文档读取失败 | `failed` | `not_required` | NULL | 否 | 否 |
| `gateway_barrier_fenced` | 入口屏障拒绝，未外发 | `failed` | `not_required` | NULL | 否 | 否 |
| `engine_unreachable` | 自身配置的引擎端点已被周期探针判为不可达，外发前即拒绝（什么都没发出） | `failed` | `not_required` | NULL | 否 | 否 |
| `engine_transport_unknown` | 外发后响应丢失；外发后本地异常；阶段运行期存储/网络故障（无法证明引擎前） | `unknown_quarantined` | `quarantined` | 外发时非空；崩溃窗口可为空 | 是 | 是 |
| `cancellation_unconfirmed` | 中止请求无法确认停止 | `unknown_quarantined` | `quarantined` | 同上 | 是 | 是 |
| `execution_cleanup_pending` | 引擎明确 4xx 拒绝；成功结果缺少可信停止证据 | `unknown_quarantined` | `quarantined` | 同上 | 是 | 是 |

`engine_unreachable` 只由「已落定的否定事实」触发：网关自己的周期探针（`GET /engine-reachability`
读的就是同一份事实）报 `reachable=false` 时，提交路径在**外发前**拒绝，执行以
`failed`/`not_required`、`dispatched_at=NULL`、零容量闭合，读者无需协调、可在事实转绿后重试。
事实缺失（探针未跑冷启动、读数为空）不是拒绝：那一刻没有反证，仍由真实调用给出终态。
这一条区分必须写死——「拿不到事实」与「拿到相反事实」在 `_unreachable_engine_fact()` 里是两个分支。

`engine_transport_unknown` 只属于“可能已外发且结果未知”的桶，不再承接任何本地未外发失败；
`invalid_execution_request` 只属于“确定未外发且容量已释放”的桶，不再用于已外发后的引擎拒绝。
domain 层以 `UNSENT_EXECUTION_ERROR_CODES` / `HELD_EXECUTION_ERROR_CODES` 与
`execution_terminal_shape()` 固定该映射；`mark_not_dispatched_failure`、
`MarkExecutionUnknown`、`DispatchOutcome` 与 `RecordExecutionObservation.apply` 在写入时拒绝
跨桶组合。该不变式是**写入时**约束，只对本次变更后的新写入成立；读路径不改写历史行。

历史行可能同时含旧组合。判别时不要只看 `error_code`，按以下顺序：

1. `execution_state` / `cleanup_state` 决定占用：`failed` / `not_required` 表示未外发且不占容量；
   `unknown_quarantined` / `quarantined` 表示可能已外发且占容量。
2. `dispatched_at` / `engine_request_id` 决定是否可能已外发；`unknown_quarantined` 的崩溃窗口
   也可能为空，因此不能把空外发时间当作“一定未外发”。
3. 只有 `cleanup_state = complete` 或已验证的停止证据表示已停止并释放；`stop_evidence_kind`
   的识别方法见下。

| 已知旧组合 | 实际分类 | 处理 |
| --- | --- | --- |
| `failed/not_required` + `engine_transport_unknown` | 确定性未外发（`dispatched_at=NULL`，不占容量） | 按 state 释放；不要因码名当作 held |
| `unknown_quarantined/quarantined` + `invalid_execution_request` | 可能已外发（占容量，需协调） | 按 state 协调；不要因码名直接释放 |

`RecordExecutionObservation.apply` 只接受 `failed` + 未外发码（且无外发时间/引擎请求）或
`unknown_quarantined` + held 码；`failed/complete`、`succeeded`、`aborted` 等带完成清理的终态
仍只能经 `record_stop` 写入。

`record_stop` 是独立的受信停止证据轴：它可以把一条已外发或外发时间未知的执行闭合为 `failed`
或 `complete`（含 `aborted` / `complete`），其 `error_code` 由停止事实提供者决定，不受上表
“未外发/已外发”码表约束。识别 `record_stop` 轴用 `cleanup_state = complete`，**不要**用
`stop_evidence_kind != none`：`execution_state_fields` 会把所有 `unknown_quarantined` 投影为
`unconfirmed_timeout`，使每条 held 行都非 `none`。若需进一步确认证据已验证，使用
`stop_evidence_kind` 的已验证集合（`engine_terminal_response`、`engine_abort_ack`、
`instance_terminated_by_controller`、`operator_verified_instance_terminated`），排除
`none` 与 `unconfirmed_timeout`。`tests/unit/gateway/test_submit_http.py` 对未验证 abort 断言
`unknown_quarantined` / `quarantined` / `unconfirmed_timeout`，正是该投影的契约映射。该例外不
适用于提交、观察或恢复自动写入的终态。

提交路由先用冻结请求校验 command 与 `command_digest` 一致，再按 `create_submit` 落唯一 intent，
之后才外发一次；重放返回原记录并标记 `idempotent_replay=true`，同一 intent 换命令为
`submit_intent_conflict`，摘要与正文不符为 `invalid_execution_request`。冻结请求只带输出上限与
采样率、不带输出流名，因此采样率非空时由网关按该 attempt 的身份派生唯一逻辑流名
（`{operation_id}.{attempt_id}`，超出契约长度时保留前缀并附摘要），使同一 attempt 的各阶段共用一条流。
中止路由发起有界中止，只在 adapter 亲自核对到“已停止且资源已释放”时才记 `aborted`/`complete`；
传输超时、断连、找不到或无从核对一律记 `unknown_quarantined`/`cancellation_unconfirmed` 并继续占用。
已终态的 intent 直接返回记录快照，不再询问引擎；属于其他 gateway/node 的执行为 404
`control_execution_not_found`，尝试与记录不符为 422，token 不符为 409。
未配置或注入引擎 adapter 时，两条路由都返回 503 `control_store_unavailable`（`retry_transaction`）
且不写任何行，避免把“本网关没有 adapter”读成已提交或已停止。启用文件执行配置时，组合根为
提交和中止路由装配文件执行 runtime；这不表示该 runtime 必然能确认引擎停止。

drain 只报告能被核对的事实。先按记录的 instance 身份核对 host/pool/gateway 与代次：代次或宿主
不符为 409 `instance_generation_mismatch`，低于本网关已封锁最低 token 或本地 floor 的 token 为
409 `stale_fencing_token`。通过后按该 instance 代次枚举本网关仍在途的 intent，分成
`submitting`、`executing`/`stopping` 与 `unknown_quarantined` 三桶；只有三桶全为零才报 `drained`
与 `safe_to_stop_instance=true`，有未确认停止一律 `quarantined` 且 `safe_to_stop_instance=false`，
其余为 `draining`。当前组合根没有引擎 abort adapter，因此 drain 一律只读：不写任何行、不停止
任何执行，也从不把在途工作称为可停止。注入 abort adapter 时才对**已发出过引擎请求**的在途 intent
逐个走有界 abort（复用中止路由的验证规则），没有引擎请求身份的 intent 不会被中止，因为不存在可
中止的身份；未确认的尝试只记 `unknown_quarantined`。无论哪条路径，drain 都不释放预算，
`max_drain_wait_ms` 只约束各次尝试的总预算，单次等待不超过冻结的 60 秒上界。

组件凭据独立于公开服务密钥和 controller 凭据；健康端点不把“控制面可用”解释为引擎或模型就绪。
传输 TLS、凭据分发与出站网络隔离仍由部署实现，本次 HTTP 测试不能证明这些资格。

默认只开放运营端点。以下设置必须成组显式提供，缺失其中一项、相对锁目录或沿用默认身份会在
配置阶段失败；不能通过临时随机目录启动同身份实例：

| 环境变量（均以 `SPEECHNEXUS_GATEWAY_` 开头） | 规则 |
| --- | --- |
| `NODE_ID`、`GATEWAY_ID` | 显式身份，符合冻结 Identifier；同身份候选实例遵守第 6.2 节宿主约束 |
| `COMPONENT_TOKEN` | 部署签发的非空专用 bearer secret；不写入响应、文档、日志或 Git |
| `INGRESS_LOCK_DIRECTORY` | 宿主本地绝对路径；候选容器挂载同一个目录；这里只保存进程锁，不传递业务内容 |
| `CONTROL_DATABASE_URL` | 已有必填项；使用迁移生成的非 owner gateway 角色，不使用管理角色 |
| `CONTROL_SCHEMA` | 默认 `speech`；隔离测试可指定已迁移的独立 schema |
| `CONTROL_TIMEOUT_SECONDS` | 默认 3 秒，最大 30 秒；入口等待和数据库事务分别有界 |

构造 app 不打开数据库池或取得进程锁。lifespan 启动后才装配一个 `GatewayIngress`、
`PostgresSubmissionLedger`、屏障服务与查询服务；同身份旧进程仍持锁时启动失败。
屏障/查询与提交/中止服务复用同一个 ingress 与 ledger，两组注入都必须各自成对提供，
且注入控制服务要求显式控制配置。关闭时先停止提供控制服务，
等待仍在使用进程 lease 的段退出，再释放锁与数据库池。启用后 `/readyz` 增加 `gateway_ingress`
检查；未启动或已关闭的控制服务不能给出屏障确认。

HTTP 请求/响应使用 `speechnexus_contracts.execution` 的生成类型和离线 schema。原始输入在
Pydantic 转换前验证，字符串 token、伪布尔、越界整数和未知字段不能被转换后放行；服务生成的
OpenAPI 同样取自契约 schema，保留范围、枚举、额外字段限制及错误恢复条件。
验证错误只返回固定描述，不序列化 input/context。已声明的成功和失败响应带 `X-Request-ID`。

本次集成原针对内部执行控制契约 `0.4.0.dev0`；当前版本以 `contracts/internal/execution-control.openapi.yaml` 为准。该契约包含屏障、执行查询与控制错误的 Python/TypeScript consumer 入口，
并重新生成绑定。引擎执行错误枚举保持原义；以下控制面错误不写入执行的 `error_code`：

| HTTP/code | retryable | recovery | 调用方行为 |
| --- | --- | --- | --- |
| 503 / `control_store_unavailable` | true | `retry_transaction` | 暂时无法排空入口或取得事务；可重试同一屏障请求，不得激活 owner |
| 503 / `control_outcome_unknown` | false | `query_original` | 普通自动重试停止；按原身份恢复。屏障可用完全相同 gateway/pool/owner/token 请求重新确认原最低值；这不重新提交任何引擎工作 |
| 503 / `control_reconciliation_required` | false | `reconcile` | 保留封锁与占用，协调权威状态，不确认接管 |
| 409 / `control_state_conflict` | false | `query_current_authority` | 读取当前 owner/屏障，不能以另一个证明覆盖原身份 |
| 404 / `control_execution_not_found` | false | `none` | 当前 gateway/node 没有原身份；不据此证明没有外发，更不能直接退预算或创建新执行 |

新增控制错误的恢复字段与 retryable 组合由 schema 约束。现有执行错误格式继续可读，增加的
控制码与可选 recovery 要求调用方更新至本版生成绑定；旧严格错误消费者不能假定可直接兼容。
401 表示凭据无效；422 表示字段或目标 gateway 不合法；409 保留 stale token、未过期 owner
不匹配和未完成 abort 等明确拒绝。错误响应不是成功屏障，不能据此释放预算。

## 8. 未知执行与只读恢复

进程可能在提交 intent 之后、记录外发结果之前崩溃。此时 `dispatched_at` 和
`engine_request_id` 仍为空，不能把“没有记录”解释为“没有执行”。

`ExecutionRecoveryLedger.mark_execution_unknown` 在 pool → submit 普通行锁后读取数据库时间，
调用共享领域规则，保存一个 unknown/quarantined 版本，保留全部身份、摘要、输出投影与既有外发事实。
观察时间不能晚于数据库时间或早于原事实；终态不能复活。同 submit/同原因重放返回原版本，
不刷新时间；异原因报 `idempotency_conflict/query_original`。观察时间只裁决新事实是否陈旧，
不是新建一份观察历史。本事务不改 A 的租约、quota、槽位或节点预算。

缺失外发时间时，只允许 `unknown_quarantined → aborted`，且必须有
`instance_terminated_by_controller` 或 `operator_verified_instance_terminated` 的停止、资源释放双证据。
观察时间不得早于 intent 创建；operator 仍须说明原因。`record_stop` 原子保存证据与终态，
保留空外发时间和空请求 ID，不补造一次 engine dispatch。engine abort/terminal ack 不适用这个分支。
证据生产者必须可信覆盖原 instance/generation 的整个生命周期；这些 schema 和合成测试不代替
第 6 节入口封锁、代际凭据及真实实例终止保证。

`ExecutionRecoveryService.sweep` 每批只枚举本网关、本网关节点的 unknown 执行，默认 50 条、
允许 1–500 条。先复用原身份的引擎观察规则，再校验整实例终止事实；没有双证据就保持隔离，
不重发执行、不改 A 的预算或租约。

扫描读取按不可变 `submit_intent_id` 递增的 keyset 页；本进程保留最后访问 ID，
空页只把下一轮游标重置到开头，不在同一轮追加第二批。调用方须复用同一个扫描服务；
服务重建从第一页开始，游标丢失不损坏事实或赋予执行权。有限记录集合中的长期未知前缀
不再阻挡后续可关闭记录；插入游标前方的新记录在绕回后被访问。并发用量更新不会移动 ID。
不通过修改 `updated_at`、version、租约或预算来调度；游标也不是持久高水位或新协调权威。
查询保留原数据库期限与只读事务，网络观察/来源调用不在数据库事务内。

每条记录开始访问时推进本地游标，因此某行观察或停止失败不会永久阻塞后续 ID。
枚举本身失败则没有可信候选，不推进游标；异常继续上抛，不能将未知当作成功。
同一服务只允许一轮扫描，重叠调用立即报运行错误、不排队；生命周期驱动须串行调用。
原生 API 本身不启动线程；默认网关组合根在有效恢复配置下启动单活周期驱动，
持续复用同一个服务和本地游标。缺配置保持原行为；启用方式与生命周期见下文。

`RecoverySweepReport` 的分类互斥：`observed` 表示原身份查询后已不再是 unknown；
`closed` 表示查询仍 unknown、但完整停止证明被原事务接受（含竞争后的相同证明重放）；
没有可用双证据的归入 `still_unknown`。三项之和严格等于 `examined`。
`GENERATED` 区间追加可以提高 version 而保持 unknown，不据此额外增加 `observed`；
既有用量投影必须保留，不能在完成停止记录后因重复计数抛错。
旧版反证、501条前缀单元和双库实际并发证据见
[恢复扫描公平轮转与互斥计数](../archive/audits/2026-10-24-b01-recovery-progress.md)。

### 默认进程的自动恢复配置与生命周期

原控制设置启用后，再成对设置 `SPEECHNEXUS_GATEWAY_RECOVERY_CONFIG_FILE`
（绝对私有文件路径）和 `SPEECHNEXUS_GATEWAY_RECOVERY_NODE_COMPONENT_TOKEN`
（独立节点凭据，不复用网关凭据），启动时自动装配来源和周期驱动。缺少二者保持原行为；
半配置、无控制身份或非法配置拒绝启动，不先获取数据库或入口锁。

[私有机器配置](../../contracts/internal/gateway-recovery.schema.json)版本1.0.0，
以`gateway_recovery` profile由原流水线生成Python/TS类型与非强制转换校验器。
全部字段显式提供，不插入默认值；node/gateway身份沿用原控制设置，不允许文件覆盖。
示例使用部署示意路径，不包含凭据：

```json
{
  "schema_version": "1",
  "node": {
    "address": "127.0.0.1",
    "port": 8443,
    "tls_ca_file": "/run/secrets/node-ca.pem"
  },
  "bindings": [
    {
      "pool_id": "tts-realtime",
      "binding_revision_id": "binding-demo",
      "approved_template_id": "template-demo",
      "manifest_id": "manifest-demo",
      "config_digest": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    }
  ],
  "scan_interval_seconds": 5,
  "batch_size": 50,
  "request_timeout_seconds": 3,
  "pass_budget_seconds": 10
}
```

来源沿用原私网IP/TLS、不可变绑定、同池token及时间校验，不接受DNS、代理或重定向。
配置与CA分别按契约的512KiB/1MiB上限读取regular file，允许Secret卷符号链接；
非阻塞打开避免FIFO卡住启动。重复JSON键、非有限数、额外字段、无效CA和歧义binding key
在激活前拒绝。错误只报固定文本，不包含文件路径、凭据或原异常正文。
配置只在启动时读取；轮换证书、凭据或绑定后重启进程。

恢复服务依赖窄`ExecutionRecoveryQuery`端口。原真实引擎观察服务仍符合接口；
默认组合根使用`ExecutionQueryService.query`复用HTTP查询的ownership/scope规则，
只读原事实，不创建假引擎或重发执行。停止证据仍沿用原`record_stop`事务，预算仍由A裁决。

每轮结束后用Event等待interval；单线程逐行检查停止标志与monotonic pass budget，
停止前未访问的候选不推进游标、不计入报告。pass budget只限制开始后续记录，
不是整轮硬期限：已开始的一条记录会在原数据库/入口/TLS各自的有界调用结束后完成。
异常保留unknown，固定安全日志后等待下一轮，不能把失败报为成功恢复。

停机顺序是设置停止标志、join恢复线程、关数据库pool、释放进程ownership；
不能join超时后丢下写线程继续释放锁。join/pool/ownership关闭由同一个同步清理任务执行，
异步lifespan即使被连续取消，也必须等清理结束后才传播取消信号；不能在取消的finally中
跳过join直接关资源。configured driver未存活时现有`gateway_ingress`
readiness失败，不新增运营DTO。循环存活不证明来源可用、实例ready或模型资格，
来源离线或无停止证据时执行仍保持unknown/占用。默认Compose仍未启用这些控制设置。
真实默认网关进程SIGKILL/重启、TLS/SQLite节点、半证据/坏凭据及A释放联调见
[本轮实测](../archive/audits/2026-10-24-b01-default-recovery-driver.md)。

一份实例终止事实可能覆盖多条执行，源 `InstanceTerminationEvidence.evidence_id` 标识这次物理
终止事件；`execution_stop_evidence.evidence_id` 则标识这份事实对某条执行的应用，必须逐执行唯一。
领域转换使用 `stop-instance-` 加 SHA-256 十六进制摘要，摘要输入为 RFC 8785 规范 JSON
`["whole-instance-stop/v1", source_evidence_id, submit_intent_id]`。同一事件、同一执行在分批或服务
重建后得到相同 ID，不同执行得到不同 ID；保留源 `evidence_digest`、观察时间、类型与原因，
生成 ID 不增加任何停止事实。同源身份的证明内容发生变化仍由不可变证据检查拒绝。
数据库唯一约束保持原样；已关闭的历史执行沿用既有证据 ID，扫描不改写这些终态。

`ExecutionQueryPort.query_outcome(submit_intent_id)` 返回原 `ExecutionSnapshot`，空身份返回 None；
快照的 `response()` 对应协调契约 submit 分支的 `kind=execution`。认证 GET 仅返回其 execution
投影，只接受当前 gateway/node 的记录。它不提交、观察、重试引擎，也不协调执行。
存储读取失败为 503，不能转为 404。默认组合根另建仅 SELECT 的独立 reader 池，
必须显式配置 `SPEECHNEXUS_GATEWAY_CONTROL_QUERY_DATABASE_URL`；缺少配置或权限闭包
核验失败时拒绝启动，不回退 writer/owner。查询在一次 `REPEATABLE READ READ ONLY`
快照内有界读取并校验完整原命令、身份、摘要和取消收据，不向回执或日志返回私有正文。
合法原文删除报告 `document_state=redacted`，保留原摘要而不声称重验已删除内容。
默认 `application/json` 保留旧封闭响应；同一路由显式使用
`Accept: application/vnd.speechnexus.execution-recovery.v1+json` 才返回必需的
`abort_recovery`（客户端 `query_abort_recovery`）。旧表示未观测；新表示的
`receipt=null` 仅证明该快照无
原取消收据；`received/claimed` 均不是停止、无执行或释放证明。其摘要与时间规则见
[机器契约](../../contracts/internal/execution-control.openapi.yaml)；部署权限、ACL影响和
回退见[运行手册](../operations/compose-minimal.md#6-创建非-owner-运行角色与最小授权)。
查询不返回内部 staging key；
仅有 staging key 不足以生成完整制品引用。输出水位读取既有 `generated_pcm_samples` 持久投影，
追加事务已由第 11 节实现；水位不代表完整区间用量或真实计量采集器取得资格。unknown 的 wire marker 为
`unconfirmed_timeout`，不创建假停止证据行。
已有生成样本的记录不能被解释成 `failed/not_required`；读取这种矛盾事实要求
`reconciliation_required/reconcile`，不能对外给出“从未外发、无需清理”的结论。

0.4 的兼容变化是空外发时间的整实例中止分支，以及新的 404 控制码。
`SubmitExecutionResponse.stop_evidence_kind` 通常可选，但上述中止重放必须携带；
旧严格消费者会拒绝这一状态组合，生产者和消费者必须同步升级生成绑定与正负例。
公开语音契约不变，也不改写已有执行记录。

### 实时 ASR 准备和开流

Backend 从原准入恢复 preview 和 review 的阶段租约、角色、资源版本和有效 ASR 参数，生成每阶段固定提交 ID 与
完整命令。实时 ASR v1 的命令固定使用 `temperature=0`、`prompt=null`、JSON 响应和空时间戳粒度。
组件认证入口 `POST /internal/v1/executions/realtime/prepare` 复用原提交事务，核对当前 Gateway owner、
租约和连接流身份。成功响应包含原提交回执。响应未知时按原 ID 查询；精确重放沿用同一记录。

认领时按原提交重新核验 fencing、流 epoch、关闭和 abort 收据，追加一次认领。Gateway 从原准入投影读取 PCM 描述、
样本额度、段上限、时限和阶段角色。投影以原准入摘要和原 Job 摘要为准，列级授权只包含供流处理使用的标量。

内部入口 `/internal/v1/executions/realtime/stream` 使用 WSS 和组件 Bearer，在原租约绑定的处理器就绪后返回 `stream.opened`。
ASR review 和 preview 各用自己的流与 SNX1 连续样本时钟。两种流都在接收和出字前复核认领、关闭、abort、代次和租约。
结果未知时关闭流，原身份继续持有待协调的执行和预算。发布时随迁移重放 Gateway 的列级授权。

`SPEECHNEXUS_GATEWAY_REALTIME_ASR_ENDPOINT_FILE` 装配 review，`SPEECHNEXUS_GATEWAY_REALTIME_ASR_PREVIEW_ENDPOINT_FILE`
装配 preview。两者使用由 Gateway 运行用户拥有的绝对私有路径，包含控制器分配给对应 `asr-realtime` 实例代次的端点和凭据。
识别器检查已准入的宿主、Gateway、池、实例、代次与绑定版本，并验证每个原生响应的请求身份。
单声道 PCM 在有界内存中转为 16 kHz WAV。

- Review 读取已 commit 的精确 PCM 区间，按序返回该段的预览修订和唯一结果。
- Preview 从开放段产生前缀修订。首窗和后续增长按原准入的 `preview_interval_ms` 计算，每次最多执行一个前缀请求。
  `stream.asr.preview.reset` 校验当前段序号与已接受水位，推进段序号、释放开放前缀并保持绝对样本位置。
  迟到的旧段文本在输出前丢弃，原生终态仍计入原请求。段最终结果由 review 发布。

实时受管实例的首次就绪与续证携带原意图中的 `instance_id` 查询私有网关。同池端点按配置实例精确匹配，
网关对缺失或歧义目标返回 `503`。只有一个端点的池支持省略实例 ID。

每个阶段的首段在原提交持锁时记录执行状态。每段在同一 PostgreSQL 权威追加原样本区间、PCM 摘要、有效参数与原生
请求 ID 后才外发。入口锁覆盖提交段意图到原生 HTTP 响应头的有界握手，之后释放入口锁并读取响应流。
同一段只有一次外发许可，上一段缺匹配终态时保留待协调状态。段账本保留摘要、关联身份和终态元数据，实时 PCM
和转写留在内存。

收到 `stream.close` 后，内网传输立即停止接收输入和发布结果。`drain` 让已经接收的段在原期限内读完原生响应。
Gateway 的关闭巡检从持久的会话关闭或中止回执恢复阶段，在原准入、租约和提交锁内验证完整的原生请求账本。
全部请求都有匹配终态时，追加一条阶段停止证据。已准备且从未外发的阶段写入 `failed/not_required`。
缺失或错配的原生答复保留占用。已隔离租约沿用可信整实例停止证据。

Backend 的实时回收进程按原租约释放预算。配方的全部阶段和 attempt quota 释放后，会话记录进入 `closed`。

[内部执行控制契约](../../contracts/internal/execution-control.openapi.yaml) ·
[内部流契约](../../contracts/internal/execution-stream.schema.json) ·
[集群角色与授权](../../deploy/cluster/README.md#部序)

### 实时 TTS 准备和开流

实时 TTS 通过同一个 prepare 与 WSS 入口运行。Backend 原准入的 `tts_talker` 阶段使用
`input_kind=text`、空 PCM 输入和 24 kHz 单声道 PCM16LE 输出。Gateway 核对原提交、流 epoch、
租约与 fencing 后认领，按准入限制发放初始字符额度与输出样本额度。

`SPEECHNEXUS_GATEWAY_REALTIME_TTS_CONFIG_FILE` 指向由 Gateway 用户拥有的绝对私有文件。
文件使用 `protocol=realtime_tts_v1`，固定 `controlled_endpoint_file`、`tts_policy` 与
`builtin_voice_binding`。端点文件使用 `vllm_api_key_v1`，目标属于 `tts-realtime`，包含同一部署的
宿主、Gateway、实例、代次和绑定。安装的合成策略使用 CustomVoice、24 kHz PCM 与固定速度 1.0；
映射的 native speaker 须与策略一致。组件认证 GET
`/internal/v1/tts-configuration-evidence?pool_id=tts-realtime` 返回该 lane 的配置证据，
调用方应核对期望的绑定、Gateway、实例与代次。省略 `pool_id` 选择文件 TTS。

每个 append、commit 和 finish 的命令摘要与原 ACK 水位在原提交权限下持久写入，再回 ACK。
文本使用 Unicode 码点，旧命令精确重放返回原水位，冲突或跳号拒绝。ACK 回执表保存摘要和水位。
实际合成只消费冻结的文本后缀，每个单元沿用原发送许可及独立的 native 完成事实。

生成样本先进入原输出区间账本，随后按协商的消息上限分为连续 SNX1 PCM 帧。接收方通过
`stream.output.ack` 提供已消费的排他样本位置和绝对额度。所有已排程单元完成且对端确认最后一个
帧后，Gateway 先记录原 finish 序号和对端累计确认的样本位置，再以 WebSocket 1000 结束媒体传输。

Gateway 原生适配器可向同一受管实例代次读取[原单元退役状态](../../contracts/internal/realtime-tts-engine.openapi.yaml)。
请求沿用发送时的受控端点和代次凭据。响应须回显原单元、通过私有契约校验且禁止缓存。
Gateway 在事务外读取，随后在原准入和提交锁内核对单元许可与实例代次。只持久追加确认退役的事实；
查询失败、错代次和仍在途均保留原占用。已确认的单元可在进程重启后继续参与核对。

持久关闭阻止发放新许可。Gateway 在原锁序内核对全部许可，只有每个原单元均已退役才记录阶段停止证据。
`drain` 成功还要求原 finish、对端确认的 PCM 水位与全部 native done 样本相符。已中止的阶段凭完整退役事实关闭为
`aborted`。Backend 以原租约核对停止证据并独立归还预算。仍缺单元退役证据时，已验证的整实例停止可通过原恢复路径结算。

## 9. `record_execution_observation`

提交服务已将外发后的状态保存和迟到 executing 对账迁到本端口。事务外取得引擎观察，
事务内按 pool → submit 普通行锁重读原事实，再取数据库时间并执行共享领域裁决；
没有引擎、HTTP、对象写入或预算修改。数据库与 fake 共用 `RecordExecutionObservation`，
没有新增表、存储过程、触发器或专门的观察历史。

- 完整冻结身份必须相等，包括原 generation、token、binding/policy/voice revision、
  command digest、deadline 与输出边界。采样数与输出流只能沿用持久投影，不能借观察修改计量；
  staging 发布也不属于此端口。数据库读取仅把 staging key 转为“已有 staging”事实，不暴露路径。
- 必须命中 `expected_version`。改变事实只增加一个版本，以锁后的数据库时间更新；
  同版本的相同事实即使观察时间较新也不写心跳版本。旧版本返回
  `version_conflict/query_current_authority`，不能通过语义相似绕过版本守卫。
- 观察时间不得早于已记录事实或晚于数据库时间；真实外发时间必须在 intent 创建与观察之间。
  已有 request ID、外发时间不可改写。迟到 executing 不能撤销 stopping，终态不能复活；
  普通状态响应不能伪装停止与释放证据，成功、中止及有清理的失败仍经 `record_stop`。
- `failed/not_required` 只从 submitting 产生，并同时要求无外发时间、无 engine request ID、
  无持久 staging、无生成样本及任何已记输出区间。unknown 不能据此解除隔离。该事实允许 A 后续裁决，
  本事务不归还 A 的任何预算。
- 提交确认丢失返回 unknown/query_original，不自动重写。先读取原 submit；重发旧版本会冲突。
  `query_outcome` 给出当前事实，不据此声称某个更早的请求已提交或回滚。

受信 `ExecutionObservationBoundary` 消费已有协调机器契约，验证后转换成独立领域对象；
返回完整、经同源校验的 `TransactionResult` 与 `ExecutionSnapshot`。音频观察须携带与原记录
匹配的完整 output watermark，非音频使用 null；该要求用于冻结关系核对，不产生区间计量。
边界拒绝非空 staging artifact 发布输入。观察服务与提交服务均核对本 gateway/node，
不能凭另一个节点的记录调用本节点引擎。没有新增HTTP观察路由；默认恢复循环只读原事实，
不会凭空获得引擎观察能力。

`EngineObservation` 可携带可信的原外发时间。崩溃记录没有外发时间、引擎又未提供实际时间时，
即使 status=executing 也继续 unknown；不能用“本次查询时间”补造 dispatch。
已有真实外发时间时仍可对账原请求，始终不再次 dispatch。
新增 Python 协调入口与 Python/TypeScript 正负例复用原 `0.4.0.dev0` 状态协议，不改变公开语音协议。

## 10. `redact_execution_command`

本端口已实现原生领域/应用/PG 事务与受信契约边界；它不实现完整删除计划、依赖确认、
删除账本重放或对象删除。入口必须注入 `ExecutionCommandDeletionAuthorizer`：
由服务端删除协调器先核验权威删除任务、确认范围和固定依赖，并在已接受的持久删除范围内
阻断新引用/执行，才签发绑定完整执行身份及确切请求的 `AuthorizedCommandRedaction`。
该值对象不是密码学凭据，不能从客户端 DTO 直接构造来替代授权。内部 `deletion_job_id` 是清理许可关联字段，不将公开删除资源定义为推理 Job。
仓库未提供默认 authorizer，组合根不装配本端口，HTTP 未暴露此操作；
A 的真实删除协调器仍待交付。测试使用明确命名的合成 authorizer。

授权检查在数据库事务外完成，不在事务中等待外部服务。随后按 pool → lease → submit
普通行锁重读完整执行身份及租约状态，锁后取数据库时间：

1. 只有 terminal + cleanup complete/not_required，且 A 已将原 lease 置为 released，才可清除正文。
   停止证据不能代替 lease release，released 也不能代替执行清理。B 不归还或改写任何预算。
2. 首次清理必须命中 `expected_version`，并确认尚无 tombstone。只将 `request_document`
   置空，同事务写 `command_redacted_at_us`、内部 `deletion_job_id`、证据摘要、更新时间和一个新版本。
   完整执行身份、原 request/command digest、输出边界、计量、停止证据与历史保留。
3. 同 `deletion_job_id` / 证据摘要重放返回原 tombstone，先识别已提交事实，不因旧版本拒绝原重放，
   不重写时间/版本。不同 `deletion_job_id` 或证据摘要返回 idempotency_conflict/query_original；
   尚未清理的版本冲突返回 version_conflict/query_current_authority。
4. 提交确认丢失仅报告 unknown/query_original，adapter 不自动重写。原执行查询给出当前
   执行状态及版本，不投影私有正文或删除 tombstone，也不能独自证明哪次清理已提交。
   协调器查询后可用原许可作显式幂等确认；只有匹配 tombstone 的重放才确认原删除事实。
   已清理执行的提交重放仍只返回原执行，不能再次 dispatch。

机器结果沿用既有完整 `TransactionResult` + `FactSnapshot`：
`fact_id` 为原 submit identity，`request_digest` 为原规范执行请求摘要，保留执行追溯；
不把它改成 ExecutionSnapshot，也不扩展字段发布内部删除许可。原生结果额外携带匹配的
不可变 tombstone 供受信协调使用。观察与清理边界复用统一错误/恢复映射，
分别产生契约要求的具名快照。没有新增表、迁移、触发器、存储过程或预算权威。

## 11. `append_interval` 与原区间查询

输出区间账本由 B 唯一写入；A 的业务额度和结算应消费这些生成事实，不再创建一份 PCM 账本。
当前 A 的完整用量消费链仍需联调，不能把账本已实现当作用量结算已接入。
`OutputIntervalBoundary` 消费既有协调契约，事务前只读定位并核对本 gateway/node；
事务内重核对完整冻结执行身份，按 pool → submit → output_stream_heads 普通行锁，
在整条 `(operation, attempt, output_stream, meter_kind)` 上检查全部重叠，再追加不可变区间。
不同 submit/stage，乃至不同 pool 的同一逻辑流都共用这行流权威锁。
这里没有进程内全局协调、GiST、触发器、存储过程或新表/迁移。

- 区间为 canonical PCM 样本坐标 `[sample_start,sample_end)`，不是毫秒或传输包字节。
  范围必须正长、非负且不超过 JSON safe integer；采样率、流身份及硬输出上限必须匹配原执行。
  同 ID 的完整请求相同才可重放；新 ID 即使范围完全相同也按重叠拒绝。相邻、空隙和乱序合法。
- generated 追加与该 submit 的 `generated_pcm_samples=max(old,end)`、一个新版本和锁后数据库时间
  同事务提交；任一步失败整体回滚。水位只表示已见最大位置：`[0,100)` 与 `[200,300)` 的
  水位为 300，实际生成消耗为 200 样本。A 必须按 generated 区间长度求和，不能按水位或各 stage
  水位相加结算。不同 attempt 实际重新生成仍是消耗。
- delivered/played 独立记录诊断，不推进生成水位，不回退已生成消耗，也不代替停止/释放证据。
  任意已记输出区间都会阻止后续声称“从未外发、not_required”，即使生成区间因乱序尚未到达。
  该存在性事实从账本按原流键读取，不新增一份标量权威或公开字段；首次 INSERT 也不能预填它。
- 迟到的生成事实可在已有完整停止证据的终态补记，不复活执行、不改停止证据或归还预算。
  已确认从未外发的失败不能接受新的输出事实；返回 execution_cleanup_pending/reconcile。
  越硬上限或逻辑流重叠也要求协调，不能伪造停止或改写旧区间来让计量继续。

`append_interval` 和 `query_outcome(target.kind=interval)` 返回完整 `TransactionResult/FactSnapshot`；
`fact_id` 是原 interval ID，摘要是完整规范 append 请求的 SHA-256，可由不可变区间与冻结流采样率重建。
区间没有独立版本，结果不编造 version。查询可核对请求摘要，只读原身份，不锁行、不调用引擎，
不修改区间、执行版本或预算。读不到本 gateway/node 的原事实时返回既有
unknown/outcome_unknown/query_original，不能推断早前写入已回滚或授权重新生成；
数据库读取失败也不能冒充“没有事实”。提交确认丢失时 adapter 不自动重复写入。

Python/TS 共用请求、完整结果及未知恢复样例；JSON Schema 接受的整数数值在验证后映射为 domain int，
wire 输入保持原样。输入中的布尔、数字字符串、额外权威字段仍按源 schema 拒绝。
此处只提供受信原生事务，不开放浏览器/HTTP 计量入口，也不把任意客户端播放报告当作可信生成事实。
真实引擎输出、网络交付/播放采集、A 的用量消费与资格负载仍需后续联调。

按 ADR 0007 对旧计量用例作本分项映射：

| 旧检查 | 当前执行位置与证据 | 边界变化 |
| --- | --- | --- |
| `test_output_intervals_are_non_overlapping_and_identity_bound` 的重叠、相邻、流/执行/采样率、硬上限、水位与历史保护 | `OutputIntervalRecord`、流锁事务；`test_gateway_output_intervals.py`、`test_output_intervals.py`，配合观察与首次创建守卫测试 | 仍保留业务不变量；同 meter 全流串行，运行角色禁止历史 UPDATE/DELETE |
| 同用例中 raw SQL 触发器/GiST 抛错、管理员不能直改水位等机制断言 | ADR 0006 的受控事务与最小列权限替代；观察端口拒绝改写计量，只有专用追加端口推进水位 | 不要求数据库独立拦截所有绕过应用的跨表违例，不复制旧触发器 |
| `test_output_ceiling_cannot_be_introduced_after_generated_output` | 上限在 create_submit 冻结；观察/计量均核对完整原身份，不能迟引入/改上限，native/fake 与双库正负例 | 冻结早于输出，旧 nullable→set 的管理员 DML 路径不再是产品入口 |

本表仅完成输出分项映射；其他旧用例仍需逐项分类与验收，退出条件尚未全部满足，旧门禁继续过渡保留。

## 12. 提交、停止、未知与屏障的具名结果边界

`ExecutionFactBoundary`（`interfaces.submit_transactions`）是这三个事务的受信进程内入口：
它不开 HTTP 路由、不授予外发权限，调用方拿到冻结的完整 `TransactionResult` —— outcome、
稳定错误码、恢复提示、版本与 `ExecutionSnapshot` —— 而不是领域异常。它与认证 HTTP 提交共用
`interfaces.execution_payloads` 里同一份冻结请求翻译，因此两条入口拒绝同样的值；命令中的
`output_stream_id` 由命令显式给出（HTTP 入口没有该字段时按 attempt 身份派生），采样率非空时必须存在。

重复同一事务报 `replayed` 并返回原事实，不改写时间与版本；同一 intent 换命令、已终态执行被降级为
unknown、对不存在的执行报事实，分别是 `submit_intent_conflict`、`execution_cleanup_pending`
（`reconcile`）与 `invalid_execution_request`。版本只在新事实写入时前进，所以“版本未变”就是原重放。
停止事实仍只追加、仍不释放任何预算，未知转换仍保留全部身份与占用。

`GatewayBarrierBoundary`（`interfaces/barrier_transactions`）是 `seal_barrier` 的具名入口：命令携带
请求接管的 authority、网关自己观察到的屏障和该次封锁的证明摘要。它先只读地取回持久事实
（`BarrierLedger.get_barrier`：不加锁、不校验可能已经过期的 authority），同一 gateway/pool 且最低
token 与证明都相同时报 `replayed` 并返回原证明；否则才经入口锁执行一次真实封锁
（`abort_in_flight=false`，只枚举与对账）。因此 owner 被替换后重放原命令仍返回原事实，更高的
最低值写下一个版本，低于已记录最低值是 `stale_fencing_token`，同一最低值换一份证明是
`idempotency_conflict`（`query_current_authority`）。命令里只有最低 token 与证明摘要是持久事实：
inventory 与观察时间是每次响应的新鲜观测，`barrier.enforced_at` 等其余字段是调用方报告，不写进事实。

## 13. 未交付与已知缺口

- 提交、停止、未知、屏障、观察、清理与区间事务都已返回完整具名 TransactionResult；
  真实计量采集器、A 用量消费与资格验证仍待接入；
  命令正文清理事务已有，真实删除协调器与许可签发仍待接入；
  unknown 事务、submit 查询分支与受信恢复扫描（`ExecutionRecoveryService`）已有，
  固定TLS整实例来源和默认进程周期驱动已接入；真实引擎故障、完整调度/计量仍待。
  `seal_barrier` 的应用入口、持久事务与认证 HTTP 已有，提交与中止路由也已服务，
  实例 drain 路由也已服务（当前组合根只报告、不停止），
  文件 ASR/TTS dispatch 可按显式私有配置装配，但这不代表所有引擎或批量 abort 能力均已交付。提交事务现在按持久实例状态、代次水位、
  实例已接受最高 token 与存储时钟拒绝不合格的提交（含非 `ready` 与已过期租约），
  因此"排空中不再接受新提交"已有落库证据；仍缺的是对**已外发**请求按代次拒绝或中止的
  引擎侧保证，它需要尚不存在的引擎执行协议；
  在没有 adapter 的组合根里两条引擎路由只返回可重试的不可用，不产生任何执行事实。
  最小 Compose 已配置组件凭据和宿主锁目录；它不因此证明跨节点 fencing、真实停止或故障接管资格。
- PostgreSQL 已验证并发停止、真实 pool 行锁等待与回滚；InnoDB 使用相同 SQL/领域规则的
  测试 adapter 验证迁移意图，不形成产品 MySQL 支持。数据库连接配置、时钟与异常分类仍在 adapter 内。
  取消回执的双库 oracle 见第 14 节：PostgreSQL 已实测，InnoDB 侧因本机没有可用的 MySQL 实例
  **未实测**，MySQL 分支的 DDL 与授权同样未执行过。
- 外发结果计数没有 Prometheus / OpenTelemetry exporter，只有结构化日志与持久列两个出口；
  进程内计数随重启清零，跨重启的权威计数需要读 `gateway_abort_intents`。要接入抓取端点，
  必须先解冻服务面路径集合。
- 节点检查点/TLS来源、合成daemon与真实网关进程已验证原停止事务和A独立释放；
  这些不证明真实引擎故障、跨节点屏障、实际abort或物理GPU停止资格。
- 提交入口已服务并通过真实 PG 集成测试，截止时间与运行资格校验已落进该事务并用存储时钟
  验证。文件 ASR/TTS 可按配置接入引擎；[真实 ASR 实验](../archive/audits/2026-10-25-b03-default-real-asr-probe.md)
  提供固定版本的外发证据。没有引擎 adapter 时入口只会拒绝；这些证据不等于生产执行链路就绪。
- 提交事务与生产协调实现的参考/fixture 语义存在一处已知差异：身份字段与租约不一致时，
  网关按其 HTTP 边界冻结的映射报 `invalid_execution_request`，fixture oracle 报
  `submit_intent_conflict`。两侧的截止时间与运行资格判定已一致；错误码对齐需与 A 一起
  确认消费者映射后再改，不能单方面放宽任一侧。
- 文件 lane 的成功终态已实现（见第 5 节）：固定回执登记后，由 adapter 的引擎终态事实经
  `record_stop` 关闭。仍未覆盖：回执提交与停止提交之间进程退出时，记录保持占用，恢复只按
  整实例终止证据闭合而不是补推成功；整段没有引擎请求的执行没有终态事实，因此不会 `succeeded`；
  A 的预算归还仍是其独立事务。该单元原验证使用脚本化识别与合成媒体；后续
  [真实 ASR 停止结算联验](../archive/audits/2026-10-25-b03-real-stop-settlement.md)提供了有限实例证据，
  其准入使用 fixture，不能代替真实故障、单请求停止或完整公开消费资格。
- 终码仍承载多个本地原因：`policy_or_resource_disabled` 同时覆盖 worker 关闭/队列满、本地
  guard 评估故障与命令文档读取失败；`invalid_execution_request` 同时覆盖调用方结构无效、
  冻结请求不符、阶段未配置与阶段在引擎前证明内容无效；`lease_not_active` 表示本地 deadline
  已过。消费方目前只能据此判定“是否可能外发/是否占容量/是否需协调”，不能从码区分具体原因。
  若运维需要细分，应在后续卡新增原因维度或专用码，不在本片扩枚举。

## 14. 验证

```sh
# 需要隔离 PG、MySQL 和本机 MinIO；先按 tests/integration/README.md 配置
# SPEECHNEXUS_TEST_MINIO_ENDPOINT、SPEECHNEXUS_TEST_MINIO_ACCESS_KEY 和
# SPEECHNEXUS_TEST_MINIO_SECRET_KEY。缺少前置条件不算通过。
SPEECHNEXUS_TEST_DATABASE_URL=… SPEECHNEXUS_TEST_MYSQL_URL=… \
  uv run pytest -m integration tests/integration/test_gateway_submit_ledger.py \
    tests/integration/test_gateway_submit_http.py \
    tests/integration/test_gateway_fact_transactions.py \
    tests/integration/test_gateway_barrier_transactions.py \
    tests/integration/test_gateway_stop_evidence.py tests/integration/test_gateway_barrier.py \
    tests/integration/test_gateway_recovery.py tests/integration/test_gateway_observation.py \
    tests/integration/test_gateway_recovery_sweep.py \
    tests/integration/test_gateway_command_redaction.py \
    tests/integration/test_gateway_output_intervals.py \
    tests/integration/test_gateway_barrier_http.py tests/integration/test_gateway_drain_http.py \
    tests/integration/test_gateway_abort_ledger.py \
    tests/integration/test_gateway_file_worker.py \
    tests/integration/test_gateway_default_file_asr.py -q
uv run pytest -m "not integration" -q
uv run ruff format --check . && uv run ruff check . && uv run mypy && uv run lint-imports
```

### 取消 / 中止路径的双库覆盖

`test_gateway_abort_ledger.py` 是这条链路的共享 oracle，用同一组产品 SQL 与领域规则在两个引擎上运行，
共九个场景：接收与精确重放、origin 固化、单租约互斥、未裁决退避以数据库时钟为起点、已裁决终态、
尝试用尽后的 `exhausted`、due 队列推进并返回记录时的 origin、回执与权威不一致按冲突失败、
约束真的拒绝坏写入（词表外 outcome、缺尝试组的 outcome、早于接收的派发时间）、以及 gateway 角色
不能改写回执记录的身份。PostgreSQL 走 `PostgresSubmissionLedger` 与非 owner gateway 角色；InnoDB 走
`tests/support/gateway_database.py` 的 `MySQLSubmissionLedger`（测试用 DB-API 装配，不是产品适配器）。
`tests/integration/test_coordination_foundation.py` 的 MySQL 分支创建 `gateway_abort_intents`
（0036 的尝试列与 `next_check_at_us`），并按 `gateway_abort_grants` 的同一列集授权：读与插入整表、
UPDATE 只给尝试列（列清单从产品授权文本里取，两侧不会各写一份）。InnoDB 不接受列级 CHECK 引用
其他列（错误 3813），因此 `dispatched_at_us >= received_at_us` 在该分支改为具名表级约束
`gateway_abort_dispatched_after_received_check`，语义不变；其余内联 CHECK 都只看本列。

需要 MySQL 的用例就是这一个共享模块。HTTP 与迁移层用例
（`test_gateway_submit_http.py`、`test_gateway_drain_http.py`、`test_binding_disable_gateway_http_pg.py`、
`test_abort_receive_pg.py`、`test_execution_abort_reader_pg.py`、`test_binding_disable_migration_pg.py`）
只跑 PostgreSQL：它们的装配面是 `PostgresSubmissionLedger`、psycopg 连接和 alembic 迁移链，
InnoDB 既没有产品适配器也没有迁移链。这些文件里的 `parametrize("database", ["postgresql"])` 是适配器事实，
不再兼作“InnoDB 无需覆盖”的假设；共享行为由上面的 oracle 承担。

当前证据边界：本机隔离 PostgreSQL 上该 oracle 与取消用例全部通过；本机没有可达的 InnoDB 实例
（127.0.0.1:55434 无服务），MySQL 侧为**未实测**。两个 DSN 都配置时 `make integration-test` 会运行
该 oracle；单库结果不能报为双库验收。该模块用严格的双 DSN fixture：只配 PG 时两个参数都会失败，
要只跑 PostgreSQL 的一半，需把 `SPEECHNEXUS_TEST_MYSQL_URL` 显式设成任意值（不可达亦可）并用
`-k "not mysql"` 限定：

```sh
SPEECHNEXUS_TEST_DATABASE_URL=postgresql:///sn_profile_it \
  SPEECHNEXUS_TEST_MYSQL_URL=mysql://root:unused@127.0.0.1:1/ \
  uv run pytest tests/integration/test_gateway_abort_ledger.py -k "not mysql" -q
```

`test_gateway_submit_ledger.py` 在真实 PostgreSQL 上、以非 owner 的 gateway 角色运行：创建后
重放不产生第二行也不再外发；新进程（新池）读回同一 intent；执行观察的版本守卫拒绝陈旧写入；
封屏障/非活动租约/未知租约/流采样率冲突各自拒绝；两 stage 共享一条流权威行；无音频阶段不建流、
无上限；管理员改坏 `sample_rate_hz` 后读取报 `reconciliation_required`；同一连接上建同名临时表后，无限定名的读取
仍解析到权威表；另一个连接持有池行时提交事务真实等待该行锁，释放后才提交。InnoDB 分支按设计跳过（adapter 是 PostgreSQL 专用），不构成
MySQL 支持承诺。


`test_gateway_stop_evidence.py` 的共享场景在 PG/InnoDB 两库运行：四类证据、成功/失败矩阵、
完整重放冲突、不完整/未来证据拒绝、证据 ID 不可跨执行复用、未知执行中止、终态不可复活、
伪造无证据终态读取拒绝、并发相同/冲突请求与故障注入整体回滚，且逐项核对 A 的预算投影未改变。
PG 另验证真正的 pool 行锁等待，以及提交成功后注入确认丢失再查询/重放恢复，不自动二次写入。
这些测试没有加载模型或触碰同机共享数据库。

`test_ingress.py` 验证落 intent 后暂停外发时不提前确认屏障、超时/数据库失败后 floor 不倒退、
旧身份仍能重放、不同进程不能抢占同身份、退出等待最后一段外发、一个 owner 不能绑定多个 guard。
`test_gateway_barrier.py` 在 PG/InnoDB 上验证最低 token、稳定证明与最新 inventory、重启拒绝旧
token、owner/token/期限/node 核对、单调版本、回滚，以及 A 激活等待停止事实。PG 另注入屏障
提交确认丢失，证明原事实可恢复且不产生第二个版本；暂停外发时没有 idle-in-transaction。

`test_barrier_http.py` 验证认证、原始字段拒绝、目标身份、未支持的 abort、正在外发时不确认、
四类存储失败及恢复提示。`test_gateway_control_contract.py` 比较服务实际 OpenAPI 与冻结约束，
并验证源 schema 与生成消费者一致。consumer profiles 的正负例同时由 Python/TypeScript 运行。
`test_gateway_recovery.py` 在 PG/InnoDB 验证 unknown、原身份查询、无外发时间的实例中止、
并发单版本、冲突与未来观察拒绝、写入失败回滚，逐项核对 A 预算未改变；PG 另覆盖提交确认丢失恢复。
共享 `execution-recovery.json` 在源 schema、Python 与 TypeScript 中验证新增协调入口的正负例。
`test_gateway_recovery_sweep.py` 用真实 PostgreSQL 与非 owner 网关角色验证有界扫描、证据拒绝、
重复扫描、网关作用域，以及同实例终止事实在同批/分批关闭不同租约上的多条执行。共享终止场景
比较 `host_nodes`、`resource_pools`、`engine_instances`、`admission_attempts`、`admission_leases`
的整行快照，证明扫描未改预算/租约事实。证据生产者仍是测试脚本，不证明真实停止链路已装配。
`test_gateway_barrier_http.py` 用真实回环 TCP 与生产 lifespan、非 owner PG 角色验证 readiness、
凭据、持久屏障、重放、owner 变更、pending/unknown/closed 查询、无版本或预算副作用和同身份候选进程启动拒绝，
退出后同时清除两个控制服务并可重新取得锁。
这条测试没有注入 fake service/readiness，也没有真实模型执行，不证明真实引擎或跨宿主资格。

`test_gateway_drain_http.py` 在真实 PostgreSQL、非 owner gateway 角色与真实进程入口锁上验证 drain：
空代次报 `drained` 且 `safe_to_stop_instance=true` 且不写任何行；有在途 intent 时报 `draining` 与
精确桶计数并保持行、证据与 A 预算不变；另一代次/宿主/pool 为 409 `instance_generation_mismatch`；
封锁屏障后旧 token 为 409 `stale_fencing_token`；注入 abort adapter 后只有已发出引擎请求的 intent
被中止，已验证停止记 `aborted`/`complete` 且不退预算，未确认尝试记 `unknown_quarantined`。
未取证的仍是真实引擎 adapter、按代次拒绝新外发与跨宿主 drain。

`test_gateway_observation.py` 在 PG/InnoDB 验证观察版本与完整结果、确认未外发失败、staging/采样
保护、并发单版本、失败回滚及 generation/水位冲突，核对 A 预算和停止历史未改变。
PG 另验证真实 pool 锁等待后的取时与提交确认丢失后的只读恢复。单位测试覆盖完整身份、
时间/状态矩阵、不可倒退与不补造外发时间。原有提交、停止、屏障回归均经新窄端口继续验证。

按 ADR 0007 复核：本单元补齐观察路径，但遗留用例尚未逐项分类并映射全部有效不变量，
退出条件未齐；本轮不删除旧 PG 原型或停用其门禁，也不把旧机制通过当作新事务证据。

`test_gateway_command_redaction.py` 在 PG/InnoDB 使用同一产品 SQL/领域规则与最小 gateway 角色，
验证正文/tombstone 原子性、A 的 release 与执行清理双条件、版本/身份/重放冲突、
竞争单版本与约束失败回滚。两库均观察实际 lease 行锁等待，提交 A 的合成 release 后，
清理须重读 released 并使用锁后时间；PG 另验证真实提交后丢确认及只读查询恢复。
测试核对其他 submit 字段、停止历史、输出区间和 A 预算不变。
许可和 A release 仅为合成 fixture，不是完整删除协调器或 A 生产释放的联合资格。
按 ADR 0007 复核，新增正文清理路径仍不足以完成全部旧用例分类映射，旧门禁继续过渡保留。

`test_gateway_output_intervals.py` 在 PG/InnoDB 验证 generated/delivered/played、完整重放和原区间查询、
相邻/空隙/乱序、流硬上限、冻结身份及清理冲突、区间 INSERT 后投影失败的整体回滚、最小角色历史保护，
以及停止/正文清理后仍可查询原用量事实。两个不同 pool/stage 的写者均实际等待同一输出流行锁，
释放后重核对相邻或重叠；同 ID 并发只提交一次。PG 另有真实提交后丢确认的只读恢复。
只有合成 PCM 坐标，没有实际语音、网络交付/播放或计费结算资格。

## 节点停止事实来源

`NodeStopEvidenceSource` 实现既有 `InstanceTerminationEvidencePort`，经固定节点 TLS
读取新的 `getVerifiedInstanceStop`，验证不可变绑定、原实例代次、同池任期和时间。
节点必须同时核对本地 released 检查点，不能把旧成功回执、外部快照或容器消失当成可信事实。
查询不操作 daemon，网络等待不占数据库事务；同步扫描须由工作线程执行。
缺失、冲突和传输失败继续 unknown，完整事实沿用每执行证据 ID 与 `record_stop`。
完整协议、升级/回退与边界见[节点停止事实到网关的可信消费](trusted-node-stop.md)。

原生 TLS/SQLite、网关 PG 与 A 的 PG/InnoDB 消费者联调覆盖共享实例双执行、
半证据保留占用、节点重启补齐与幂等释放。InnoDB 网关侧使用相同 SQL/领域规则的测试装配，
不是已经交付生产 MySQL 驱动。默认周期驱动与文件工厂已有条件配置入口，
真实引擎故障与更广泛部署资格仍待，
不能据合成联调宣称生产调度、GPU 或物理集群资格完成。
