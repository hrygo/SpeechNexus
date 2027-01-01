---
title: "注册并激活一个引擎实例"
status: active
version: "0.1.0"
date: 2026-10-28
---

# 注册并激活一个引擎实例

`speechnexus-register-engine` 是当前受支持的运维入口：它把一个**已经运行**的引擎
实例写入准入读取的关系事实，并在同一事务里把它置为 `ready`。它不启动容器、不连接
GPU 主机、不发布 binding，也不代表模型/硬件资格。

## 为什么不用 runtime delivery worker

`speechnexus-runtime-delivery-worker` 只把 `runtime_instance_intents` 投递给
**节点控制器**（`controller_address` / `controller_port` / `controller_token`），
再将控制器返回的原响应记为投递 ACK；它不调用 `observe_runtime` 推进实例状态。
没有节点控制器时它也无法自己把实例置为 `ready`：
`create_runtime_intent` 只创建 `preparing` 实例和 outbox，准入还要求
`intent_state=succeeded`、`observed_instance_state=ready` 以及 readiness 收据。
该运维命令适用于已运行实例的人工登记，不替代控制器观察和完整调度循环。
节点控制器的观察与消费路径另见[控制器客户端](../components/runtime-controller-client.md)。

## 前置条件

1. 目标 schema 已迁移到当前 head：
   `speechnexus-job-migrate --schema <schema>`（DSN 用
   `SPEECHNEXUS_MIGRATION_DATABASE_URL`）。
