---
title: "下一交付切片：准入预算、取消返还与镜像证明"
status: active
date: 2026-11-29
scope: "#1250 #1234 #1235 #1253 #1213 #1217 #1273 #1244"
---

# 下一交付切片：准入预算、取消返还与镜像证明（2026-11-29）

本文件是实施计划，按仓库约定保留决策过程、判据与顺序理由；终态行为以代码、契约与有效设计文档为准。
核验基线 `main@76b3b11f`（2026-11-29）。文中「已实测」指本会话跑过的命令；「代码核对」指读过实现并给出
位置；「未验证」指需要集群或真实拓扑才能取得的事实。全部现场项在本会话都属「未验证」：本机 `kubectl`
只有 `docker-desktop` 上下文，没有 MegaCube k3s 的 kubeconfig，见 §11。

## 1. 范围与不做什么

本轮把六条方向排成一条可执行顺序：**#1250（含 #1234 判据）、#1235、#1253、#1273+#1244、#1213、#1217**，
加上三条必须并列的项（#1280 的部署态定版、#1245/#1241 的「为什么拒绝」、#1248 的现场收口）。
只产出计划、判据与顺序；不改产品代码、不改契约、不动集群与运行态、不建 issue。

## 2. 事实基线（逐条核对，不采信交接叙述）

### 2.1 六条方向在 `76b3b11f` 上的实际状态

| 方向 | 代码/部署事实 | 缺口 | 证据级别 |
| --- | --- | --- | --- |
| #1250 派发器位置 | 算力面 compose 已无 `dispatch` 服务，文件头写明原因（`deploy/cluster/compute/compose.yaml:2`）；应用面有 `job-dispatch` Deployment，`replicas: 1`、`strategy: Recreate`（`deploy/cluster/app-plane/workers.yaml:130`）；认领已收敛为一笔事务的 `claim_batch`（`packages/portable-sql/src/speechnexus_portable_sql/claims.py:666`），桶租约在 `finally` 归还（`claims.py:692`），派发侧 `_claim` 只调它一次（`backend/src/speechnexus_backend/speech/infrastructure/job_dispatch_postgres.py:441`） | issue 判据里的三条**现场**项从未跑过：空闲 `queued → running < 5 s`、停派发器 60 s 后 10 s 内消化且无 `execution_deadline_expired`、算力面无 dispatch 容器的留痕 | 代码核对；现场未验证 |
| #1234 判据 | 见上；「跑满 512 次 `read_fence`」的形态已消失（整圈扫描在一笔事务内），但「整圈扫」本身是**有意保留**的取舍（`claims.py` `claim_batch` docstring） | issue 要求的两条量化判据没有产出：同拓扑下 `claim < deadline/4`（< 30 s）、`pg_stat_activity` 里 `sn_job_dispatch` 的 `idle in transaction` 为 0 | 代码核对；现场未验证 |
| #1235 取消返还 | 取消受理在**同一提交**里把 canonical 行关掉（`backend/src/speechnexus_backend/speech/infrastructure/public_jobs_postgres.py:1004` 起：`pending → cancelled`、`running → cancelling`，并 `UPDATE coordination_jobs SET job_state='cancelled'`），但**不释放租约**；立即确认路径只在「外部观察为已验证停止」时释放（`backend/src/speechnexus_backend/speech/application/job_cancellation.py:112`）；排队任务没有可停算力，于是走两条兜底：①`job-cancellation` CronJob 每分钟一次（`deploy/cluster/app-plane/reconciler-deployment.yaml:11`），对「已 cancelled」的受理重试同一幂等释放（`backend/src/speechnexus_backend/runtimes/job_cancellation_runtime.py:260` 的 `UnconfirmedCancellationSettlement` 在 5 分钟确认窗口后判一次）；②`lease-reconciler` 每 5 分钟（`deploy/cluster/app-plane/reconciler-deployment.yaml:11`）按一条单点谓词清扫（`backend/src/speechnexus_backend/speech/infrastructure/lease_reconciliation_sql.py:72`） | 取消路径不按「是否已提交执行」分叉，**用户取消排队任务后仍会短暂 429**；「≤1 轮清扫」这个说法依赖两个调度器与网关可达，不能当成 5 分钟上界 | 代码核对；现场未验证 |
| #1253 续租地址 | `in-cluster` 拓扑渲染的 `readiness-env` 已经指向稳定 Service（`deploy/cluster/app-plane/render-config.py:90` 的 `ENGINE_SERVICE_HEALTH_URL`，`:140` 分支；Service 定义在 `deploy/cluster/app-plane/engine-service.yaml:1`，注册 Job 已用同一地址 `deploy/cluster/app-plane/register-engine-job.yaml:47`）；`data-plane`/`tunnel` 拓扑仍写宿主环回（`render-config.py:138`） | 现场 `readiness-env` 究竟来自哪个拓扑**未知**；`deploy/cluster/README.md` 的「引擎地址链」一节仍把续租写成宿主环回并给出「Pod 换 IP 后手工两步」 | 代码核对；现场未验证 |
| #1253 续租失败面 | `DEFAULT_READINESS_FRESHNESS_US` = 15 分钟（`backend/src/speechnexus_backend/speech/domain/runtime_observations.py:223`，续租每 5 分钟），未再签的回执判 `unobserved`；准入映射为公开码 `engine_not_ready`（`backend/src/speechnexus_backend/speech/domain/admission.py:457`），报告文案明确让运维「检查续租任务」（`backend/src/speechnexus_backend/speech/domain/job_admission_readiness.py:248`） | 「续租失败已经是回执耗尽**之前**的产品侧事实」这一点成立；但公开 code 只到 `engine_not_ready`，不点名「续租连续失败 N 次」。这是产品决定，不是缺陷 | 代码核对 |
| #1273 部署期镜像检查 | `deploy/`、`scripts/` 下读节点镜像库的代码 **0 条**（`grep -rn "RepoDigests\|imageID\|crictl\|containerd" --include=*.py deploy/ scripts/` 无命中）；`deploy/cluster/README.md` 无 `image_digest` 行；唯一防线是运行期 `prepare` 隔离（`node-controller/src/speechnexus_node_controller/infrastructure/kubernetes_runtime.py:741` 的 `_require_approved_image`，比较在 `:757`） | 整条部署期检查不存在 | 代码核对 + 已实测 |
| #1244 digest 口径 | 模板写的是 containerd 的 manifest digest（`deploy/cluster/compute/approved-templates.json:6`）；口径差异已进文档（`docs/components/node-controller.md` 的「镜像证明」一节） | 模板**不声明**面向哪个运行时（无 `digest_kind`），两个驱动共用同一份文件；「docker vs containerd 对照」只在 issue 里，没进仓库 | 代码核对 |
| #1213 键锁顺序 | minutes/meetings 族父行先行（`backend/src/speechnexus_backend/workbench/infrastructure/postgres_minutes_tasks.py:214` 的 `FOR UPDATE`，键锁在 `:312`）；versions/deletions 族键行先行（`postgres_versions.py:798`，父行 `FOR UPDATE` 在 `:535`/`:608`） | 顺序仍相反；`tests/integration/test_workbench_keyed_lock_pg.py` 有 11 条串行化用例，**没有**一条「反向顺序 + 同桶碰撞」的真死锁用例 | 代码核对 + 已实测 |
| #1217 表集合 | `tests/integration/test_coordination_foundation.py:318` 仍是手写集合，减法链已长到 17 项 | 见 §2.3 的新发现：按 issue 原方案直接做会立刻变红 | 代码核对 + 已实测 |

