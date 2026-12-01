---
title: "Kubernetes 迁移收尾复盘：两套代次、准入窗口与执行终态的核对"
status: active
version: "0.1.0"
date: 2026-11-29
scope: "#1280 #1282 #1283 #1286 #1248 #1295 #1299 #1301"
---

# Kubernetes 迁移收尾复盘与事实核对（#1280 / #1282 / #1286 / #1299 / #1301）

本文件是过程记录，按仓库约定保留时间线与当时事实，不作为终态设计。当前行为以正文引用指向的终态文档、契约与代码为准；结论按「已实测 / 有文档 / 本轮推断」区分，推断被推翻的地方在 §14 显式撤回。

## 0. 范围与证据口径

- 时间窗：2026-11-27 至 2026-11-29，收尾于 `bf74e4fa`。工作对象是 Docker→Kubernetes 迁移的最后一段：数据面搬入集群（[#1280](https://github.com/hrygo/SpeechNexus/issues/1280)）、两套代次计数收敛（[#1282](https://github.com/hrygo/SpeechNexus/issues/1282) / [#1283](https://github.com/hrygo/SpeechNexus/issues/1283) / [#1286](https://github.com/hrygo/SpeechNexus/issues/1286)）、准入窗口与结算（[#1248](https://github.com/hrygo/SpeechNexus/issues/1248) / [#1299](https://github.com/hrygo/SpeechNexus/issues/1299)）、执行终态词汇（[#1301](https://github.com/hrygo/SpeechNexus/issues/1301)）以及容量归还证据。
- 「已实测」指现场命令输出、CI、单测/集成用例或注入实验；「有文档」指终态文档与迁移说明；「本轮推断」指对现场形状的解释，未经独立复核。三者不互相替代。
- 引用口径：issue 给编号链接；文件引用指向当前 `main` 的路径，不写死行号（迁移与文档会在后续提交中移位）；测试名是判据锚点，可按 `uv run pytest <path>::<name>` 重放。
- 未覆盖：真集群上的全部红路径没有重放（把就绪作业指向代次不同的假控制器、收养后的整小时时序、宿主重启后的长窗口运行），文中逐条标注。

## 1. 时间线（保留过程）

| 时间 | 事件 | 提交 |
| --- | --- | --- |
| 11-27 | 续租与小时报开始问节点；两套代次第一次被同一条判定放在一起 | `4f5cc3f7`（#1283） |
| 11-27 | 代次不一致的提示改成两条能走通的路，不再建议平台会拒绝的动作 | `8e6e701f`（#1284） |
| 11-28 | 账本收养节点那一代，`runtime_generation_adoptions` 审计表落地 | `465c9f94`（#1285） |
| 11-28 | 检测即作废：确定不一致写 `runtime_readiness_voids`，未知不写 | `a29e7776`（#1294） |
| 11-28 | 过期未派发租约由协调者回收；两面同 tag 判据写入集群 README | `48fedfaf`、`df6652db` |
| 11-28 | 预检点名对象 + 独立结算进程、端点代次派生与守卫、空批次留痕 | `fed8a5f3`（#1303） |
| 11-28 | 零外发完成以 `not_dispatched` 停止证据收口 | `675a5821`（#1304） |
| 11-28 | 算力面直连 ClusterIP，撤掉宿主端口转发 | `d3cd091a`（#1306） |
| 11-29 | 端点代次漂移接成 5 分钟 CronJob 告警 | `bf74e4fa`（#1307） |

## 2. 两套代次各记一份，静默漂移 31 小时

**现象.** 协调账本 `runtime_instance_heads.current_generation = 1`，节点控制器在自己的意图库里派生出第 11 代，真正在服务的 Pod 叫 `engine-instance-asr-1-11`；每 5 分钟的续租都成功（`renewed=true`），每小时报告说 `valid` 且剩余 `86387` 秒。两套计数从控制器第 11 代准备成功起就没有对齐过，直到 #1283 加入「问节点」的检查才被看见；按本轮操作记录，这段漂移持续约 31 小时（仓库文档未单独记录该时长）。#1275 修的是「续租别照抄清单常量、去读账本」——读对了地方，但那个地方本身没和节点对齐。

**代价.** 就绪收据签的是账本第 1 代——一个没有 Pod 在服务的代次，而准入读的正是这张收据：24 小时窗口内的每次 `create` 都在向一个不存在的实例放行。所有可见面（续租日志、小时报、收据状态）同时为绿，问题只能由「账本数字与 Pod 名对不上」这种人工比对发现。绿而错比红更难排查，因为它把所有排障方向都指向了「没有故障」。

**规则.** 同一事实如果两处各记一份，就必须有一个交叉核对点；发现分歧先降级或拒签（报 `invalid`、拒绝签名），把「不可用」当成诚实状态而不是失败，再谈收敛。检查点：比较只有一处（[`controller_head.py`](../../backend/src/speechnexus_backend/controller_head.py)），报告与续租共用；`test_a_generation_the_node_never_prepared_stops_reading_valid`、`test_an_unreachable_controller_makes_the_report_alert_instead_of_guessing`。

## 3. 收敛要用审计换证据，不是改数字

**现象.** 第一次尝试是「把节点那一代登记进账本」，被 `previous_generation_active` 拒绝（[`engine_registration.py`](../../backend/src/speechnexus_backend/engine_registration.py) 要求上一代 `instance_state='stopped'` 且 `base_budget_kind='released'`）。这个拒绝是对的：第 1 代仍是 `ready` 且未释放，直接跳到第 11 代会让同一台物理引擎有两个账本身份。随后 #1284 修正了误导性提示，指出两条真能走的路：让节点往前滚一代（停 11、备 12，代价是引擎重启），或在账本里做一次带审计的采纳。

最终方案是新增 `speechnexus-adopt-generation`（[`generation_adoption.py`](../../backend/src/speechnexus_backend/generation_adoption.py)，迁移 `0071_generation_adoptions`）：读节点头取得 `stopped_generations` / `voided_generations` 证词，在一个事务里补节点那一代的实例行与 prepare 意图、把旧代记为 `released`（**不减预算**，同一台引擎仍持同一份 `steady`）、推进 `runtime_instance_heads`、把池的 fencing epoch 抬到节点 token、追加审计行。节点既没说停过、也没说那一代没跑起来时以 `previous_generation_stop_unconfirmed` 拒绝，**整个事务回滚、零写入**；确实取不到证词时必须显式 `--accept-missing-stop-evidence`，审计行记 `previous_stop_evidence=missing`。已对齐时退出 0、零写入；并发第二个以 `version_conflict` 要求重跑。

**代价.** 若手工 `UPDATE` 账本那一个数，会绕开上一代未停止的检查，制造两个写者与错位的 fencing epoch；若选「停掉在跑的引擎」，则要为一个纯账本问题付出一次引擎重启。两者都不是必须付的代价。另一处代价是 #1284 之前那句「把节点那代登记进账本」的提示：照做会被平台按设计拒绝，运维会以为是权限或参数问题。

**规则.** 守卫不该被绕过，该被换证据：收敛走「证词 + 审计表 + 单事务」，弱证据用显式开关并落成可读的 `missing`；拒绝路径必须零写入；这类命令是显式运维动作，不自动收敛。检查点：`test_absent_testimony_refuses_unless_the_operator_accepts_it`、`test_a_refusal_exits_with_the_conflict_code_and_prints_nothing`、`test_the_missing_testimony_branch_is_announced_as_the_weaker_claim`；集成用例 [`test_generation_adoption.py`](../../tests/integration/test_generation_adoption.py) 比对拒绝前后 8 张关系逐字相同；审计表只有 `INSERT` 授权（[`generation_adoption_grants.py`](../../backend/src/speechnexus_backend/speech/infrastructure/generation_adoption_grants.py)）。

## 4. 「未知」与「确定」必须分开

**现象.** #1286 把检测结果分成两类并写不同的事实：控制器明确报出另一个代次（`instance_generation_mismatch`，退出码 4）时，往 `runtime_readiness_voids` 追加一行，作废该实例代次在此时刻之前签发的收据；控制器不可达、超时、拒绝或响应不合格式（`controller_unreachable` / `controller_refused` 等，退出码 5）时**不写任何行**。作废规则只有一个定义点（[`readiness_void.py`](../../backend/src/speechnexus_backend/speech/domain/readiness_void.py)），「这一实例代次最近一次作废的时刻」的读法也只有一处，因此准入与小时报不会对同一时刻给出相反答案。作废不被撤销、被覆盖：修好后重签一张更晚的收据，同一条规则自动让它与旧作废无关；表是只追加的。

**代价.** 两类混在一起时，一次控制器 URL 写错就会被当成「确定不一致」，作废全代收据、打断生产准入；反过来若把确定不一致也当成未知，就回到 §2 的绿而错。fail-closed 只有在区分「拿不到事实」与「拿到相反事实」时才是安全的。

**规则.** fail-closed 机制必须显式区分「未知」与「确定」：未知不作废、不写行、保留原错误码；确定才落事实。两个读者共用同一条判定与同一条读法，不允许各自实现。检查点：`test_the_report_and_admission_share_one_reading_of_which_void_applies`、`test_a_void_invalidates_only_receipts_signed_before_it`、`test_a_receipt_signed_after_the_void_reads_valid_again`；闭环用例 `test_a_voided_receipt_refuses_admission_until_a_later_receipt_replaces_it`（[`test_public_job_atomic_admission_pg.py`](../../tests/integration/test_public_job_atomic_admission_pg.py)）。

## 5. 恢复出口不能挂在被恢复对象上

**现象.** API 启动时第一道闸门是 `require_complete_tts_roots`（[`speech_runtime.py`](../../backend/src/speechnexus_backend/speech_runtime.py) 的注释写明顺序是契约的一部分）：只要存在「有租约、无结算 root、无释放」的执行，就拒绝启动（[`tts_settlement_preflight.py`](../../backend/src/speechnexus_backend/speech/infrastructure/tts_settlement_preflight.py)）。当时能解除这条租约的入口都在 API 自己的路由上，于是 API 进入 `CrashLoopBackOff`：挡住启动的那条路径和唯一能清它的路径是同一个进程。修复（#1299）做了两件事：拒绝消息点名 `operation_id` / `attempt_id` / `lease_id`，并给出**不需要 API 运行**的命令 `speechnexus-quarantine-release --operation <id> --confirm`；结算挪成独立控制台脚本（[`quarantine_release_cli.py`](../../backend/src/speechnexus_backend/quarantine_release_cli.py)），复用 API 路由同一套 `QuarantineReleaseService`，`--check` 只读、写操作要 `--confirm`，operation 解析不出唯一租约时拒绝猜测。

**代价.** 产品入口整体不可用，而且恢复路径被自己要恢复的进程挡住；k8s 只会在原地反复重启，告警看到的是「启动失败」，看不到「有一条租约需要结算」。

**规则.** 任何「启动即校验」都要回答两个问题：谁来解除它，以及解除操作能否在该服务不运行时进行。拒绝消息必须点名具体对象并给出独立命令；恢复路径与主路径共用同一实现，不能有第二份释放规则。检查点：`test_the_refusal_names_the_lease_and_a_recovery_command`、`test_the_console_script_is_declared`、`test_check_does_not_write`、`test_without_confirm_nothing_is_released`、`test_an_ambiguous_operation_is_refused`（[`test_quarantine_release_cli.py`](../../tests/unit/backend/test_quarantine_release_cli.py)）；启动行为的另一侧由 [`test_api_startup_refusal.py`](../../tests/unit/backend/test_api_startup_refusal.py) 钉住。

## 6. 设计内出口走不通时，兜底要留痕

**现象.** 先尝试用网关 abort 生成停止证据：返回 `unknown_quarantined` / `execution_cleanup_pending`——部分停止在领域里等于没有停止证据；第二次尝试直接 `409 control_state_conflict`。设计内的出口到这里走不通。于是显式走「手工宣称算力已停」的兜底：用 `speechnexus-quarantine-release` 以 `operator_verified_instance_terminated` 作为证据种类，提交 `evidence_digest`、`observed_at_us`、`reason`，写一条 `execution_stop_evidence` 与一行 `admission_quarantine_releases` 账本，随后归还容量。

**代价.** 没有兜底时租约不会自动归还、容量一直占着，下一个 Job 被判 `capacity_exhausted`；兜底若做成静默的「强制释放」，则可能为一个仍在运行的执行归还预算。两者都会把一次事故变成另一类事故。

**规则.** 手工兜底必须是显式证据，不是隐式放行：固定证据种类、摘要绑定、观测时刻与理由，落只追加账本；记录前后形态、授权人、绕过了哪条等待；只处理被点名的那一条，不批量，不自动触发。检查点：领域校验在 [`quarantine_release.py`](../../backend/src/speechnexus_backend/speech/domain/quarantine_release.py)，写出在 [`quarantine_release_sql.py`](../../backend/src/speechnexus_backend/speech/infrastructure/quarantine_release_sql.py)；「未知形状不自动结算」的设计边界见[同步转写结算](../design/sync-transcription-settlement.md)。

## 7. 第三种合法证据比放宽校验便宜

**现象.** 静音音频经 VAD 判为零段时，执行有结果、零外发、无引擎终态。完成路径要求引擎终态应答（`EngineTerminalResponse.response_ids` 非空），于是拿不到停止证据 → 判 `unknown_quarantined` / `execution_cleanup_pending`，租约永不自动释放、容量被永久占用，下一个请求变成 `capacity_exhausted`。四个实测样本签名一致：`dispatched_at_us → updated_at_us` 45.7 ms～73 ms、`staging_result_document` 已落、`terminated_at_us` 为空。#1301 的修法不是放宽 `response_ids`，而是新增停止证据种类 `not_dispatched`：摘要绑定 `submit_intent_id`、外发次数 0 与舞台记录的观测时刻，不携带任何引擎回报字段；舞台自证 `DispatchAttestation(requests_dispatched, responses_answered, observed_at)`，只有 [`recovery.py`](../../execution-gateway/src/speechnexus_gateway/domain/recovery.py) 的 `undispatched_stop_evidence` 判定「恰好零外发」，worker、completion 与后端释放都调它。旧读者 fail-closed：网关反序列化未知种类抛错，后端只以 `SUCCESS_STOP_EVIDENCE_KINDS` 放行释放，债务判定仍只认引擎终态应答；契约门新增第四类整 diff 证明 `reviewed_stop_vocabulary_admission`。

**代价.** 不放宽：每一个静音文件都永久占住容量，只有人工兜底能清。放宽：已外发但丢失应答的执行也会被当成「无算力在跑」而错误归还预算——把正确性问题换成了事故。

**规则.** 领域里缺一个合法终态时，新增词汇/证据种类，而不是给旧校验开口子；新增枚举必须让旧读者 fail-closed，并随契约门提供 reviewed admission 证明。检查点：`test_every_unsent_code_marks_the_same_not_dispatched_shape`、`test_an_unsent_reason_cannot_quarantine_an_execution`（[`test_terminal_code_shapes.py`](../../tests/unit/gateway/test_terminal_code_shapes.py)）；契约证明用例 [`test_approved_stop_vocabulary_admission.py`](../../tests/contract/test_approved_stop_vocabulary_admission.py)；契约门说明见 [HTTP 契约结构检查](../validation/http-contract-change-checks.md)。

## 8. 守卫要盯接线，不能只盯函数

**现象（两处，都由注入实验暴露）.**

1. 取消复核的 `_pass_summary()` 单测覆盖了字段解析与空批次，但把 `--once` 分支里的 `print(_pass_summary(...))` 删掉，整套仍全绿——守卫测的是函数，不是接线。修复补了一条 AST 断言：`if once:` 分支里必须真的调用 `print(_pass_summary(...))`（[`test_job_cancellation_pass_summary.py`](../../tests/unit/backend/test_job_cancellation_pass_summary.py)）。
2. `render-config.py` 的 Secret 推导从 `api` 字典取 `SPEECHNEXUS_DATABASE_SCHEMA`，而 API 块根本没有这个键，真跑渲染直接 `KeyError`、一个字都写不出来（#1288）。CI 没抓到，因为守卫只读文本、没人真的跑一次渲染。修复后的守卫检查的是「借用的键 ⊆ API 块声明的键」这一派生关系（`test_every_key_the_reconciler_secret_borrows_exists_in_the_api_block`、`test_the_reconciler_secret_states_the_schema_itself`），比校验字面量是否存在更接近装配事实，但**仍然只读文本**、不执行渲染。

**代价.** 门禁全绿而装配不存在；缺陷在第一次真实部署/渲染时以运行时错误出现，排查从 `KeyError` 反推。

**规则.** 断言必须落在接线与装配上：只测纯函数、只读源码文本，最多证明「存在」，不能证明「生效」；装配类缺陷优先给「真跑一遍」的判据（渲染、启动、装配入口），退而求其次也要检查派生关系而不是字面量存在。检查点：上述两条守卫与 `OnceBranchWiringTests`；缺口见 §15——仓库目前仍没有 CI 端到端跑 `render-config.py --topology in-cluster`。

## 9. 两面版本偏移会被当成「协议 bug」

**现象.** 应用面镜像 `465c9f94`、算力面 `913d0e0a` 时，派发把网关回执判成 `DispatchProtocolError` / `unknown/outcome_unknown`，Job 停在 `running`、容量不回；同一批升级里旧镜像还不含 `speechnexus-lease-reconciler`，`lease-reconciler` CronJob 每次 `StartError: executable file not found in $PATH`，过期租约的清收路径等于不存在。两处现象都指向「回执契约对不上」，根因却是两面镜像不同 tag——回执契约在同一提交里定义，版本不一致时当然对不上。

**代价.** 诊断方向被带到协议层：看契约、看 schema、看重放，实际只需把两面拉回同一 tag。旧镜像还让新装配的控制台脚本不存在，装配「看起来在跑」。

**规则.** 跨面版本只有一个生成点（`deploy/cluster/versions.env`，见[集群装配](../../deploy/cluster/README.md)）；升级只改生成点、再由生成器写回两面；判据是「两面容器内的镜像 tag 相同」且「运行态 tag 与 `versions.env` 相同」且「两面都能跑关键命令」（`speechnexus-lease-reconciler --help` 同时证明同源）。检查点：五条判据写在[集群装配](../../deploy/cluster/README.md)的「两面同 tag 是装配判据」；缺口见 §15——`versions.env` 被 gitignore，CI 无法检查现场 tag。

## 10. 派生的清单仍会分叉

**现象.** 这条规则在根 `AGENTS.md` 已有，但本轮 CI 又抓到两处：MySQL 上的角色授权清单、随需求矩阵变更的契约摘要。同族反例是 `coordination_jobs` 的 INSERT 列曾有五份，加 `bucket_no` 与 `due_at` 各返工一次；漏一列不会在类型检查或 DDL 语法处失败，只在首次真实写入时以 `42501` 失败，两个引擎都不点名缺哪列。

**代价.** 本地全绿、部署后第一次真实写入才炸；从 SQLSTATE 反推缺哪一列，比从单一来源派生贵一个数量级。

**规则.** 由 schema/矩阵派生的清单——列级授权、写入者 INSERT 列、验证 schema、静态探针、契约摘要——必须从同一处派生，并尽量配机器检查：statement 摘要、INSERT 列来源、授权面覆盖各有守卫。发现第二份就当场合并，不留「这次先同步」。检查点：[`job_writer_columns.py`](../../backend/src/speechnexus_backend/speech/infrastructure/job_writer_columns.py) 是 INSERT 列的唯一来源；[`check-statement-manifest.py`](../../scripts/dev-env/check-statement-manifest.py) 与 `test_statement_manifest_guard.py` 钉住摘要；`test_role_grant_coverage_pg.py` 用受限身份执行各读面。

## 11. 探针自己会制造事故

**现象.** 为验证「检测即作废」造的探针 Job 走完了准入并认领到执行，但没有走完停止证据，留下一条「已认领、无停止证据」的租约。下一次 API 重启时，§5 的启动预检正因为这条租约拒绝启动，排障一度回到「为什么 API 起不来」，最终才发现来源是更早一次探针。

**代价.** 探针为了取证留下的脏数据变成了生产事故；原本要验证的结论也被污染——分不清是产品缺陷还是探针残留。

**规则.** 在共享运行态上做验证，探针必须自带清理与「失败时的收尾路径」，并在报告里给出清理结果；验证结论用注入路径取得（注入被禁止的东西看它是否变红），不靠留下脏数据。检查点：集成/flake 入口的清理契约（[`tests/integration/AGENTS.md`](../../tests/integration/AGENTS.md)、[`flake_harness.py`](../../tests/integration/flake_harness.py)）；一次性探针没有机器检查，见 §15。

## 12. 临时便捷会变成隐形依赖

**现象.** 跨机的 `ssh -L` 与 `kubectl port-forward` 一度是算力面连协调库与对象存储的唯一通路：它们不在任何清单里，宿主重启即全部失效，也没有人守护。收敛方式是三个容器直连 Service ClusterIP（`COORDINATION_DB_ADDRESS` 由 `versions.env` 渲染，MinIO 与引擎端点写进既有私有配置），停掉转发并给出「宿主重启无需人工动作」的实测依据：`ss -ltn` 没有 `15440` / `19100` 监听，`ps` 里没有 port-forward 进程，容器内 PG `SELECT 1` 与 MinIO `put/get/delete` 都只经 ClusterIP。

**代价.** 「平台活着」依赖一条手工命令；重启即全断，且故障表现像配置错误而不是缺了一个进程。

**规则.** 临时隧道、端口转发与手工监听不得进入装配路径；拓扑里地址只有一个定义点（生成器/私有配置），判据是撤掉转发后真实读写仍成立、且宿主重启无需人工动作。检查点：[`test_render_config_topologies.py`](../../tests/ci/test_render_config_topologies.py) 钉住 `data-plane` 不是 `in-cluster` 的子集、读侧迁移不能顺带装配写侧；重启判据是现场实测（§15）。

## 13. 手工常量会静默失效

**现象.** 网关端点文件里的 `target.instance_generation` 被写死为 1，实际账本 `current_generation` 是 11。后果不是报错，而是**每次 submit 都被判 `invalid_execution_request`**，而只读侧仍报 `valid`——同一个绿而错形状（§2）。修法是 [`render-endpoint.py`](../../deploy/cluster/render-endpoint.py) 从账本派生该字段，`--check` 只读、一致退 0、不一致退 1 并点名两个数字，账本没有该实例 head 行时拒绝写任何代次（缺行不是「第 1 代」）；检测接成 5 分钟 CronJob `endpoint-generation-check`，漂移即非零退出并打一行 JSON，点名文件、两侧代次与修法。

**代价.** 提交全被拒而监控全绿；修法只是跑一次渲染，但发现它需要有人盯着宿主文件与账本的差异。

**规则.** 运行态事实（代次、版本、地址）不得手写常量；从权威来源派生，配只读 `--check` 与定时告警，告警必须点名两侧数值与修法，告警本身用 `--check --json` 的同一实现。检查点：[`test_endpoint_generation_guard.py`](../../tests/ci/test_endpoint_generation_guard.py) 覆盖派生、缺行拒绝、`--check` 两种结论；[`test_endpoint_generation_alarm.py`](../../tests/ci/test_endpoint_generation_alarm.py) 覆盖 5 分钟调度、JSON 模式、宿主路径与 ConfigMap 来源。

## 14. 交付纪律：三分类、显式撤回与停下

**现象.** 本轮撤回了两条推断。「永久容量泄漏」：`unknown_quarantined` 形状按设计保留容量，且有 `speechnexus-quarantine-release` 这条不依赖 API 的释放出口（§5、§6）；当时看到的「永不归还」还叠着旧镜像不含 `lease-reconciler` 这一装配事实（§9），把「没有自动路径」说成「产品永久泄漏」是过度推断。「`/cancel` 404」：探针打了 `/cancel`，产品路由是 `POST /v1/nexus/jobs/{job_id}/cancellations`（[`jobs.py`](../../backend/src/speechnexus_backend/speech/interfaces/http/jobs.py)），404 是探针自己造的路径。

**代价.** 错误推断一旦写进 issue 或计划，会被后续切片当成前提：修一个不存在的问题、按错误口径排期，撤回时还要额外解释。

**规则.** 交付报告分「已实现 / 已验证 / 未验证」，含实际命令与结果；推断被推翻要显式撤回并给出替代事实，不静默改口；撞到不可用（缺环境、缺权限、缺输入）就停下报现状与解除条件，不边修边猜；不为让判据变绿放宽 guard。检查点：PR/issue 的交付说明与[交付 SOP](../operations/agent-delivery-sop.md) 的返回值复核；这一条没有机器判据，见 §15。

## 15. 仍不能写成可检查规则的遗留项

以下判据本轮只能人工执行或依赖现场，写进规则也仍需要人判断，列出来避免被误当作已自动化：

1. **两面同 tag 与运行态一致。** `versions.env` 被 gitignore，标签是本地部署钉子，CI 拿不到现场镜像。
2. **宿主重启无需人工动作。** 判据是 `ss -ltn`、`ps` 与容器内真实读写，依赖具体宿主；CI 无法重放。
3. **临时隧道已经撤掉。** 同上是现场检查，只能靠每次上线重跑一次。
4. **一次性探针的清理。** 共享运行态上的临时 Job 没有统一入口，清理只能由执行者保证并在报告中说明。
5. **手工兜底的「授权人与绕过了什么」。** 字段存在与账本不可改写可以检查，「理由是否诚实」不能。
6. **「先让运行路径跑通、再补判据」的取舍。** 「挡住哪条产品路径」需要人判断。
7. **`render-config.py` 的端到端渲染。** 现有守卫只读文本并检查派生关系，没有 CI 真的跑一次 `--topology in-cluster`；这是 §8 规则最明确的缺口。
8. **漂移时长（31 小时）与部分现场时序。** 属于运行历史，仓库只保留结论与判据。

## 16. 授权面也是发布面：两面同 tag 是必要条件，不是充分条件

**现象.** 发布 `speechnexus-python:4e8bb0d0-r1`（含 `0073`/`0074`：取消对账账本新增
`judged_at_us`）后，两面 tag 一致、镜像都在跑、`/readyz` 全绿，`job-cancellation`
CronJob 却从 `03:04` 起每分钟失败一次、连失 6 次，报 `Job cancellation reconciliation
unavailable.` 退 1。查 `information_schema.column_privileges`：`sn_job_dispatch` 在新列
`speech_job_cancellation_reconciliations.judged_at_us` 上**只有 `SELECT`**，而 worker 的
`UPDATE … SET judged_at_us` 需要对应列的 `UPDATE`。重放 289 条声明式 GRANT
（`provision-job-roles.py --print-statements` 管道进 owner 的 `psql`）后，`03:11:05Z` 起恢复。

**代价.** 镜像与 tag 都「对」，判据全绿，坏的是**授权面**——它不在镜像里，也不在
`versions.env` 里。这类失败的发现成本极高：现象像「worker 崩了」，日志只给 `42501`，
不点名缺哪一列；而同一批里新建的只读诊断身份（`sn_cancellation_debt_reader`）反而因为
`SELECT` 齐全显得正常。**「两面同 tag」只保证代码一致，不保证新代码能写它要写的列。**

**规则.**

1. 发布一个**加列/改列**的迁移时，同一批里核对「谁要写它」：把每个写入身份（worker、
   api、gateway、结算、取消对账）在 `column_privileges` 上的写权限与新列对齐，缺什么就
   重放什么；授权声明（`*_grants`）与迁移同批评审、同批发布。
2. 授权面从声明函数派生，不手写 `GRANT`：升级路径是重放声明面，而不是按报错逐条补。
3. 只读诊断身份要能证明它**只读**：本轮的 `abandoned_judgments` 接真身份时，同一份
   `cancellation_debt_reader_grants` 既给出读面（含 `judged_at_us`），又给「降权即
   `unavailable`」的注入判据（撤销 `SELECT` → 退 3，恢复 → `ok`）——读面可用与越权是两件事，
   两边都要能被证明。
4. 体检器要把这类事实变成红：`image_parity` 现在是双向的（跑的东西必须有声明、声明的东西
   必须有人跑），`abandoned_judgments` 不再是 `not_configured` 的占位——**「没配」是一种
   诚实（`not_configured`），「配了读不到」是 `unavailable`（退 3），两者不能混**。

检查点：[`provision-job-roles.py`](../../scripts/dev-env/provision-job-roles.py) 与
[`provision-roles.py`](../../deploy/cluster/provision-roles.py) 是授权面的声明入口；
[`job_cancellation_fence_schema.py`](../../backend/src/speechnexus_backend/speech/infrastructure/job_cancellation_fence_schema.py)
的 `cancellation_debt_reader_grants` 是取消对账读面的唯一来源；判据与四种注入见
[运行态体检手册](../operations/runtime-health.md)。

## 17. 可复用的检查清单

以下句子可以直接作为 PR 检查项使用，细节与证据在上文对应小节：

1. 同一事实若两处记录，合并前后各有一条回归用例；分歧时的降级路径有测试。
2. 收敛路径给出证词、审计与单事务，拒绝路径零写入；弱证据开关显式且落 `missing`。
3. 「未知」分支与「确定不一致」分支各有独立断言，二者不共用错误码与写入行为。
4. 启动校验的拒绝消息包含可定位对象与一条不依赖本服务的恢复命令。
5. 手工兜底有固定证据种类、摘要绑定、观测时刻、理由与只追加账本。
6. 新增枚举/词汇时，旧读者对未知值的 fail-closed 有测试，契约门有 reviewed admission 证明。
7. 每条守卫至少能指出它所守护的调用点；装配类改动给出一条真跑过的命令与输出。
8. 跨面版本只改生成点，升级后核对两面与运行态 tag 一致。
9. 派生清单只有一个来源，并有摘要/列集/授权面的机器检查。
10. 探针报告清理结果；没有留下需要人工清理的共享状态。
11. 运行态地址与代次来自生成点或账本，有 `--check` 与告警。
12. 加列/改列的迁移与「谁要写这一列」的授权重放同批发布（§16）；只读身份另有「降权即
    `unavailable`」的注入判据。
12. 交付说明分「已实现 / 已验证 / 未验证」，撤回与放弃都有替代事实。