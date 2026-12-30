---
title: 数据删除、依赖裁决与恢复屏障
status: active
version: "1.5.0"
date: 2026-11-19
---

# 数据删除与依赖裁决

本规范定义完整删除契约。Workbench 已实现项目与稿件删除路由、持久账本及启动重放，
覆盖范围和保守阻断见下文。Speech 已实现删除预检（`POST /v1/nexus/deletion-plans`）、
已确认删除执行（`POST /v1/nexus/deletions`）与删除记录读取
（`GET /v1/nexus/deletions/{deletion_id}`）：预检在锁定快照上固定目标版本/摘要并写入
不可变计划行，执行在同一事务边界内复核计划、删除已确认内容并写入持久删除账本（0059），
读取只投影该账本、不重算计划也不重放副作用。跨模块停止协调仍待实现。
执行网关已实现需显式可信许可的[命令正文清理事务](../components/execution-gateway.md#10-redact_execution_command)，
未提供默认许可签发或 HTTP 清理入口，不能据此声明完整删除闭环可用。机器定义为
[deletion.schema.json](../../contracts/shared/deletion.schema.json)，入口分别是
Speech `/v1/nexus/deletion-plans`、`/v1/nexus/deletions` 和 Workbench
`/v1/workbench/deletion-plans`、`/v1/workbench/deletions`；查询使用对应的
`GET .../deletions/{deletion_id}`。两个模块只写自己的表和对象；跨模块通过公开
协议协调，不读取或删除对方业务表。接口不引入身份、私有空间或 ACL。

## 稳定错误目录

删除入口稳定**拒绝**错误码（非 2xx 响应中的 `error.code`）及其状态与可重试性以机器契约为准。
Speech 三个删除操作由
[`shared/deletion.schema.json`](../../contracts/shared/deletion.schema.json) 的
`x-speechnexus-errors`（`code` → HTTP 状态）与 `x-speechnexus-retryable-errors`
（回答 `error.retryable=true` 的 `code` 子集）穷举声明；Workbench 三个删除操作由
[`workbench-openapi.yaml`](../../contracts/workbench-openapi.yaml) 各操作上的同名扩展
按操作穷举声明**删除专属**拒绝码，`resource_not_found`、`idempotency_conflict`、
`store_unavailable` 等跨操作用信封码不在该目录，由各操作的通用错误响应声明。
两处目录不是示例：`scripts/dev-env/check-route-conformance.py` 按操作与真实发射调用点
双向比对，代码多出的、目录多出的、状态不符和可重试性不符的条目都会失败并定位到来源行；
常量或 f-string 间接拼出的 code 不在该静态扫描内，运行期仍收敛到已声明 code。

成功响应内 `Deletion.error` 携带的资源内错误不是拒绝，另由
`x-speechnexus-resource-errors` 声明：blocked/quarantined 生命周期使用的
`deletion_stop_unconfirmed` 当前标为 `reserved`，发射者属于尚未交付的执行切片。
它不进入拒绝目录，也不受上段拒绝码双向比对约束。

调用方读 `error.retryable` 决定是否用同一请求重试，不以状态码推断。`503
deletion_unavailable` 表示同键并发清除的有界等待超时、执行存储或账本暂不可用，或删除
执行面尚未装配，账本保持 `queued`，同一请求稍后可以重试。`503
deletion_plans_not_configured`、`503 deletion_not_configured` 与 `503
deletion_object_storage_unconfigured` 是部署缺口（`retryable=false`）：前两者须先应用
对应的 `deletion_plan_grants` / `deletion_execution_grants`，后者须先为执行面配置对象
存储身份，重试同一请求不会改变结果。目标、参数、幂等键或确认范围的拒绝是 404/409/422，
重试同一请求不会改变结果，收紧请求后才能继续。

## 预检和确认

1. `POST deletion-plans` 携带 `Idempotency-Key`、资源 owner/kind/id/revision 和
   `mode=ordinary|cascade`。Owner 必须匹配入口，否则 `422 deletion_owner_mismatch`。
   资源不存在返回 `404 resource_not_found`。部署/工作空间仍遵循当前入口规则。
2. 所有者在短事务中读取目标版本与完整依赖快照，建立不可变 plan。依赖按
   `(owner,kind,id,revision,relation)` 排序，不得重复同一关系。
   Speech 侧支持 `asset`、`artifact`、`voice_revision` 与 `operation_content` 目标。
   `asset`、`artifact` 与 Job 的 `operation_content` 和资产写路径保持同一锁序：先以
   `FOR KEY SHARE` 锁 `speech_workspaces` 行，再以 `FOR SHARE` 锁目标行，最后插入
   计划行，避免与资产写路径反向加锁而死锁；`voice_revision` 只锁
   `speech_voice_drafts` 行（执行 `FOR UPDATE`、准入 `FOR SHARE`），不触碰 workspace
   行。`asset`
   固定资产版本、摘要、对象版本，并把未释放的资产引用作为 `persistent_reference /
   blocks` 依赖；`operation_content` 固定 Job 的 `status_version` 与请求摘要，活跃 Job
   以自身 `active_execution / blocks` 阻断，引用该 Job 的声音草稿 revision 以
   `persistent_reference / blocks` 阻断，Artifact 与 intent 只进入私有内容快照。
   实时 TTS 的 `operation_content` 使用公开 Operation ID，公开 revision 为 `1`。双工 TTS 按
   部署、workspace 和公开 TTS Operation ID 定位该阶段的原尝试、租约与冻结提交。私有快照
   固定部署、workspace、原操作和尝试、租约、提交以及有序合成单元摘要，双工快照还固定原准入
   Operation ID 和 TTS 阶段。只有原租约已归还，
   且原提交有可信停止和资源释放证据或能证明从未派发时，预检才允许确认清理。
   `artifact` 固定内容摘要、对象键与存储版本（Artifact 无 revision 列，公开 revision
   恒为 `1`），把引用该报告的执行证据（`speech_voice_capability_evidence` 的
   `report_artifact_id`）作为 `persistent_reference / blocks` 依赖。`voice_revision`
   的 `id` 是 `draft_id`、`revision` 是草稿 revision；内容只以 `input_json` /
   `binding_json` 的摘要进入私有快照，不保存正文。它把仍以该 revision 为
   `head_revision` 的草稿、活跃生成 Job、校验证据、不可变发布版本，以及仍引用它的
   `speech_job_intents` 正文分别报成 `persistent_reference` 或 `active_execution` 的
   `blocks` 依赖；本版本不删除 intent（#540 留后续），因此被 intent 引用的 revision
   只能报 blocked。遇到本版本无法判定的活跃引用类型返回
   `503 deletion_reference_unsupported`，不静默丢弃依赖。
   删除预检的授权（`deletion_plan_grants`）由该路由自己探测：缺失时进程照常启动并在
   启动日志 WARN 点名缺项，请求返回 `503 deletion_plans_not_configured`
   （`retryable=false`），而不是让整台 API 拒绝启动或退化成笼统的存储不可用。
   这些排序与关系唯一性要求不由 schema 单独保证；生产者须另行验证。
   `plan_digest` 为移除自身 `plan_digest` 字段后对完整 plan 做 RFC 8785 UTF-8
   canonical JSON 的 SHA-256；包括 id、revision、过期时间、eligible 和全部依赖。
   plan 默认有效期 300 秒，服务端返回明确 `expires_at`，客户端不能延长。
3. 普通删除的持久引用或活动执行均为 `blocks`，`eligible=false`。级联只能包含
   同一 owner 的 `cascade` 依赖；所有活动执行必须进入停止协调。不能自动删除
   其他模块资源。跨模块引用仍阻断，调用方先在对方模块独立处理，再重新预检。
4. 相对于 Speech 来源，已提交的 Workbench 保存副本是独立资源：Speech Artifact
   删除不会追删该副本，删除项目也不删除其曾引用的 Speech Artifact。删除副本
   所属项目时，该项目拥有的 saved asset 是 `owned_child / cascade`，须显式确认，
   不因其独立于 Speech 来源而自动保留；其他项目的副本不因此追删。项目拥有的
   稿件、会议和有声书也按各自依赖规则处理。
5. `POST deletions` 携带 `plan_id`、`expected_plan_revision`、`plan_digest`、
   `confirm_targets` 和 `Idempotency-Key`。确认集合必须恰好等于目标加全部
   cascade 依赖，不能确认 blockers 或标记为 `independent_copy / retain` 的依赖。它是明确级联确认，不提供绕过
   停止证据的 force 标志。目标契约对确认缺失、多余、重复或跨 owner 返回
   `422 deletion_confirmation_mismatch`；当前 Workbench HTTP 对重复项、空数组或
   缺少必填字段先由 schema 校验拒绝并返回 `400 invalid_request`，合法形状但确认集合
   不匹配才进入应用层检查。Speech HTTP 对空数组、重复项与缺字段返回
   `422 invalid_deletion_request`，形状合法但集合不等于计划范围（缺少或多余目标）才
   返回 `422 deletion_confirmation_mismatch`；确认顺序不影响结果。
6. 首次接受时，同事务验证 plan 未过期、目标和所有依赖版本仍一致、依赖集合未
   新增/删除且 eligible；原子写入删除意图、资源 tombstone 和 outbox，关闭新
   引用及新执行入口。写引用/提交执行也必须锁同一资源版本状态；不能先预检再无锁
   删除。过期返回 `409 deletion_plan_expired`，快照/摘要/版本变化返回
   `409 deletion_plan_changed`，阻断依赖返回 `409 deletion_dependency_conflict`。
   均不得产生部分级联。重新预检获得新 plan。
7. 幂等作用域为 `(deployment,workspace,owner,operation_family,key)`；相同意图返回
   原 plan/Deletion，key 相同而摘要不同返回 `409 idempotency_conflict`。必须先
   重放已接受意图，再检查旧 plan 的当前过期时间；重放不创建新清理或新推理。

## 执行、证据和查询

`Deletion` 是独立清理资源，不把删除伪装成推理 Job。状态为 queued → running →
succeeded，或进入 blocked/failed。blocked 记录依赖或停止未确认的稳定错误；
取得新证据后可以继续 running。failed 是清理终态，重试用新意图并保留原记录。
后台按持久 outbox 和幂等步骤推进，不在数据库事务里进行 HTTP、推理或对象删除。

机器 schema 校验单个 `Deletion` 的字段组合：`queued` / `running` 要求
`cleanup_state=pending`，`succeeded` 要求 `complete`、非空 result 且无 error，
`blocked` / `failed` 要求 error 且无 result。它不验证跨次查询的状态迁移，也未将
`blocked` 与 `quarantined` 绑定；生产者须另行保证上面的状态和停止证据语义。

活动执行先请求 abort/drain，再查询原执行获得停止和资源释放证据。未确认时进入
`blocked / quarantined`，`Deletion.error` 为 `deletion_stop_unconfirmed`（由
`x-speechnexus-resource-errors` 声明）；保留原容量账目，
不得因删除命令、客户端断线、deadline 或 tombstone 而归还预算。已发布声音的
引用材料在声音版本仍可用时是持久依赖。声音版本先 tombstone、阻断新绑定并
协调活动执行，才可删除其引用材料。不可变版本身份和摘要继续保留。

清理使用已 pin 的对象摘要和对象版本；共享或仍可写的命名空间不能按前缀追删后来生成的新对象。每一步
写入持久删除账本，记录意图、资源版本、对象摘要、完成证据与时间，不保存正文、
声音特征或凭据。临时对象失败可以重试；不把部分清理声明为 succeeded。成功必须
`cleanup_state=complete`，result 包含确切 deleted 集合、保留副本和 ledger_id；
结果不得漏掉计划确认的目标或包含未确认资源。
`DeletionResult` schema 只校验各数组的形状、非空要求和数组内完整对象去重，不能
比较原 plan、确认集合与结果，也不检查 deleted 与保留副本之间是否重叠；生产者须
在发布结果前按资源身份和版本执行这些跨记录校验。

### Speech 当前执行与账本

Speech 的执行路由接受 `asset`、`artifact`、`voice_revision` 与 `operation_content`
四类目标，并在一个事务边界内完成复核与写入：按集合比对 `confirm_targets`、重算
`plan_digest`、检查有效期，并重新读取实时快照与计划私有快照（目标版本/摘要、对象
版本、内容摘要、依赖集合）逐项相等。任一不一致即 `409 deletion_plan_changed`，过期是
`409 deletion_plan_expired`；任何拒绝都不产生部分级联。`eligible=false` 的计划不再
被拒绝成 HTTP 409：执行把它落成账本里的 `blocked` Deletion，`error.code` 为
`deletion_target_in_use`，消息点名阻断依赖，`result` 为空。阻断记录是该幂等键的终态；
解除依赖后必须重新预检、换新键。并发提交的新引用按依赖是否有外键分两类：有外键的引用
由数据库拒绝并映射为明确的 `409 deletion_dependency_conflict`；`voice_revision` 的
Job intent 没有 revision 外键，因此删除侧在重读依赖前对 `speech_voice_drafts` 行加
`FOR UPDATE`，准入侧在读取 revision 前对同一行加 `FOR SHARE`，双方按“草稿行 →
revision/依赖读取”的同一顺序串行化。后到方看到先提交的结果：删除报
`409 deletion_plan_changed`（或预检阶段即 `blocked`），准入报 `job_binding_incomplete`
（`422`：revision 已不存在，换一个 revision 即可，不是存储不可用），不会留下指向已删
revision 的 intent，也不会是 500 或未知结果。这条保证依赖**写入者约定**而非数据库兜底：
`speech_job_intents` 的正文是 TEXT，没有到 revision 的外键，因此任何新增的 intent
写入路径都必须同样先对草稿行取 `FOR SHARE`，否则串行化对它是空的。

`asset` 复用既有资产内容删除状态机，不另造一套：在同一事务内把资产推进到
`expired`（追加 `speech_asset_events`），写入或复用 `speech_content_deletions` 行
（`reason=confirmed_deletion`，与保留期到期的 `retention_expired` 可区分）并固定对象
版本；对象清除是唯一的事务外步骤，由部署注入的对象存储身份执行，失败则账本保持
`queued/pending`、`result` 为空，不声明成功。对象清除确认后再以同一锁序把资产推进到
`deleted` 并把内容账本标为 `complete`。Job 的 `operation_content` 在同一事务内删除
`speech_job_intents` 行（正文与摘要一起消失，重试无法重放正文，#540），并把 0007 的
私有命令行按命令形状约束改写成 tombstones（`request_document=NULL`、
`command_redacted_at_us`、`command_deletion_job_id`、`command_deletion_evidence_digest`、
版本加一）。执行身份、状态事件、`admission_leases`、结算与 `gateway_*` 事实不属于
删除范围，也不被改写。

实时 TTS 的 `operation_content` 按资源池、租约、提交的顺序加锁复核原计划。在写入确认账本的
同一事务内清除原私有提交和每个合成单元的 `request_document`，记录同一删除 ID 与计划摘要。
Job writer 通过受限函数读取预检摘要和确认清理，无权直接读写合成单元。原公开 Operation、
调度标识、发送许可、文本摘要与 ACK、停止与预算事实保留。双工确认和恢复重放只清除原 TTS 阶段正文，
同一准入下的 ASR 和其证据保留。

`artifact` 的对象清除同样在事务外进行：接受时账本 `queued` 并固定对象键与存储版本，
清除确认后用带身份与摘要条件的 `UPDATE` 把行推进到 `deleted / deleted_at_us`（与 0054
的保留期路径同一记录），再把账本标成 `succeeded`；清除失败保持 `queued`，同一键重启后
继续。`voice_revision` 没有对象存储步骤，内容只在该 revision 行里，因此在接受事务内
`DELETE` 该行并把账本直接写成 `succeeded`；生成 Job、其事件与计量事实保留。接受事务在
重读依赖前先对 `speech_voice_drafts` 行加 `FOR UPDATE`，准入在读取 revision 前对同一行
加 `FOR SHARE`：intent 没有 revision 外键，只有这把行锁能让“读到 revision 后插入
intent”与“确认无引用后删除 revision”排成一个顺序。锁序在两侧都是先草稿行、后
revision/依赖读取；删除侧不等待 workspace 行，准入侧也不反向加锁，因此不会形成环。
跨模块停止协调不在本实现内（跟 `#338`），已发布声音版本与执行证据仍以 blocker 呈现。

`0059_speech_deletion_ledger` 是持久删除账本：一行对应一次已接受删除，记录计划身份与
摘要、目标、删除/保留集合、幂等键摘要与意图摘要、内容账本外键与完成时间。
对象清除有唯一的执行权：接受删除时以 CAS 抢占账本行的 `purge_claimed_at`
（`UPDATE ... WHERE purge_claimed_at IS NULL OR 已超过 120 秒租约`），只有抢占成功的一方
执行清除并把账本推进到 `complete`。同一键的并发请求抢占失败后**等待**该行提交，返回同一
结果（有界等待；超时返回可重试的 `503 deletion_unavailable`，账本保持 queued），既不会
清第二次，也不会把已删除的目标判成计划变化。清除失败或未配置对象存储身份时主动释放认领，
同一键可立即重试；`_resume`（重启后继续）走同一认领，因此两个进程各自续跑也只有一个
执行者。120 秒认领租约是崩溃恢复边界：持有者进程死亡后下一个同键请求可重新认领，所以
崩溃窗口内可能出现第二次清除尝试（对象版本删除按版本幂等），但账本不会重复计数，也不会
在未确认清除时声明成功。

`(workspace_id, idempotency_key_digest)` 唯一，因此一个键只能提交一次删除；
`(workspace_id, plan_id)` 唯一，因此已签发的计划是一次性凭据，第二个键不能把它当新
删除重放（返回 `409 deletion_plan_changed`）。相同键的重复请求在检查计划是否过期之前
先重放账本，返回同一 `id`、`ledger_id`、`completed_at`；进程重启后由新连接池重放同一
行，不会二次删除或漏删。键相同而意图不同是 `409 idempotency_conflict`。
`retained_independent_copies` 如实反映计划声明的 `retain` 依赖：当前 Speech 计划不产生
此类依赖，跨模块独立副本由对方模块负责，故为空数组；Workbench 保存的独立副本仍由
Workbench 自己的计划删除。删除执行的授权（`deletion_execution_grants`）与预检
授权同样由路由自行探测，缺失时进程照常启动、路由返回
`503 deletion_not_configured`（`retryable=false`）。探测是整体的：既有部署升级到含新
列权限的版本后，若没有重新应用 `deletion_execution_grants`，所有删除执行（不只是
`voice_revision`）都会以该码拒绝，而不是部分类型可用。0059 与 0063 的 downgrade 显式拒绝，
删除账本是"确实删除过"的唯一证据，丢弃它（或 0063 记录的阻断原因）会让恢复重新暴露
已清除内容并让旧计划重新成为可用的删除凭据。

### Speech 读面

`GET /v1/nexus/deletions/{deletion_id}` 是 0059 账本的只读投影：它在 `READ ONLY`
事务里按 `(workspace_id, id)` 读取一行，实时 TTS 删除回执也按原计划核对部署。
`status`、`cleanup_state`、`result` 与 `error` 直接来自账本行。读取不领取对象清除认领、不写任何行，
也不执行对象清除。因此同一 `deletion_id` 的重复读取不会改变账本，进程重启后由新连接池
读同一行即得到与重启前逐字节一致的 body（时间戳来自 PostgreSQL，不是进程时钟）。
账本产生 `queued`（`cleanup_state=pending`、`result=null`）、`succeeded`
（`cleanup_state=complete`、带 result）与 `blocked`（`cleanup_state=pending`、
`result=null`、带 `error`）。`running` 与 `failed` 没有生产者：本实现没有后台推进器，
也没有把清理失败判成终态的分支；失败保持 `queued` 等待同一键重试。`blocked` 的
`error` 是 `deletion_target_in_use`，由 0063 的 `error` 列持久化，读面与创建时的
202 逐字节一致。

既有资源的回执只需要 `SELECT speech_deletion_ledger`，实时 TTS 回执另需读取计划的部署范围。
执行授权组（`deletion_execution_grants`）已包含账本 `SELECT`。缺少账本 `SELECT` 时进程
照常启动，路由返回不可重试的 `503 deletion_not_configured`，不会以空 `200` 或 `404`
掩盖部署缺口。

不存在的 `deletion_id`、无法匹配契约标识符的路径段，以及属于其他 workspace 的删除
记录，统一返回 `404 resource_not_found`：查询按本部署的 workspace 过滤，因此"别的
workspace 有一行"与"根本没有这一行"的状态码、错误码与信封正文完全相同，不泄露存在性；
读面从不返回 `403`。0059 账本没有保留期到期或被清理的读状态——它本身就是删除证据，
downgrade 明确拒绝丢弃——读取方不会把已删除内容当作过期资源重新暴露，因此也没有
`410` 或"页面已清理"分支。

认领细节不进入公开读面。对象清除的唯一执行权记录在账本行的 `purge_claimed_at`，读面
不暴露该列：已认领未完成与未认领的 `queued` 行都投影为 `queued`/`pending`，
`cleanup_state` 是读面唯一上报的清理进度，且必须与账本一致。区分二者需要给冻结的
`Deletion` 增加字段，本版本不这样做；同一键的 `POST` 仍是执行与恢复入口，读面只回答
已提交状态。

删除只移除业务内容与允许删除的配置投影；执行/计量/租约/fencing 的不变量证据
不在级联范围。`operation_content` 删除正文/制品，不删除执行身份、状态、脱敏
receipt、幂等摘要或计量事实。保留 tombstone 和最低 fencing 水位的审计归档由
迁移角色执行；运行角色不能 DELETE/TRUNCATE 协调历史。

## 备份恢复

删除账本独立持久保存且随备份有恢复水位；Speech 的 0059 账本与其引用的
`speech_content_deletions` 对象版本记录一起构成"删了什么、清了哪个对象版本"的权威
记录，downgrade 会拒绝丢弃它。恢复快照后，先重放晚于快照水位的
所有删除和 tombstone，再重新开放内容查询、引用创建与执行入口。重放同一
ledger_id 必须幂等；账本缺失、对象版本不确定或执行状态未知时保持不可见并
进入协调，不能把被删除内容恢复为 ready。恢复演练须证明源 Artifact 删除后
独立保存副本仍可用，以及已删除材料不因恢复重新暴露。

使用 PostgreSQL 物理备份时，连续 WAL 可以重放删除账本及与之同事务提交的墓碑。恢复期间隔离旧 writer、
对象清理进程和内容入口。以独立保存的来源 system identifier、timeline 和归档接收端确认已持久化的 WAL 水位核对副本，
确认恢复点覆盖所有已确认删除和已分配的 fencing 水位。恢复副本开放写入前按 [Speech fencing 水位核验](#speech-fencing-水位核验)
核对持久协调状态。取消同步复制等待时，主库已提交的事务可能尚未到达归档端。
基础备份通过 `pg_verifybackup` 后仍需核对目标点实际可达。任一水位未知时保持内容入口关闭。备份与归档按业务内容受控保存，
并与被恢复的卷隔离。[PostgreSQL 16 连续归档与时间点恢复](https://www.postgresql.org/docs/16/continuous-archiving.html) ·
[PostgreSQL 16.15 同步复制等待实现](https://github.com/postgres/postgres/blob/REL_16_15/src/backend/replication/syncrep.c)

对象卷恢复后，还须按原对象键、版本和摘要复核删除清理。数据库中的完成状态与对象副本的实际清理证据都需成立，
独立保存副本继续按本模块规则保留。选用早于已确认删除的数据库恢复点时，开放入口前需要用独立保留的原账本
和计划完成重放，运行时同键读取已完成回执不会重新执行清理。

### 对象存储备份见证

备份在版本化桶中保存一个独立的小对象作为见证，并把该版本纳入对象卷快照。备份记录在被恢复卷之外保存其对象键、不可变版本、
字节数和 SHA-256。见证对象在恢复期间保持可读，且不参与待重放的业务删除。已有备份可以使用在独立备份记录中固定的存活对象版本。

`SPEECHNEXUS_RESTORE_STORAGE_WITNESS` 指向独立备份记录中的 JSON 文件。文件包含 `object_key`、`version_id`、`bytes` 和
`sha256` 四个字段。对象大小为 1 至 65,536 字节，摘要使用 `sha256:<64 位十六进制>`。恢复身份可以按固定版本读取该对象。
Asset 与 Artifact 命令先验证见证对象实际读到的版本、长度和摘要，再检查指定删除版本。缺少见证、版本不可读或内容不一致时，
命令退出 `1`，内容入口保持隔离。

### Speech Artifact 恢复重放

恢复副本达到源 timeline 上的独立 WAL 水位后，运维命令按 workspace、原删除 ID 和计划摘要检查已完成回执、Artifact 墓碑及
计划固定的对象键、版本和摘要。以暂停于该水位的 PITR 副本或同一 timeline 的物理恢复副本执行。旧写者、恢复环境的业务入口
及其他清理进程在核验期间保持隔离。提供的水位和回执来自备份之外的恢复记录。

Asset 和 Artifact 使用同一部署的规范对象命名空间。恢复命令在访问对象存储前，核对配置的 origin 与 bucket 是否匹配恢复库内的原绑定。
缺少绑定或配置不匹配时停止，匹配后核对独立备份记录中的见证。[存储命名空间](../components/production-assets.md#immutable-storage-namespace)

将 `SPEECHNEXUS_RESTORE_DATABASE_URL` 注入为恢复库的只读连接，授予读取删除账本、删除计划、Artifact 行和
`speech_asset_storage_authority.namespace_digest` 以及检查 PostgreSQL 控制信息的权限。
将 `SPEECHNEXUS_RESTORE_ARTIFACT_ENDPOINT`、`SPEECHNEXUS_RESTORE_ARTIFACT_BUCKET`、
`SPEECHNEXUS_RESTORE_ARTIFACT_ACCESS_KEY` 和 `SPEECHNEXUS_RESTORE_ARTIFACT_SECRET_KEY` 注入为经核对的恢复对象卷配置。
使用具备读取 bucket 版本状态及固定对象版本的身份。显式重放的身份还需有删除该 Artifact 版本的权限。

```bash
restore_artifact() {
  python -m speechnexus_backend.speech.infrastructure.restore_artifact_deletion "$1" \
    --workspace-id "$RESTORE_WORKSPACE_ID" --deletion-id "$RESTORE_DELETION_ID" \
    --plan-digest "$RESTORE_PLAN_DIGEST" --system-identifier "$RESTORE_SYSTEM_IDENTIFIER" \
    --timeline "$RESTORE_TIMELINE" --lsn "$RESTORE_WAL_LSN"
}
restore_artifact verify
```

`verify` 确认固定版本不存在后返回 0，版本存在或证据有缺口时返回 1。确认对象卷归属并取得该恢复副本的清理授权后，
对仍存在的版本执行 `restore_artifact replay`，再执行 `restore_artifact verify`。重放核对完整字节摘要后仅删固定版本，
由删除后的版本查询确认清除。再次重放确认同一版本已不存在。数据库事务始终只读，数据库 schema 默认是 `speech`，
使用其他 schema 的部署通过 `--schema` 指定。命令输出单笔回执与对应 Artifact 的结果，部署开放依赖所有相关所有者、
删除及 fencing 水位的完整核验。

### Speech Asset 恢复重放

同一恢复水位下，Asset 回执还关联已完成的 `speech_content_deletions` 记录。运维命令核对计划固定的 Asset 修订、当前墓碑、
对象绑定和内容删除账本中的同一存储版本。命令在接触对象存储前，按数据库登记的存储命名空间验证配置的 origin 和 bucket。
缺少账本、不可变对象绑定或存储命名空间一致性证据时，恢复环境保持隔离。[Asset 存储权威](../components/production-assets.md)

沿用同一个恢复库只读连接，并授予读取 `speech_assets`、`speech_asset_objects`、`speech_content_deletions` 和
`speech_asset_storage_authority` 的权限。
通过 `SPEECHNEXUS_RESTORE_ASSET_ENDPOINT`、`SPEECHNEXUS_RESTORE_ASSET_BUCKET`、
`SPEECHNEXUS_RESTORE_ASSET_ACCESS_KEY` 和 `SPEECHNEXUS_RESTORE_ASSET_SECRET_KEY` 注入已核实的隔离 Asset bucket 和凭据。
恢复凭据仅用于读取和删除该 bucket 的固定版本。以下变量取自独立保存的源水位与该笔 Asset 删除回执。

```sh
restore_asset() {
  python -m speechnexus_backend.speech.infrastructure.restore_content_deletion "$1" --kind asset \
    --workspace-id "$RESTORE_WORKSPACE_ID" --deletion-id "$RESTORE_DELETION_ID" \
    --plan-digest "$RESTORE_PLAN_DIGEST" --system-identifier "$RESTORE_SYSTEM_IDENTIFIER" \
    --timeline "$RESTORE_TIMELINE" --lsn "$RESTORE_WAL_LSN"
}
restore_asset verify
```

确认该恢复副本的清理授权后，对仍存在的固定版本执行 `restore_asset replay`，再执行 `restore_asset verify`。
重放先核对原上传身份、字节长度和完整摘要，再删除该版本并查询其是否已清除。同键的独立版本和其他对象不受该删除回执覆盖。

### Speech Asset 与 Artifact 整批核验

源写者隔离后，从权威 PostgreSQL 读取所有 workspace 的 Asset 与 Artifact 删除回执。提供已独立确认的源系统标识、timeline
和 WAL 水位，水位须覆盖最后一笔删除确认。只读身份须有完整的账本、计划、墓碑与对象绑定查询权限。
`record-batch` 在同一个数据库快照中核对已完成回执和固定对象身份，未结算的删除使导出失败。预检阻断且未进入清理的回执无需重放。
把命令成功生成的 JSON 与对象存储备份见证一并保存在故障域之外。

在源库接入 `SPEECHNEXUS_RESTORE_DATABASE_URL` 后保存源记录，`RESTORE_SCHEMA` 取部署的 Speech schema。

```sh
umask 077
python -m speechnexus_backend.speech.infrastructure.restore_content_deletion record-batch \
  --schema "$RESTORE_SCHEMA" --system-identifier "$RESTORE_SYSTEM_IDENTIFIER" \
  --timeline "$RESTORE_TIMELINE" --lsn "$RESTORE_WAL_LSN" > "$SOURCE_DELETION_RECORD"
```

在隔离的恢复环境中，把数据库连接切到只读恢复库，沿用两类存储配置并指向独立对象存储备份见证，再执行整批核验。

```sh
python -m speechnexus_backend.speech.infrastructure.restore_content_deletion verify-batch \
  --source-record "$SOURCE_DELETION_RECORD"
```

`verify-batch` 校验源水位、规范存储命名空间、该范围的完整回执集合及每笔固定对象身份，然后验证备份见证和所有已确认删除的
对象版本确实不存在。没有删除回执时，仍用 Artifact 存储配置验证备份见证。回执有缺失、多出或身份不一致、清理未结算、
备份见证不成立，或者固定版本仍存在，均退出 `1`。命令只读。对报出仍存在的固定版本，用对应单笔回执执行获授权的重放，随后重跑整批核验。
成功回执包含 `scope=speech_asset_artifact` 和 `verified_receipts`。部署开放还须验证其他内容所有者和 fencing 水位。

### Speech fencing 水位核验

在源写者暂停期间，固定覆盖最后一次协调写入的源 system identifier、timeline 和归档端已持久化的 WAL 水位。源库的查询快照与恢复点
对应同一写入截止点。`record-fencing` 在只读一致快照中，为资源池 owner、Gateway fencing 屏障、运行实例代次水位、引擎实例和
协调认领桶的投影计算行数和摘要。将成功生成的 JSON 保存在数据库备份的故障域之外。

`SPEECHNEXUS_RESTORE_DATABASE_URL` 在导出时连接源库，在核验时连接同一 timeline 上暂停于该恢复点的副本。两端的只读身份均需
查询 `resource_pools`、`gateway_fencing_barriers`、`runtime_instance_heads`、`engine_instances`、`coordination_claim_buckets`
的所需列及 PostgreSQL 控制信息。影响查询范围的行级策略会使核验失败。两步均可独立于对象存储执行。

```sh
umask 077
python -m speechnexus_backend.speech.infrastructure.restore_content_deletion record-fencing \
  --schema "$RESTORE_SCHEMA" --system-identifier "$RESTORE_SYSTEM_IDENTIFIER" \
  --timeline "$RESTORE_TIMELINE" --lsn "$RESTORE_WAL_LSN" > "$SOURCE_FENCING_RECORD"
```

在旧写者和恢复写入口保持隔离的期间，对副本运行核验。

```sh
python -m speechnexus_backend.speech.infrastructure.restore_content_deletion verify-fencing \
  --source-record "$SOURCE_FENCING_RECORD"
```

`verify-fencing` 核对源标识、timeline、WAL 水位和五项投影的完整性。任何差异都退出 `1`，投影不匹配时指明对应表。
成功回执包含 `scope=speech_fencing`、`verified_rows` 与 `result=verified_match`。恢复开放还需独立取得真实 Gateway 封锁与执行停止
证据，并完成适用的删除核验。

## Workbench 当前实现与恢复边界

当前 Workbench 删除预检只接受 `project` 和 `transcript` 作为直接目标；其他合法的
Workbench 资源类型返回 `422 deletion_resource_unsupported`。项目级级联依赖可包含
其他资源，但不代表这些资源已提供独立删除入口。

当前 Workbench HTTP 在查询删除幂等回执之前以 `400 invalid_request` 拒绝重复的
`confirm_targets`；应用层也会拒绝重复项。合法形状的请求才按原键查询回执，并在检查
plan 是否存在、过期及快照变化之前重放已接受意图。

项目预检在项目行锁内保存私有内容快照，覆盖有声书、章节、渲染单元及其生成记录、
导出和保存副本的版本与对象身份。公开 plan 仅返回依赖身份，不暴露对象地址或正文。
确认和行清理分别复核同一快照；普通删除阻断持久依赖，级联要求逐项确认。
已 tombstone 但仍有外键、尚未清理完的稿件或会议依赖在级联模式下也标为
`blocks`；须等待原删除清理完成后重新预检，不能重复级联该子资源。
若其他项目的渲染单元引用该项目的保存副本，预检将该引用列为
`persistent_reference / blocks`，须先由引用方处理后重新预检。生成历史缺少权威停止证据时保守阻断；取消或历史状态不是停止证据。

保存副本在下载前持久化完整原始意图、资源身份和写入 token；导出在 PUT 前保留
固定导出与制品身份。所有者必须以 token 条件更新进入 writing 才可 PUT。
reserved 的显式原键重放可以接替尚未 PUT 的旧所有者，旧 token 不能写入或释放新
所有者。项目删除预检对所有未 settled 的写入意图保守阻断，包括 reserved；
writing 或 unknown 不按超时、取消或普通重试释放。对象 PUT 结果未知时
保留原始意图和对象摘要，项目删除维持不可接受，直到有权威完成或停止证据；当前
没有把未知 PUT 自动判成功的恢复器。数据库发布响应丢失不产生补偿删除或新导出。
上述项目锁和写入意图只约束 Workbench 项目删除与本模块写入；复制源 Artifact 时通过公开
接口读取，不能据此证明 Speech 源删除与复制已具备跨模块原子屏障。Speech 删除执行已实现，
但跨模块协调仍须实现并验证，并发删除 / 复制不能仅由已提交副本独立性推定安全；预检只固定
快照并写计划，不删除任何内容。

导出对象使用项目私有的 `{project_id}/exports/{export_id}/{artifact_id}`；项目
接受删除后关闭新写入，且不存在未决写入时，才可清理该项目私有前缀。旧格式
`{book_id}/{export_id}/` 只按预检固定的导出身份逐个清理，不扩大到整个书籍前缀。
其他项目的独立副本和未确认导出身份保持不变；被确认级联的本项目 saved asset
及其私有对象按固定快照清理。对象 I/O 不占数据库事务。

MinIO 适配器在已确认的固定前缀内列举所有版本和删除标记，逐个指定版本删除。未启用版本化的对象以 S3 的 `null` 版本身份处理。
固定 MinIO 版本以 `s3:ListBucketVersions` 列举、以 `s3:DeleteObject` 授权逐版本的 DELETE 请求。列举按 `s3:prefix` 限定，删除按同一批准前缀的对象资源限定。
[MinIO 固定版本的删除入口](https://github.com/minio/minio/blob/RELEASE.2025-09-07T16-13-09Z/cmd/object-handlers.go#L2373-L2394)

单次前缀清理最多处理 10,000 个版本或标记，
最多五轮清理，最后以空版本列表确认完成。到达任一上限时仍有版本，或存储返回前缀外对象、缺少版本标识时，该次清理失败。
已清除的版本保持清除，后续尝试继续处理剩余版本。

工作台行清理以计划的确认目标构造 `deleted`，以计划中 `independent_copy / retain`
依赖构造 `retained_independent_copies`；这说明结果的投影来源，不替代对象清理证据。
行清理与对象清理各有持久完成标记。公开 succeeded/result 只在两者都完成时
投影，原始行账本不单独构成公开完成证据；稿件没有项目对象清理阶段时显式记录
该决定。当前 Workbench 查询投影仅提供 `queued / pending` 和完成后的
`succeeded / complete`，尚未投影上文目标状态机中的 `running`、`blocked` 或 `failed`；
因此 `queued` 不能证明清理正在运行或没有失败。对象配置丢失或失败不能隐藏尚欠的清理。配置清理数据库身份时，启动先重放
账本，完成后才开放 HTTP 和启动纪要、导出、渲染结算及周期清理任务。未配置该身份时删除路由不可用，启动不会执行账本重放。
恢复已有数据的部署必须确保清理身份与所需对象存储可用，并完成重放后再对外提供内容。
当前工厂使用默认重放上限：每页最多 64 项、每次最多处理 1024 项；超过上限或某项
清理失败会使启动失败，已完成的清理保留，剩余账本须继续处理后才能开放内容。
运行中的周期扫描失败会记录固定错误并在下一周期重试，不把失败当作清理完成。
当对象存储从更早的快照恢复时，须对已完成回执再次核验其固定前缀的所有版本。启动扫描依据数据库中尚欠清理的回执，
已完成回执也需要在恢复对象卷上取得对应的清理证据，然后才能开放内容入口。

### Workbench 已确认删除恢复

在源写者暂停、删除已结算且 WAL 归档确认后，记录整个 Workbench schema 的已确认删除。`record` 在同一只读快照中核对原计划、回执、
账本、墓碑、原幂等事实与该计划固定的对象前缀。源记录保存这些事实的摘要、源 WAL 水位、对象命名空间和独立备份见证，并保存在
PostgreSQL 与对象卷的故障域之外。备份见证位于 Workbench 对象前缀以外，使用可按固定版本读取的小对象。

源库和恢复库的 `SPEECHNEXUS_RESTORE_DATABASE_URL` 均使用只读身份。读取范围包括 `deletion_records`、`deletion_plans`、
`deletion_ledger`、`deletion_outbox`、`deletion_receipts`、`erased_mutation_receipts`、`resource_tombstones`、`projects`、
`transcripts`、`meetings`、`books`、`saved_assets` 的所需列及 PostgreSQL 控制信息。限制读取范围的行级策略使核验失败。
从独立备份记录注入 `SPEECHNEXUS_RESTORE_STORAGE_WITNESS`。对象配置使用 `SPEECHNEXUS_RESTORE_WORKBENCH_ENDPOINT`、
`SPEECHNEXUS_RESTORE_WORKBENCH_BUCKET`、`SPEECHNEXUS_RESTORE_WORKBENCH_PREFIX`、`SPEECHNEXUS_RESTORE_WORKBENCH_ACCESS_KEY`
和 `SPEECHNEXUS_RESTORE_WORKBENCH_SECRET_KEY`。读取身份仅需固定见证的 `s3:GetObjectVersion` 和已确认前缀的 `s3:ListBucketVersions`。
重放身份还需前缀内对象的 `s3:DeleteObject`。这两种身份均沿用同一命名空间与见证校验。
[对象存储备份见证](#对象存储备份见证)

在源环境导出成功的记录。`RESTORE_SCHEMA` 取 Workbench schema，与 Speech 的 schema 各自配置。

```sh
umask 077
python -m speechnexus_backend.workbench.infrastructure.restore_deletions record \
  --schema "$RESTORE_SCHEMA" --system-identifier "$RESTORE_SYSTEM_IDENTIFIER" \
  --timeline "$RESTORE_TIMELINE" --lsn "$RESTORE_WAL_LSN" > "$WORKBENCH_SOURCE_RECORD"
```

保持旧写者、业务入口和清理进程隔离。将连接切到达到源水位的数据库副本，并在隔离网络用原命名空间访问已核实的恢复对象卷。
`verify` 核对完整凭证与墓碑、确认原业务行已移除、验证嵌入的见证，再检查全部固定前缀。若报告旧版本仍存在，在取得该恢复卷的清理授权后
运行 `replay`，随后重新核验。`replay` 使用相同数据库与见证校验，只清理已确认的前缀，数据库保持只读。失败可用原记录继续。

```sh
python -m speechnexus_backend.workbench.infrastructure.restore_deletions verify \
  --source-record "$WORKBENCH_SOURCE_RECORD"
```

```sh
python -m speechnexus_backend.workbench.infrastructure.restore_deletions replay \
  --source-record "$WORKBENCH_SOURCE_RECORD"
python -m speechnexus_backend.workbench.infrastructure.restore_deletions verify \
  --source-record "$WORKBENCH_SOURCE_RECORD"
```

`scope=workbench_deletions`、`result=verified_absent`、`verified_receipts` 与 `verified_prefixes` 是工作台此阶段的核验回执。
版本移除数量计入 `removed_versions`。内容开放以 Workbench、Speech 及适用的执行恢复屏障均核验通过为准。

### Speech 公开 Job intent

公开 Job 的业务意图以 `speech_job_intents` 为权威存储；A2 前
`admission_operations.request_document` 是同事务过渡副本，A2 后由准入事务写入完整业务命令。
内容清理（保留 Job 行）必须同时覆盖两处，并在完成后保持 `intent_document` 不可用、
retry 返回 `409 job_retry_unavailable`：

- 只清理 legacy 列不会使 retry 不可重放：读取路径不回退到该副本。
- 只删除新表行会留下完整业务正文副本，违反内容删除范围。
- 两处清理使用同一预检、固定版本/摘要、持久账本和恢复屏障；不得用摘要或当前默认值重建正文。
- 当前 Speech 只有删除预检，没有 Job 删除执行入口；本要求由
  [#540](https://github.com/hrygo/SpeechNexus/issues/540) 实施并验收。

这些表由 owner 角色初始化，运行角色不执行 DDL。当前 schema revision 11 是
新建隔离部署基线；已有数据库仍需 A07 的受控版本迁移，不自动升级。缺少私有内容
快照的旧项目删除计划不得直接放大清理范围，应保持阻断并核对原确认与恢复证据。
本节不代表真实引擎停止、跨节点拓扑或完整阶段 AC 已验收。