### 2.2 与交接背景不一致的地方（本会话推翻的叙述）

1. **#1231 不是待办**：`workbench` 迁移的占位符问题已由 `d32f46cf`（#1290）修好
   （`backend/src/speechnexus_backend/workbench/migrate.py:221` 已改用 `PortableConnection` 包装裸连接），
   issue 于 2026-11-29 关闭。它属于「已修 2 条」之一，不应再进候选。
2. **#1238 也不是待办**：应用面清单已无硬编码镜像 tag，`render-manifests.py` 的 `--check` 把「`image:` 必须是
   `${NAME}` 占位符」钉住（`deploy/cluster/app-plane/render-manifests.py:41` 起），本会话 `grep` 复核一致。
   与 #1238 一起遗留的是**运行态 tag 与 `versions.env` 的一致性**，而 `versions.env` 被 `.gitignore:4` 忽略，
   CI 无法检查——这条可以单开部署期检查（§9 N1）。
3. **#1250 的三项代码项已完成**：位置、删除算力面服务、货真价实的「同一副本」策略都已落地；剩下的是
   **验收**而不是实现。把 #1250 当成「还要改代码」会重复劳动。
4. **#1253 的「续租失败不可见」只对了一半**：15 分钟 freshness（#1266）已经把「没人续签」变成准入拒绝原因，
   早于 24 h 回执耗尽。真正剩的是「地址来自哪份 Secret」与「公开 code 是否要更具体」，后者是产品决定。
5. **#1235 的「≤5 分钟由清扫器归还」需要分开看**：`lease-reconciler` 只认 `lease_state='reserved'`
   （`lease_reconciliation_sql.py:72`），而隔离把租约置为 `quarantined`；因此不同形状走不同路径。
   代码上能确定的是「永久泄漏已消除、路径依赖两个调度器与网关可达」；具体时长与 429 窗口必须实测，
   不能从这段叙述直接继承。

### 2.3 两条本会话新发现（会改变切片大小）

**F1：`#1217` 的原方案在当前仓库做不出来。** issue 建议「从 `speech/infrastructure/*_schema.py` 的 `*_DDL`
派生表名」，但库里 16 张表是由**历史迁移内联 DDL** 建的，schema 模块里没有它们：

```text
migrations/0024_binding_publish_intents.py:13   speech_publication_installation
migrations/0024_binding_publish_intents.py:22   speech_binding_publish_intents
migrations/0025_binding_disable_targets.py:27   speech_binding_disable_intents
migrations/0029_builtin_voice_qualification.py:12,22,28,43,49,62
migrations/0030_builtin_voice_qualification_admission.py:12,22
migrations/0031_tts_settlement.py:12,18
migrations/0055_operator_attestation.py:21,60
migrations/0057_asr_settlement.py:24
```