2. 已有 owner-only 私有同步转写配方（`SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE`），
   且其 `runtime_plan` / `binding` / `stage.instance_id` 是本次要注册的实例事实。
   配方（或手动模式参数）里的 binding 身份必须等于**已发布**的那个 revision，否则实例
   虽然 `ready`，公开 Job 准入仍找不到它：配方 `binding_revision_id` /
   `binding_publication_id` 对应已发布 revision 的 `revision_id`，配方 `manifest_id`
   对应该 binding 的 `execution_recipe.capacity_manifest_id`，配方 `policy_revision_id`
   写进 `workspace_quotas.policy_revision` 并被准入当作执行的 `policy_revision_id`。
   发布步骤见[异步 Job 手册 §7.1](async-job-runbook.md#71-发布-binding注册与创建-job-的前置)。
   本命令**不检查** binding 是否已发布——它不查询 `speech_binding_revisions` 或
   `speech_publication_heads`，`--binding-revision-id` 只是调用方声明的字符串，所以
   `outcome=registered` 不能当作 binding 已发布的证据。
3. 引擎健康端点可从执行命令的主机访问；命令会把 origin 补成 `/health`，也接受
   显式 `/health` URL。执行者须先独立核对该端点确实属于目标实例及 generation；
   健康检查只要求 HTTP 200 和有界响应，不解析响应以验证模型或实例身份。
   探测使用标准 HTTP 重定向处理，最终响应为 200 也可能来自重定向目标；证据记录的是
   原探测 URL，而非最终地址。部署须控制并核对完整跳转链，不能仅凭成功响应确认实例。
4. 同一实例同一 generation 只能有一个 ready 行；同一池不能有另一个存活 owner。
5. `speechnexus-register-engine` 控制台脚本需要 backend workspace 包已安装。仓库根
   `pyproject.toml` 是 `package=false` 的 uv workspace，某些 `uv sync` 结果不会在
   `.venv/bin` 生成 `speechnexus-*`；先用 `uv run speechnexus-register-engine --help`
   确认，若命令不存在，改用等价的模块入口（本任务实测路径）：

   ```bash
   PYTHONPATH=backend/src:execution-gateway/src:packages/contracts/src \
     uv run python -m speechnexus_backend.ops.engine_registration --help
   ```

   两种入口走同一个 `main()`；在仓库根目录执行时，可将下面命令里的
   `speechnexus-register-engine` 替换为
   `PYTHONPATH=backend/src:execution-gateway/src:packages/contracts/src uv run python -m speechnexus_backend.ops.engine_registration`，
   并保留后续参数。

## 推荐命令（配方模式）

通过部署批准的秘密配置向进程提供 `SPEECHNEXUS_DATABASE_URL`；不要把含凭据的 DSN 写入命令参数或终端历史。以下路径和实例参数仅为示例，执行前须按目标部署确认：

```bash
export SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE=/absolute/private/asr-recipe.json

speechnexus-register-engine \
  --schema speech \
  --recipe-file "$SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE" \
  --engine-url http://127.0.0.1:18100 \
  --generation 1 \
  --workspace workspace-default \
  --max-attempts 8 \
  --owner-id speechnexus-operator \
  --transaction-timeout-seconds 10
```

参数含义：

| 参数 | 含义 |
| --- | --- |
| `--database-url` | 准入库 DSN；缺省读 `SPEECHNEXUS_DATABASE_URL`。含凭据时使用批准的秘密配置，不放入命令参数 |
| `--schema` | 协调表 schema；缺省读 `SPEECHNEXUS_DATABASE_SCHEMA` 或 `speech` |
| `--recipe-file` | owner-only 私有配方；缺省读 `SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE` |
| `--engine-url` | 引擎 origin 或 `/health` URL；缺省读 `SPEECHNEXUS_ENGINE_HEALTH_URL` |
| `--generation` | 实例 generation；续期时可省略（取账本里的当前代次，见下），首次登记必须给，且不得回退到 high water 以下 |
| `--workspace` | 准入 workspace（默认 `workspace-default`） |
| `--max-attempts` | 该 workspace 首次创建时的并发 attempt 上限；已有上限必须大于或等于请求值，不会被该命令调大 |
| `--owner-id` | 池 owner 身份；默认 `speechnexus-operator` |
| `--fencing-token` | 可选；同一 owner 必须与当前 token 一致；接管另一已过期 owner 时必须更大，不传则自动递增 |
| `--owner-ttl-seconds` | 池 owner 租约，默认 86400 秒，范围 1–31536000 秒 |
| `--readiness-ttl-seconds` | readiness 收据有效期，默认 86400 秒，范围 1–31536000 秒 |
| `--intent-deadline-seconds` | 注册 prepare intent 的期限，默认 300 秒，范围 1–3600 秒 |
| `--intent-id` | 可选；缺省为 `register-<instance>-g<generation>` |
| `--renew-readiness` | 即使存储的 readiness 尚未过期，也用本次 `/health` 重签收据；定时续期的入口 |
| `--health-timeout-seconds` | 健康探测超时，默认 5 秒，大于 0 且不超过 30 秒 |
| `--transaction-timeout-seconds` | 数据库事务超时，默认 10 秒 |

配方模式以配方中的 plan 和 policy revision 为准：`--node`、`--pool`、`--gateway`、
`--instance`、`--model` 若显式提供，必须与配方一致；其他手动 plan 字段不会覆盖配方，
不要依靠这些参数调整已加载的 plan。`--host-capacity` 是可单独指定的容量输入。

命令成功时输出 JSON，包含 `outcome`、实例身份、fencing token、readiness 摘要，以及
`engine_instances` / `runtime_instance_heads` / `runtime_instance_intents` /
`resource_pools` / `workspace_quotas` 的实际行。输出还包含健康检查 URL；保存或分享前须按部署的敏感信息规则处理。

## 手动模式

没有配方文件时，必须显式给出冻结的 binding 与 plan 字段。`--model` 仅用于操作记录；
真正进入数据库的是 `--template-id`、`--binding-revision-id`、`--manifest-id`、
`--config-digest`、`--topology-digest`、`--qualification-digest` 和容量向量。
如果当前进程已设置 `SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE`，命令默认仍会选择配方模式；
使用手动模式前须在该命令的环境中取消该变量，并确认未传入 `--recipe-file`。

```bash
speechnexus-register-engine \
  --schema speech \
  --engine-url http://127.0.0.1:18100 --generation 1 \
  --model asr-quality --node node-1 --pool asr-batch --gateway gateway-1 \
  --instance instance-1 --template-id template-1 \
  --binding-revision-id binding-rev-1 --manifest-id manifest-1 \
  --config-digest sha256:... --topology-digest sha256:... \
  --qualification-digest sha256:... \
  --architecture discrete_device_memory --service-class batch \
  --loading-policy resident --max-slots 2 --realtime-reserved-slots 0 \
  --peak 0,4000000000,1000000000,1000,0,0 \
  --steady 0,4000000000,1000000000,1000,0,0 \
  --per-slot 0,500000000,250000000,100,0,0 \
  --workspace workspace-default --policy-revision policy-revision-1 --max-attempts 8
```

容量向量固定六项：
`unified,device,host,cpu_millicores,pcm_buffer,scratch`。
`--host-capacity` 缺省为 `steady + per_slot * max_slots`（并至少覆盖 `peak`）；已有
host 的 allocatable 向量不会被静默放大。

## 写入与校验

一个事务内：

- `host_nodes`：按 node 幂等插入；校验 architecture / topology，拒绝 quarantined，
  必要时把非 active 节点置为 active。这是宿主机容量登记的唯一产品写入入口。
- `resource_pools`：按 pool 幂等插入；校验 service class；同 owner 保留 token，租约剩余时间足够时不更新，否则续租；
  另一个存活 owner 直接 `pool_owner_conflict`；过期 owner 接管时 token 必须更大。
- `workspace_quotas`：按 workspace 幂等插入；已有 policy revision 必须一致，
  已有上限不得更小。工作空间配额同样只有本命令写入：`POST /v1/nexus/workspaces`
  只建 `speech_workspaces` 行，不产生配额；配额缺失时公开 Job 创建返回
  `422 workspace_not_configured`，重试不会改变结果。
- `engine_instances` / `runtime_instance_heads` / `runtime_instance_intents` /
  `coordination_outbox` / `runtime_intent_deliveries`：走既有
  `create_in_transaction` + `observe_in_transaction`，所以 generation 单调、
  实例不得重复 ready、fencing、容量和 readiness 来源仍由领域事务校验。
  操作员确认不需要向节点控制器投递；命令将该事件仍处于 `unsent` 的投递记录标为
  `blocked`，并记录 `operator_attested`，防止投递 worker 再发送该意图。
- readiness 的 `evidence_digest` 来自本次真实 `/health` 探测（URL、状态码、
  body SHA-256、观察时间）和操作者提供的实例身份；这是运维确认，不是节点控制器
  的观测或模型资格证明。写入观察中的 `observed_peak_memory` 来自批准计划的 peak，
  不是该健康检查实测的内存峰值。

重复执行完全相同的注册返回 `already_ready`，不新增实例、head 或 intent；若存储的
readiness 已过期，则用本次 `/health` 重签 readiness 并更新 `ready_at_us`，不会新建
实例。同一 generation 但配置不同返回 `instance_config_conflict`。低于 high water 的
generation 返回 `stale_instance_generation`。当前 generation 仍 ready 时注册更高
generation 返回 `previous_generation_active`。

## 续期与观测

准入每次创建都会核对 readiness 的有效期（`verified_at_us <= 当前时间 < expires_at_us`）。
收据由 `--readiness-ttl-seconds` 决定（默认 86400 秒），过期后准入返回
`503 engine_not_ready`（`retryable: false`：重签收据是运维动作，`retryable` 只表示
"同一请求无需带外改动即可成功"）而不是存储故障的 `job_unavailable`；重新登记同一实例即可
放行同一请求（同一 Idempotency-Key 重放），不会新建实例。其余引擎侧原因各有自己的码：
`503 engine_state_mismatch`（身份/世代/拓扑/fencing 不符）、`503
engine_resource_disabled`（实例、池或审批未激活）、`503 recipe_not_admitted`（与已批准
配方不一致），它们都不表示存储故障。

续期必须在真实 `/health` 探测后重签收据，不能只改数据库；定期任务用
`--renew-readiness`，它在收据仍然有效时也强制重签。重签保留**存储里那份**身份（
`request_document` 里的实例世代、fencing、拓扑与资格），只更新时间戳与探测证据：准入逐字段
比对收据与存储的计划，用本次运行解析出的计划去签，会在计划或 fencing 世代变化后写出一份
「时间新鲜但谁也不认」的收据，而命令本身看起来仍然成功。存储的意图属于已被取代的 fencing
世代、或请求文档解不出时，续期直接返回 `reconciliation_required` 并说明要新登记一个世代，
不写收据。

```bash
speechnexus-register-engine \
  --schema speech --engine-url http://127.0.0.1:18100 \
  --instance instance-asr-1 \
  --readiness-ttl-seconds 86400 --renew-readiness
```

续期**不带** `--generation`：正在服务的是哪个代次由控制器的账本
（`runtime_instance_heads.current_generation`）决定，命令自己去读。把代次写死在定时任务或
清单里，会在控制器换代之后继续给旧代次续命，或每次都返回 `stale_instance_generation`
（消息里带上当前代次），而这两种都不会有人发现，直到回执耗尽、准入转成不可用。还没有 head
的实例（也就是从未登记过）无法解析代次，命令返回 `generation_required` 并提示首次登记要显式给
一个。

账本的代次与节点实际准备好的代次是两套计数，没有任何机制让它们一起走。实测过一次：账本读 1、
节点读 11，而真正在服务的 Pod 是第 11 代，续租照旧成功、报告照旧说 `valid` 且剩余 24 小时。
配了 `SPEECHNEXUS_CONTROLLER_API_URL` 与 `SPEECHNEXUS_CONTROLLER_API_TOKEN` 之后，命令在签名
之前先问节点「你准备好的是哪一代」：

| 情况 | 结果 |
| --- | --- |
| 两边一致 | 照常签发收据 |
| 两边不一致 | `instance_generation_mismatch`（退出码 4），消息同时给出两个数字与两条出路：把节点那代登记进账本，或按账本那代重新 prepare |
| 控制器问不到 | `controller_unreachable` / `controller_refused`（退出码 5） |
| 只配了一个变量 | `controller_not_configured`（退出码 2） |
| 两个都不配 | 不检查（本地 compose 形态） |

未知不算健康：问不到控制器时拒绝签名，而不是跳过检查。`speechnexus-engine-readiness` 也做同一
比较，不一致或问不到时把该行降级为 `invalid`（`reason` 为 `instance_generation_mismatch` 或
控制器错误码），不等 24 小时窗口自然到期（[#1282](https://github.com/hrygo/SpeechNexus/issues/1282)）。

### 确定不一致即作废旧收据

报告变红只是给操作者看的；准入读的是**已签发的收据**，那张旧收据在自己窗口到期前仍然放行
`create`。所以「续租发现确定不一致」本身是一个显式动作：往 `runtime_readiness_voids` 追加一行，
写清实例、账本哪一代、节点报的哪一代、原因（`instance_generation_mismatch`）、来源（`renewal`）
与当时的完整分歧说明（[#1286](https://github.com/hrygo/SpeechNexus/issues/1286)）。

两种情形在这里**分开**，这是判据而不是实现细节：

| 控制器怎么答 | 续租行为 | 作废行 |
| --- | --- | --- |
| 报出另一个代次（确定不一致） | `instance_generation_mismatch`（退出码 4） | **写一行** |
| 不可达/超时/拒绝/响应不合格式（不确定） | 同名控制器错误码（退出码 5） | 不写 |
| 两边一致 | 照常签发 | 不写 |

不确定不写，是因为一次配置写错不应该立刻打断生产准入；报告仍然分得开这两种情形——确定的记
`instance_generation_mismatch`，不确定的记控制器自己的错误码。

准入与小时报用**同一条规则**判作废是否仍然适用：`voided_at_us >= 收据的 verified_at_us`，
定义点在 `speech/domain/readiness_void.py`，读法（「这一实例代次最近一次作废的时刻」）只有
`readiness_void_schema.latest_void_at_us_expression` 一处。命中时：

- 准入拒绝，内部分码 `instance_generation_mismatch`，公开响应仍是契约里的
  `503 engine_state_mismatch`（契约的公开词汇表没有「只属于代次」的码，新增要走契约变更）；
- 小时报把该行标 `invalid`、`reason=instance_generation_mismatch`，并在 `remediation` 里点名
  审计表。

**作废不会被撤销，会被覆盖。** 修好控制器后重跑 `speechnexus-register-engine --renew-readiness`，
新收据的 `verified_at_us` 晚于 `voided_at_us`，同一条规则自动判定作废与它无关，准入恢复。表是
只追加的：没有 `UPDATE`/`DELETE` 授权面，所以「撤销」只能通过写一条更晚的收据证明这一代真的
健康了。审计行按 `(instance_id, instance_generation, observed_generation)` 去重，5 分钟一次的
续租在同一个分歧上只留一行。

授权面是 `readiness_void_writer_grants`（逐列 `INSERT`）与 `readiness_void_reader_grants`
（`SELECT`）；两者目前都**没有自动调用点**，与 `generation_adoption_*_grants` 同为按需授予的
声明——参考装配里续租以 bootstrap owner 凭据运行，Owner 权限已覆盖这条写入。**准入角色**的读面
要重放一次 `scripts/dev-env/provision-job-roles.py`（或 `deploy/cluster/provision-roles.py`）：
`public_job_admission_grants` 已经把这张表加进 `_READ_TABLES`，不重放时创建路径会把每次拒绝答成
`storage_rejected`（缺 SELECT），而不是 `engine_state_mismatch`。

### 把账本那一代收敛到节点那一代

`instance_generation_mismatch` 有两条出路，区别在于**动不动运行中的引擎**：按账本代重新 prepare
要停掉正在服务的第 11 代；让账本收养节点那一代则不改运行态。收养走
`speechnexus-adopt-generation`，它是显式的运维动作，不是自动收敛：

命令要一个能写协调账本的身份（迁移属主，或按声明授予协调写者与
`generation_adoption_writer_grants` 的身份）；它写的是既有的协调表加上审计表，不需要新的授权面。

```bash
speechnexus-adopt-generation \
  --database-url "$SPEECHNEXUS_MIGRATION_DATABASE_URL" \
  --engine-url http://engine-instance-asr-1-11:8080 \
  --instance engine-instance-asr-1 --node node-megacube-1 \
  --operator-id "$OPERATOR_ID" \
  --controller-api-url "$SPEECHNEXUS_CONTROLLER_API_URL" \
  --controller-api-token "$SPEECHNEXUS_CONTROLLER_API_TOKEN"
```

它读控制器的头取得节点证词，然后在一个事务里：把节点那一代写成 `ready`/`steady` 的实例行、
补一条已成功的 prepare 意图、把账本中要退役的那一代标为 `released`、推进
`runtime_instance_heads.current_generation` 到节点那一代、把 `resource_pools.fencing_token`
抬到节点的 token、追加一行审计。三件容易做错的事在这里是判据而不是注释：

- **容量向量不动。** 同一台物理引擎仍持同一份 `steady` 预算，收养只改「哪个实例身份持着它」。
  退役的旧代以 `released` 记账但**不减预算**——减了就是把这个还在跑的引擎的容量还回池子。
  `host_nodes.held_*` 与池预算前后逐字相同（测试比对前后快照）。
- **池的 epoch 必须跟上节点。** 不抬就等着下一次续租以 `stale_fencing_token` 失败；节点的
  token 落后于池则拒绝收养，因为那意味着同一 epoch 会有两个写者。
- **拒绝即零写入。** 节点既没说停过（`stopped_generations`）也没说那一代没跑起来
  （`voided_generations`）时，命令以 `previous_generation_stop_unconfirmed`（退出码 4）拒绝，
  整个事务回滚，8 张关系的前后快照逐字相同。确实取不到证词时才用
  `--accept-missing-stop-evidence`，审计行会记 `previous_stop_evidence = missing`。

并发下只有一个收养提交，另一个得到 `version_conflict`（退出码 4）——它拒绝的是自己规划期间被
移动过的头，重跑后得到 `outcome=aligned` 与零写入。命令**不签就绪收据**：收养之后重跑一次
`speechnexus-register-engine --renew-readiness`，让收据签在节点真的准备好的那一代上。

审计在 `runtime_generation_adoptions`（迁移 `0071_generation_adoptions`，只追加）：
`instance_id, adopted_generation, ledger_generation, node_high_water, node_last_fencing_token,
previous_stop_evidence, operator_id, adopted_at_us, document`。`document` 存节点头的原样证词、
收养前的账本快照、池 epoch 前后与健康探针结果。

已知缺陷：参考部署没有集群内的自动信号覆盖收据状态（`/readyz` 有意不因过期失败，
报告命令不被 Compose 调度，启动闸门只打印一次），跟踪
[#845](https://github.com/hrygo/SpeechNexus/issues/845)。定时续期只缩短窗口，不消除该缺口。

输出 JSON 的 `readiness.state` 是本次运行发现的窗口（`valid` / `expiring` /
`expired`），`readiness.renewed` 表示是否重签；窗口为 `expiring` 或 `expired` 时
另在 stderr 输出 `warning: readiness ...`，因此定时任务的日志本身就是预警信号。使用缺省 `--host-capacity` 的注册还可能出现第二条 `warning: host ... cannot hold another instance of this shape under the current holds`（含逐维剩余量、再一个实例的需求与三条出路）；stdout 的 JSON 不变。
不带 `--renew-readiness` 的登记只在收据已过期时重签，所以定时间隔应短于
`--readiness-ttl-seconds`。

只读观测用 `speechnexus-engine-readiness`，它不写库、不探测引擎，以只读会话读取
每个 `ready` 实例的收据，按数据库时钟输出一行 JSON 与一行汇总：

```bash
speechnexus-engine-readiness --warn-within-seconds 21600
```

每行给出 `readiness_state`（`valid` / `expiring` / `unobserved` / `expired` /
`missing` / `invalid`）、`expires_at_us`、`remaining_seconds`（已过期为负）、
`observed_seconds_ago`（距上次探测重签多久）和 `remediation`；汇总给出各状态计数与
`unusable`。

`readiness_state` 就是准入用的那一份判定，两者不会给出相反答案：判定按收据的**身份**
（实例世代、fencing、拓扑、资格、批准计划）和声明窗口一起看，只看窗口会把「窗口还没走完、
但写的不是这份计划」的收据误报成 `valid`。判定不通过时该行额外带 `reason`，点名是哪个字段
或哪一步解码不通过；`expires_at_us` 为 `null`，因为不可用的收据不产生任何可用容量。任一实例 `expired` / `unobserved` / `missing` / `invalid` 时退出码为 `5`
（`EXIT_UNAVAILABLE`），`--fail-on-expiring` 让 `expiring` 也返回非零，供监控在创建失败
前告警。`--warn-within-seconds` 默认 `21600`（TTL 的四分之一），只是上报阈值，不改变
准入判定。

`unobserved` 与 `expired` 是两个不同的事实：前者表示声明窗口还没走完，但**已经超过新鲜度
窗口（15 min）没有探测重签**，准入同样拒绝（`503 engine_not_ready`）——回执只说明签字
那一刻引擎在。它由 `engine-readiness-renew`（每 5 min）持续续租消除；如果状态长期停在
`unobserved`，先查续租任务能否探测到引擎，而不是先改回执。

命令未明确成功时，应查询原实例、generation、intent 和池 owner，再决定是否按原参数重试。
数据库提交回执丢失时结果可能未知；即使命令输出“no registration was committed”，也不能仅凭
该错误文案断定事务未提交，更不能换 generation 或身份盲目重试。

## 验证 SQL

以下示例使用 `speech` schema；若注册时使用其他 schema，应替换为同一个经批准的 schema。

```sql
SELECT instance_id, instance_generation, instance_state, base_budget_kind
FROM speech.engine_instances WHERE instance_id = '<instance>';
SELECT instance_id, current_generation, generation_high_water
FROM speech.runtime_instance_heads WHERE instance_id = '<instance>';
SELECT target_node_id, intent_id, intent_state,
       observation_document IS NOT NULL AS has_observation,
       readiness_document IS NOT NULL AS has_readiness
FROM speech.runtime_instance_intents
WHERE instance_id = '<instance>';
```

`engine_instances.instance_state` 应为 `ready`、`base_budget_kind` 为 `steady`，
`runtime_instance_heads.current_generation` 等于注册的 generation，intent 为
`succeeded` 且 observation/readiness 均非空。这些查询只检查登记状态和文档是否存在，
不检查 readiness 的有效期，也不证明当前仍可准入；收据窗口用
`speechnexus-engine-readiness` 核对（它按数据库时钟分类 `valid` / `expiring` /
`expired`），池 owner 租约与实际资源、资格事实仍须分别核对。

## 边界

- 不修改 `contracts/`、`packages/`，不需要新迁移。
- 不创建或修改 binding 发布；配方中的 binding/revision 必须与后端实际使用的私有
  配方一致，否则准入会以 `recipe_mismatch` 拒绝。
- 该命令不执行真实转写、不启动节点控制器、不验证 GPU 模型；这些仍由对应执行与
  资格任务分别取证。
- 单元回归（不连数据库）：`uv run pytest tests/unit/backend/test_engine_registration.py
  tests/unit/backend/test_engine_registration_transaction.py
  tests/unit/backend/test_engine_readiness_report.py -q`。真实 PostgreSQL 链路
  见 `tests/integration/test_engine_registration_pg.py`。