其中 16 张**全部**出现在该测试现有的手写集合里（多数在 `publication_tables`，少数在
`cancellation_tables`/`qualification_provenance_tables`），这正是「按 `*_DDL` 派生」的最初设计没能
覆盖的部分。如果只按 `*_DDL` 派生，「库里存在但未被声明 → 红」这条方向会**在修复当次就红**，而且红得有道理。
所以 #1217 不是「改测试」，是「先决定声明集合从哪里来」：反向所有权断言、从迁移 AST 收集字面量、
或改写 7 个历史迁移（与仓库「不重写已发布迁移」的既有取舍冲突）。这条决定不做，切片无法开工。

**F2：`deploy/cluster/README.md` 的部序与现场不一致。** README 写「二级：应用面其余单元（未执行）」，
只把两个就绪 CronJob 当一级；而 #1250 的核对与复盘都写明 `api`、`job-dispatch`、`lease-reconciler` 等
已按 `workers.yaml` 在 `speechnexus` 命名空间运行（`workers.yaml` 里 `job-dispatch`、`lease-reconciler`、
`job-cancellation`、`endpoint-generation-check` 都在）。两处不能同时为真：要么 README 落后于现场，
要么现场的 apply 不是受支持的部署形态。这直接影响 #1250/#1253 的「验收」含义，必须先定版（S1 的第一步）。

## 3. 依赖图与边的原因

```text
                          ┌──────────────────────────────────────────┐
                          │ S1 #1250 验收 + 现场定版（只读，无代码）   │
                          │  产出：units/images/topology/claim 基线   │
                          └───────┬───────────────┬──────────────────┘
             ┌────────────────────┘               └───────────────┐
             ▼                                                      ▼
   S2 #1235 取消返还（代码+现场）                       S3 #1253 地址与失败面（决定+文档）
             │                                                      │
             │  同域回归共享（租约/预算/回执）                       │ 若选「新增续租事实」且要建表
             └──────────────────────────────────────────────────────┴──> #1217 必须先做
                                                                             │
   S4 #1273+#1244 部署期镜像证明（离线，独立）                              │
   S5 #1213 锁序与真死锁用例（独立）                                        │
   S6 #1217 表集合派生（独立，成本最高，最后）  <──────────────────────────┘

并列：P1 #1245 → P2 #1241（先稳对外码词汇，再穿透隔离原因）
      P3 #1248 现场收口并入 S1 会话
      P4 #1280 拓扑与部序决定 = S1 的产出；它决定 S1/S2/S3 的「验收」是否可称为受支持形态
```

| 边 | 为什么存在 |
| --- | --- |
| S1 → S3 | #1253 第一条判据是「渲染出来的健康地址是 Service 还是环回」，这取决于现场 apply 的是哪个 `--topology`；不先定版就无法判断该切片是否已经做完 |
| S1 → S2 | #1235 的现场判据（取消后立即 create 成功）必须建立在「派发器正常、账本干净」的基线上；S1 的「停派发器 60 s」注入会留下失败 Job 与租约，必须先做再测取消，否则测的是 S1 的残留 |
| S2 → S3（弱） | 两者都动「准入/租约/回执」同一域，回归集合重叠；先 S2 可以让 S3 的回归在稳定账本上跑 |
| S3 → #1217（条件边） | 若 S3 选「新增续租尝试事实」并建新表，精确表集合用例会立刻红；因此新增表必须先做 #1217，或 S3 明确只用现有表/列 |
| S4 → 后续升级/换运行时 | 部署期镜像检查不挡当前语音路径，但它挡「装配能不能从仓库重建」与「换运行时是否静默出错」；同类问题已出现两次 |
| S5 → 无 | 死锁窗口真实存在，但当前没有并发生产流量命中（工作台未进集群）；它是正确性门槛，不是当前产品路径 |
| S6 → 无（约束） | 不挡任何产品路径；但它是「新增表即红」的闸门，任何加表切片要排在它之后 |
| P1 → P2 | #1241 要把驱动原因穿透到平台事实，会改观测 DTO 与契约；先把 #1245 的对外拒绝码词汇稳住，避免一次改两层 |

## 4. 推荐执行顺序（按「挡住哪条产品路径」排）

| 顺序 | 切片 | 挡住的产品路径 | 为什么在这个位置 |
| --- | --- | --- | --- |
| 1 | S1 #1250（含 #1234 判据）+ 现场定版 | 文件语音异步 Job 的可重复验收；迁移收尾的最后一关 | 不需要改代码，却把三条未测量事实与「现场到底是什么」一次变成事实；后面两条的判据都建立在这份事实上 |
| 2 | S2 #1235 取消返还 | 「取消 → 重新提交」这条用户路径（当前会 429） | 六条里唯一仍在生效的用户可见缺陷；修复只需在取消事务里同锁证明「从未提交」，不用新事实 |
| 3 | S3 #1253 地址与失败面 | 就绪回执的生命周期（换代会话后准入是否仍放行） | 半条已接好（in-cluster 渲染 + freshness）；剩下的是一次产品决定与文档事实化，放在 S1 之后成本最低 |
| 4 | S4 #1273+#1244 | 部署可重建性与换运行时资格（不挡「今天能不能跑」） | 完全离线可做、风险最低、收益最长；它是后续任何升级/迁移的前置 |
| 5 | S5 #1213 | 工作台并发正确性（工作台进集群后才成为产品路径） | 需要真 PG 双连接编排与新用例，放在三项验收之后避免拖慢节奏 |
| 6 | S6 #1217 | 不挡产品；挡「新增一张表就让 CI 红」的返工税 | 成本最高、不确定性最大（F1）；做成闸门而不是交付 |
| 并行 | P1 #1245、P2 #1241 | 「平台说不出为什么拒绝」 | 与 S1–S3 共享拒绝原因事实面，但不改调度与租约；P1 可插在 S3 之后 |
| 并行 | P3 #1248 现场收口 | 过期租约回收入口是否真的在跑 | 与 S1 同一会话完成，不额外占窗口 |

**为什么不是这个顺序之外的选择。** 按容易程度排会得到「#1245（小）→ #1217（测试）→ #1235 → …」：
它把用户可见的 429 与迁移收尾的最后一个验收项推到后面，重复上一个迭代 I1/I2 排过、但没有验收的部分。
按「新代码量」排会把 S4 提前，但 S4 不挡任何当前产品路径。按 issue 列表顺序排（#1213/#1217 在前）会让
工作台代码先于「工作台进集群」的决定，改出一个没有运行场景的正确性修复。

## 5. 切片规格

统一口径：每条判据都要能**红**；证据贴原始命令与输出，而不是转述；结论分「已实现 / 已验证 / 未验证」。

### S1 — #1250 现场验收（含 #1234 判据）与部署态定版

- **范围**：只读采集 + 三项现场判据 + 证据归档。产出 `docs/validation/` 下一条过程记录（命名
  `2026-11-29-*.md`）以及一份部署态快照。
- **不做**：不调 `timeout_seconds`/deadline，不改认领扫描范围，不动桶数，不删 `lease-reconciler`，
  不在本轮执行 #1280 的切换。
- **AC**
  1. **定版**：`kubectl -n speechnexus get deploy,sts,cronjob -o wide`、Pod 镜像 tag 表、
     `grep '^PYTHON_IMAGE=' deploy/cluster/versions.env`、算力面 `docker ps` 三方一致；不一致即红并落表。
  2. `kubectl -n speechnexus get deploy job-dispatch -o jsonpath='{.status.readyReplicas}/{.spec.replicas}'`
     为 `1/1`；算力面 `docker ps --format '{{.Names}}' | grep -c '^dispatch$'` 为 0。
  3. 空闲时依次建 3 个 Job，`queued → 派发` 的耗时取三次最大值，必须 < 5 s：
     ```sql
     SELECT j.job_id, j.created_at_us, s.dispatched_at_us,
            s.dispatched_at_us - j.created_at_us AS queued_to_dispatch_us
     FROM speech_jobs AS j
     JOIN submit_intents AS s ON s.operation_id = j.operation_id
     ORDER BY j.created_at_us DESC LIMIT 3;
     ```
  4. `kubectl -n speechnexus scale deploy/job-dispatch --replicas=0` 停 60 s，期间建 3 个 Job；
     恢复 `--replicas=1` 后 10 s 内被领走，且本次实验窗口内
     `error_code='execution_deadline_expired'` 计数为 0、`coordination_jobs.job_state='claimed'` 计数为 3。
     恢复后必须跑一次 `lease-reconciler` 并贴出本次实验产生的租约全部 `released`（若输出 0 候选，
     说明没有残留，同样成立），作为探针自带清理的证据。
  5. #1234 的两条量化判据同批采：派发器日志里一轮 claim 的墙钟耗时 < 30 s（= deadline/4）；
     一轮 claim 期间每 1 s 采样
     ```sql
     SELECT count(*) FROM pg_stat_activity
     WHERE usename LIKE 'sn_job_dispatch%' AND state = 'idle in transaction';
     ```
     60 次采样的最大值必须为 0。
- **注入即红**：第 4 条在 `replicas=0` 的 60 s 内，积压必须**没有**被消化（否则说明有第二条认领路径，
  与「只有一个 Deployment」冲突）；第 5 条把采样挪到「停派发器 + 3 个 Job」之后，若出现
  `idle in transaction` 或单轮 > 30 s 即红。
- **证据要求**：上面每条命令与其原始输出进 `docs/validation/2026-11-29-admission-claim-budget.md`；
  PR 描述只放结论与文档链接。
- **工作量**：3–4 人时（含集群访问窗口与文档）。
- **风险与回退**：`scale 0` 是运行态变更，须在无真实用户窗口执行；实验产生的失败 Job 由第 4 条最后一步
  的清扫证据收口。出现异常时恢复 `replicas=1` 并复查 AC 2。
- **需拍板**：验收阈值是否就用 issue 原文的 5 s / 10 s？停滞窗口选 60 s 还是 90 s（120 s 截止下 60 s
  余量只够一次轮询）？

### S2 — #1235 取消返还：同锁证明「从未提交」，受理后立即归还

- **范围**：在取消受理事务里，于 canonical Job 行锁下证明两件事同时成立——`coordination_jobs.job_state`
  仍为 `pending`（claim 的 CAS 只在 `pending` 上成功），且该 Job 没有 `submit_intents` 行（提交侧同样
  先取这把行锁）。成立则在受理提交后立即调用现有幂等释放（`LeaseService.release` 同一个实现，
  经 `CancellationCapacity`），失败保留 `reserved` 作为重试标记；`lease-reconciler` 与 5 分钟确认窗口
  **保持不变**作为兜底。
- **不做**：不移除任何清扫器，不改 5 分钟窗口，不改隔离/`quarantined` 语义，不为「已提交执行」的取消
  造新终态，不新增表。
- **AC**
  1. 新集成用例（真 PG）：建 3 个 `due_at` 在未来 60 s 的 Job（保证未被 claim）→ 取消 →
     三个租约 `lease_state='released'` 且 `budget_released_at_us` 非空 → 同 workspace 立即 create 成功。
     旧行为下同一用例必须红（`job_capacity_exhausted`）。
  2. **注入即红**：把「从未提交」判据改成恒 `False`（等价于回到今天的路径）→ 用例 1 红；
     把判据改成恒 `True`（等价于对所有取消都释放）→ 用例 3 红。
  3. 反向用例：一个已领走且已提交执行的 Job 被取消 → **不得**立即释放，仍必须等停止证据；
     取消后租约保持 `reserved`，由确认/清扫路径处理。
  4. 既有回归全绿：`tests/integration/test_lease_reconciliation.py`、
     `tests/unit/backend/test_lease_reconciliation.py`、`tests/integration/test_job_cancellation*`。
  5. 真拓扑：取消 3 个排队 Job → 立即 create 3 个成功（贴请求与 SQL 前后对比）。
- **不变量单点**：「从未提交」的谓词必须复用 `lease_reconciliation_sql.py` 已有的那一份（或抽成一处），
  不允许在取消路径手写第二份判断；加一条「同一判定文本全仓只允许出现一次」的检查。
- **证据要求**：PR 内测试输出、注入前后的红绿对照、真拓扑 SQL 输出。
- **工作量**：8–12 人时。
- **风险与回退**：释放发生在受理提交之后，存在「已 cancelled、租约仍 reserved」的短窗口——这正是
  `lease-reconciler` 的职责，保持它不变即可。回退：删除分支即回到清扫器路径（用例 3 保证不误放）。
- **需拍板**：(a) 立即归还（推荐，做法如上；代价约 1 天 + 两条新用例，用户取消后可立即再提交）：
  (b) 接受「有界归还」（零代码，补判据与文档即可；代价是用户最多等到确认窗口/清扫轮次，且依赖两个
  调度器与网关可达）。若选 (b)，本切片降级为 2 人时的判据+文档。

### S3 — #1253 就绪续租的地址与失败面

- **范围**：①用 S1 的定版结果判定现场 `readiness-env` 来自哪个拓扑；②更正 `deploy/cluster/README.md`
  的「引擎地址链」一节，把「续租走宿主环回、Pod 换 IP 后手工两步」改成当前事实，并写清 gateway→shim
  仍是唯一需要人工跟随易变地址的位置；③按 §S3 拍板结果决定是否增加续租失败事实。
- **不做**：不做 #1280 的完整切换，不改 gateway→shim 链，不引入 NodePort，不动 15 分钟 freshness。
- **AC**
  1. `kubectl -n speechnexus get secret readiness-env -o jsonpath='{.data.SPEECHNEXUS_ENGINE_HEALTH_URL}' | base64 -d`
     与 S1 记录的拓扑一致；若为 `in-cluster`，值必须是 `http://engine-asr-1:18190/health`。
  2. 让引擎换一次代（或删掉当前 Pod）：**不改任何文件**，5 分钟内
     `kubectl -n speechnexus create job --from=cronjob/engine-readiness-renew renew-manual` 成功，
     回执 `instance_generation` 等于账本当前代。
  3. **注入即红**：把 `readiness-env` 的地址改成不可达端口 → 小时报 Job `Failed`；且
     `GET /v1/nexus/jobs/admission-readiness` 返回 `status=degraded`、`cause` 为非空且 `detail` 里
     含续租/health probe 的可读指引；改回后恢复 `admitting`。
  4. README 中「Pod 重建换 IP 后按顺序做两步」不再被描述为续租所需；该步骤若保留，只能挂在 gateway shim 下，
     并写明它是当前唯一的手工跟随项。
  5. 若拍板选「点名续租失败」：新增事实必须用现有表/列（不建新表），并在 AC 3 的 `detail` 中可见。
- **证据要求**：Secret 解码值、换代前后的回执与账本代次、注入前后两次报告 JSON。
- **工作量**：4–8 人时（取决于 AC 5）。
- **风险与回退**：改 Secret 会让续租短暂失败；在 15 分钟 freshness 窗口内完成并复查。回退：apply 旧 Secret。
- **需拍板**：(i) 以 15 分钟 `unobserved` + `engine_not_ready` 文案为「续租失败」的可观察面（推荐，零新增事实）；
  (ii) 要求报告点名「续租已连续 N 次失败」→ 需要新增持久事实（优先加列而非建表，因为建表会把 #1217 顶到前面），
  代价是迁移 + 契约/API 字段 + 一条新守卫；(iii) 只在运维小时报体现，不进产品接口。

### S4 — #1273 + #1244 部署期镜像证明（一个 PR）

- **范围**：新增 `deploy/cluster/check-image-proof.py`（沿用 `deploy/cluster/check-parity.py` 的
  argparse + `--selftest` + 非零退出形态）：读批准模板与一份「节点镜像库清单」，按目标运行时取值
  （docker 比 config digest / k8s 比 containerd manifest digest）；模板新增 `digest_kind` 声明，
  驱动读到不匹配的 `digest_kind` 时以「模板不是为本运行时批准的」失败（而不是落到隔离码）；
  引擎模板声明 GPU 而部署未声明显存上限时也点名失败（与 #1271 的驱动拒绝同一条规则，取值逻辑复用一处）。
- **不做**：不放宽运行期镜像核对；不做 registry 方案（#1244 的中期方向）；不在集群内起特权 Pod。
- **AC**
  1. 把模板摘要改成构建机的 docker id（#1244 记录的值）→ `--runtime k8s` 非零退出，消息里同时打印
     文件值与节点实际报告值；改回 → 0。
  2. 模板 `digest_kind: containerd-manifest` + `--runtime docker` → 非零并点名两个口径。
  3. 引擎模板 `gpu_device_count > 0` 而部署 env 未声明显存上限 → 非零。
  4. `--selftest` 自带正反例并能证明会红（喂入去掉一条变量的语料 → 失败）。
  5. `deploy/cluster/README.md` 部署步骤里有一行检查命令；`docs/components/node-controller.md`
     补「同一镜像在 docker 与 containerd 下的 digest 对照」与「换运行时 = 重新批准镜像」。
- **证据要求**：四条注入的原始退出码与消息、`--selftest` 输出、README/设计文档 diff。
- **工作量**：12–16 人时。
- **风险与回退**：模板新增字段是「批准输入」的 schema 变更（`template_config.py` 未知字段拒绝，需同批改），
  漏改会让现有模板加载失败——这是**响起**的失败，可接受。回退：删字段与脚本，运行期核对不受影响。
- **需拍板**：(a) 模板按运行时批准（#1244 方案 2，推荐，失败是响的）还是双 digest 并存（方案 1，多一处不同步）；
  (b) 镜像库清单从哪取：节点 ssh + `crictl images -o json`（需要 root）、工作站 `kubectl` 读 Pod `imageID`
  （只能看已运行的镜像）、还是人工导出的 inventory 文件（可离线与 CI 复用，推荐）。

### S5 — #1213 键锁顺序统一 + 真死锁用例

- **范围**：minutes/meetings 族改为「先取键行，再父行 `FOR UPDATE`」（键由 workspace + digest 无读计算，
  `postgres_minutes_tasks.py:214` 与 `:312` 的两次调用可安全换序）；新增确定性死锁用例：会话 A 持该桶的
  键行 → 真实 `enqueue_in_session` 持父行并阻塞在键行 → A 请求父行 → 修复前必然 `40P01`，统一后不再出现。
- **不做**：不改桶数（65536），不退回 `pg_advisory_xact_lock`，不重排其它族的业务语义。
- **AC**
  1. 新用例在统一锁序后全绿；**用注入证明它会红**：把取锁顺序临时改回父行先行（可参数化或加测试专用
     步骤记录器），同一用例如期报 `40P01`。
  2. 两族取锁都出现在本事务第一条可能阻塞的语句之前：用第三个连接读 `pg_stat_activity`
     （`wait_event_type='Lock'`）证明「持父行等待键行」的形状消失；或由步骤记录器断言语句顺序。
  3. 既有 11 条串行化用例全绿，`tests/integration/test_workbench_keyed_lock_pg.py` 的其余站点用例不变绿为
     误通过（逐条核对断言仍在）。
- **证据要求**：注入前红/修复后绿的两次输出、锁等待采样。
- **工作量**：8–12 人时。
- **风险与回退**：换序把「先父后键」变成「先键后父」，可能把死锁换到另一组（同项目不同键）。用
  「同键跨项目 / 同项目跨键」两组合的并发矩阵覆盖。回退：恢复顺序并把用例 skip + 记录原因（
  不能只改断言让它变绿）。
- **需拍板**：真死锁用例进默认 CI（真 PG，预计 +10–20 s）还是只进 nightly/集成矩阵。

### S6 — #1217 精确表集合改为派生

- **范围**：把 `tests/integration/test_coordination_foundation.py:318` 的 17 项手写集合换成派生判定；
  先解决 F1（16 张表由迁移内联 DDL 建）。候选做法：
  - **(a) 反向所有权断言（最小可用）**：遍历 `information_schema`，表 ∈ `SPEECH_UPDATES|GATEWAY_UPDATES`
    → 两个 owner 必须可读；否则两个 owner 都必须被拒；再加「声明集合 ⊆ 库」。零手写表名，
    **失去**「库里有未声明表」这条方向。
  - **(b) (a) + 从迁移模块 AST 收集 `op.execute` 的 `CREATE TABLE` 字面量**作为声明集合的第二来源，
    覆盖 16 张内联表，保住三个方向。推荐。
  - **(c) 把 16 张内联 DDL 收进 schema 模块**：最符合「单一派生点」，但等于改写 7 个已发布迁移，
    与仓库既有取舍冲突。
- **不做**：不改 schema、不改授权、不重排迁移、不为了变绿删断言。
- **AC**
  1. 三个方向各自独立变红：加表不跑迁移 → 红；库里手工建表 → 红；删 DDL 的 `CREATE` 但迁移仍建 → 红。
  2. `grep -c '"speech_' tests/integration/test_coordination_foundation.py` 不随新增表变化（派生后手写
     表名为 0，或只剩登记在唯一例外处的名字）。
  3. 若保留例外，例外只能出现在一处、带来源注释，并有检查防止例外集合悄悄变长。
- **证据要求**：三次注入的输出、派生函数的位置、例外清单的说明。
- **工作量**：12–20 人时（见 §7 低估项）。
- **风险与回退**：AST 解析对 f-string/拼接脆弱；回退到 (a) 并显式写下失去的方向与理由。
- **需拍板**：(a)/(b)/(c) 选一；若选 (b)，是否接受「迁移源文件文本」成为判据输入（读源码文本的检查
  在仓库规则里只能证明「存在」，本切片用它只是收集**声明集合**，行为判据仍在真库上）。

## 6. 合批与必须分开

| 合批 | 内容 | 理由 |
| --- | --- | --- |
| 一个 PR | S4 = #1273 + #1244 | 同一交付物：模板摘要口径 + 部署期检查；同一组文件（新检查脚本、`approved-templates.json`、`node-controller.md`、`README`），拆开会出现「检查已上线但模板没有运行时声明」的中间态 |
| 一个 PR（可） | S1 证据记录 + README 部序更正 | 都是文档；都由同一次现场会话得出。若 S3 判定为纯文档，可并入 |
| 必须分开 | S2（#1235） | 改 `speech/application` + `infrastructure` 的取消/租约路径，需要独立回归（取消、清算、隔离三条路径） |
| 必须分开 | S3（#1253） | 若含产品事实/契约变更，必须独立评审；与 S2 同域但不同失败面 |
| 必须分开 | S5（#1213） | 工作台基础设施 + 新增真 PG 用例，回归面独立 |
| 必须分开 | S6（#1217） | 只动测试与测试支撑；与产品代码零交集，单独回归更快 |
| 不能同批 | S2 与 S6 | S2 若被要求新增表（当前设计不新增），会与 S6 的精确集合冲突；保持「S6 是闸门」的语义 |

## 7. 明确不做

| 项 | 原因 |
| --- | --- |
| 多节点 / 多实例资格（#1301 第 3 项、#1092、O-PHYSICAL） | 需要第二台算力宿主或第二个 `instance_id`；当前装配是单节点单实例，写了也只能验证同一条路径 |
| #1101 / #1102 | 阻塞在外部输入（后续数据库激活资格与搬迁方案），当前没有可执行的判据 |
| #1176 剩余项、#1224、#1225 | 可移植性/schema 债，不挡当前产品路径；#1224 与 #1176 必须同批，且需要单独判断 |
| #1229（算力面 compose 依赖私有文件）、#1230（schema 升级后的权限刷新） | 属「装配可重建性」，但比 #1273/#1244 大；#1230 只在 schema 升级时才痛，本轮先做镜像证明 |
| #1238 | 代码层已由占位符 + `--check` 解决；剩下的「运行态与 `versions.env` 一致」单开部署期检查（§9 N1），不重做本条 |
| #1308（偶发 503） | 缺稳定复现；只保留记录，不在没有复现器时改轮询/回执 |
| #1299 剩余 AC（启动预检 CrashLoop vs 降级） | 需要产品决定「启动失败是拒绝服务还是降级」，且要重启 api；在验收窗口内改启动行为风险过高 |
| 工作台进集群的端到端验收 | 等 #1280 的拓扑与切换决定；先做会在未定形态上验收 |
| 调大 `timeout_seconds` / 改 deadline 起算点 | #1234 已判定方向相反：只会让持锁事务更长 |
| 移除清扫器、把桶租约带出调用、退回 advisory lock | 都是把已关闭的窗口重新打开 |

## 8. 建议新建的 issue（未创建，等 lead 确认）

创建时每张必须原生直属唯一 Epic（`gh issue create --parent <Epic>`），正文只描述范围与 AC，不用正文链接
代替父子关系；建卡后按「快照 → 关联源 → 矩阵」同批刷新需求矩阵。

1. **部署期检查：应用面运行态镜像 tag 必须等于 `versions.env`**
   - 范围：只读检查（或扩展 `render-manifests.py` 的运行态变体），比对 `versions.env`、应用面
     Deployment/CronJob 实际镜像 tag、算力面 compose 容器 tag；`versions.env` 被 gitignore，CI 查不到这段。
   - AC：漂移时非零退出并点名 unit 与两侧 tag；`kubectl set image` 或改 `versions.env` 注入 → 必红；
     一致时 0；`deploy/cluster/README.md`「两面同 tag」判据第 4 条引用该命令。
   - 主 Epic：#342。
2. **部署态快照：把「哪一级已上线」变成可机器比对的产物**
   - 范围：脚本输出 units 存在性/ready/镜像 tag/拓扑（in-cluster / data-plane / tunnel）为 JSON 或表格，
     并与 README 部序的期望集合对照。
   - AC：空集群输出全部 `absent` 且只读退出 0；注入一个未 apply 的 unit → 该行 `absent` 且
     `--expect level-2` 非零；快照可被 S1 的证据文档引用。
   - 主 Epic：#342。理由：F2 的两说必须靠产物收敛，靠人读 README 会再漂移。
3. **工作台应用面进集群后的首个端到端验收（U-FILE / U-PROJECT）**
   - 范围：迁移 Job 成功、`workbench-api` 1/1、web 可达、一次项目/稿件/文件转写的真实链路；
     不含登录/多租户（产品范围外）。
   - AC：`speechnexus-workbench-migrate` Job `Complete`；`runtime_schema_revision` 等于期望值；
     页面→API 的一次真实文件转写 200 且结果落库；四投影归零。
   - 主 Epic：#341（关联 #342），等 #1280 决定后创建。
4. **条件性：就绪回执的续租失败事实**（仅当 S3 选 (ii) 时建）
   - 范围：保存最近一次续租尝试（时间/结果/失败原因），在 `admission-readiness` 的 detail 中可见；
     优先加列，不建新表。
   - AC：注入一次续租失败 → 15 分钟内报告点名「连续 N 次续租失败」；恢复后续租成功清除；不加表。
   - 主 Epic：#338。

## 9. 发布形态与需求矩阵

- 本文件落在 `docs/plans/2026-11-29-next-delivery-slice.md`，并在 `docs/plans/README.md` 的「当前战略规划」
  段落加一行链接；不新建独立文档树。
- **本轮不需要刷新需求矩阵**：没有创建实施 issue、没有改变 PRD 需求、没有新增实现/集成/验证事实，
  因此 `docs/plans/delivery-issues.json`、`github-issues-snapshot.json`、`delivery-tracking.md` 保持不变
  （CI 的 `docs_matrix` 只在这五个输入文件变更时触发，本 PR 不触碰它们）。
- §8 的 N1–N4 一旦获准创建，必须同批刷新：先 `--refresh-snapshot` 抓快照，再由快照离线重渲染矩阵，
  最后把快照、关联源与矩阵一起提交；issue 与需求行的关联必须落到唯一主 Epic。
- 判据文档（S1 证据）走 `docs/validation/` 的日期命名过程记录，避免让「当时的现场输出」进入终态文档的
  引用门禁，同时保留原始证据。

## 10. 最容易低估的切片

**S6（#1217）。** 它看起来是「把测试里的手写集合换成派生」，实际卡在一个结构事实上：16 张表由 7 个历史迁移
内联创建，`*_DDL` 派生覆盖不到；按 issue 原文直接实现，「库里有但未声明」方向会在修复当次就红。
于是这个切片首先是一个**声明集合来源的决定**（反向所有权 / 迁移 AST / 改写历史迁移），然后才是编码；
而三种做法里最符合仓库「单一派生点」的那一种恰好与「不重写已发布迁移」的既有取舍冲突。
按 issue 字面估计（半天改测试）会低估 3–4 倍。

次容易被低估的是 **S5（#1213）**：`40P01` 不是加个并发测试就能稳定复现，必须按「A 持键行 → B 真实
`enqueue_in_session` 持父行并阻塞在键行 → A 请求父行」的顺序编排，否则得到的是概率用例；而仓库规则
不允许用「读源码文本」替代行为判据，所以还得证明注入顺序后它真的红。

## 11. 未验证与限制

1. **无集群访问**：本会话的 `kubectl` 只有 `docker-desktop` 上下文，没有 MegaCube k3s 的 kubeconfig；
   S1/S2/S3 的全部现场判据、`readiness-env` 的实际取值、`job-dispatch` 是否 1/1，均未实测。
2. **未复跑 #1234 的两条量化判据**：`claim < 30 s` 与 `idle in transaction = 0` 只有代码层推断
   （整圈扫描在一笔事务内、桶租约在 `finally` 归还），没有运行态采样。
3. **#1235 的时长是代码路径推断**：未实测「取消排队 Job → create 成功」的真实窗口；
   §5 S2 的 (a)/(b) 成本差按代码面估计，实测后可能变化。
4. **#1253 的现场 Secret 未读取**，因此「已切到稳定 Service」只能算「清单与渲染支持」，不是「现场生效」。
5. **工作量是量级估计**（1 人时 ≈ 1 名熟悉仓库的工程师 1 小时，含回归与文档），未包含等待集群窗口与
   评审排队时间。
6. **#1280 的拓扑结论未定**：它决定 S1/S2/S3 的验收能否称为「受支持的部署形态」，本文件按「先定版再验收」
   处理，没有替它做决定。