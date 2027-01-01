---
title: "SpeechNexus 资源治理与持久化设计"
status: active
version: "0.5.8"
date: 2026-10-24
---

# SpeechNexus 资源治理与持久化设计

本文负责容量准入、调度、取消 / 接管、用量、持久任务与数据生命周期，属于[项目主设计](../speechnexus-product-architecture.md)的配套规范。首期按部署 / 工作空间 / 执行类别治理，不建设用户或租户权限。硬件配置由部署资格确定；以下规则是不变量，部分已有实现，各链路仍须分别验证实际容量、质量与恢复能力。

[ADR 0006](../decisions/0006-cluster-coordination-and-storage-portability.md)已将跨表
规则的主要执行边界调整为受控应用事务；[ADR 0016](../decisions/0016-database-portability-core.md)
进一步要求同一应用产物、statement contract 和 canonical 逻辑 schema 通过 ODBC 边界运行；允许少量
已登记物理 DDL / 静态 SQL profile。首发采用 PostgreSQL，其他目标完成独立资格前不声明支持；
不采用 etcd，Redis 不承担协调权威。
活动 DDL 已精简，规则的程序实现见[受控事务方案与契约](coordination-transactions.md)；
测试/工具原型在真实 PostgreSQL 与 MySQL 上验证关键路径。生产调度、运行时接入与完整
集群故障资格的当前范围和证据见[交付跟踪矩阵](../plans/delivery-tracking.md)；
[重构计划](../archive/plans/2026-10-23-cluster-coordination-refactor.md)保留当时的实施安排。

## 1. 硬件无关的资源准入与调度

### 1.1 逻辑资源池与容量声明

资源池按能力与服务类别组织，例如 `asr-realtime`、`tts-realtime`、`asr-batch`、`tts-batch`、`voice-creation`、`auxiliary`；它们是逻辑隔离边界，部署时可以映射到同机或不同节点。物理与虚拟算力节点以 `HostNode`（`host_node_id`）建模，映射到同一 `host_node_id` 物理设备的池与运行实例必须共享该节点的父级物理预算，不能各自把整卡或整机统一内存容量算作可用；不同 `host_node_id` 节点的父物理预算彼此独立，单机 MVP 部署对应仅注册一个节点的同构特例（见 [ADR 0004](../decisions/0004-cluster-ready-architecture-and-single-node-mvp.md)）。

已有 vLLM 接入分为 managed 和 external：managed 要求平台能够控制入口、统计整个池预算并执行取消 / 封锁屏障，是首版生产资源治理的默认前提；external 仅能限制 SpeechNexus 自己的在途请求，不能证明服务中其他调用方的占用。没有提供隔离容量与取消证据的 external 绑定只能发布为 best_effort / experimental，不能沿用 managed 的实时 SLO、全局容量或故障接管承诺。

每个 `ModelBindingRevision` 关联一份 `CapacityManifest`：支持任务与格式、模型 / 引擎 revision、部署拓扑引用、常驻预算、每 active slot 的增量资源上界、最大 active slots、预填充与输出速率限制、最大段预算、取消方式、最坏非抢占执行时间、资格报告与有效期。每个 stage 显式声明 `emits_audio_pcm`；只有该类 stage 才能携带 `max_output_audio_ms`，提交同时必须给出 16k / 24k / 48k 之一的 `sample_rate_hz`，网关按 `floor(max_output_audio_ms * sample_rate_hz / 1000)` 冻结 hard output ceiling。绑定的 `(binding_id, revision)` 由注册表分配不可变且全局唯一的 `revision_id`；容量、资格、实例、租约、submit intent 与 receipt 都引用同一值，不各自推导字符串。

资格报告按 `capacity_manifest_id` 为执行图中的每个 `stage_id` 记录实际的 engine kind、镜像摘要与 runtime 版本；单镜像字段不能代表包含 VAD、ASR 复核或 TTS 多 stage 的完整配方。草稿可以声明目标 `production` tier，其 `publication` 中的容量清单和资格报告标识须为空；`execution_recipe.capacity_manifest_id` 仍是必填的配方引用。机器契约要求所有已发布或已退役版本携带容量清单与资格报告标识；禁用版本在 `production` tier 时也必须携带这些标识。标识存在不代表证据通过，仍须按发布资格要求核验必要场景与完整 stage 软件身份。`production` 资格至少包含一个 required scenario，并须全部 passed、整体 pass 且设置到期时间；managed 容量必须声明 fencing barrier，engine abort 模式必须声明真实 request abort，production 还必须声明硬输出上限。

资格报告的计算口径是封闭的：`test_suite.scenario_ids` 与 `scenarios[].scenario_id` 必须一一对应且无重复（生产者校验）；`required_scenarios_passed` 仅在至少一个 required scenario 存在且全部 passed 时为 true；`overall_status` 在任何 required scenario failed 时为 `fail`，在 required 全部 passed 时为 `pass`，否则为 `incomplete`。optional scenario 是非门禁证据，非 passed 时必须写入 `limitations`，不能据此宣称生产质量。发布流程还必须解析报告引用的 binding 与 capacity manifest：`binding` 的 `id / revision`、`binding_revision_id`、`capacity_manifest_id` 和 `release_tier` 必须一致；`software.engine_components` 必须与 manifest 的每个 `stage_id` 一一对应且 engine kind 相同；报告拓扑的 memory architecture 必须与 manifest `topology_ref` 相同；`qualified_at` 必须早于 `expires_at`。这是证据与发布的目标要求；通用 binding 发布首次登记意图时核对所声明的 manifest ID，重放不重复校验，也不自动执行全部跨文档核验。内建声音资格入口已调用只读证据核验组件；其核验范围及独立校验器的边界见[资格报告](../operations/qualification-report.md)，不能把草稿、发布记录或单纯 schema 通过当作完整生产资格。

容量清单声明 `stage_graph` 与 `resource_envelope` 的聚合关系：资源向量逐阶段求和，单次执行的 active slot 数取阶段最大值，最大并发取阶段最小值。schema 描述这些关系但不能验证跨字段算术；生产者和准入边界须核验，不能仅凭结构校验认定预算正确。资源向量至少包含 engine active slots、设备内存、CPU 解码额度、主机 PCM buffer、输入 / 输出带宽和对象存储额度。常驻模型内存在引擎级只计一次，不为每个请求重复收费；请求只申请增量预算。多阶段 TTS 的 Talker、Code2Wav 及 connector 预算作为完整执行图申报。

完整执行图也覆盖实时 ASR 的定稿依赖。启用 `full_segment` 的配方必须把 1.7B 复核的就绪、保留预算和等待期限纳入实时资格，required 对齐 / 分人亦同；不能仅按 0.6B 预览占用宣称可准入。文件任务即使复用该实例，也只能使用不破坏实时承诺的预算。绑定 revision / 资格、具体实例及 generation、准入租约各自独立记录，空闲卸载不退役绑定。

容量未知、物理父预算缺失或资格不匹配时，该绑定不接生产实时负载；受控实验可以显式使用单槽，但不能因此宣称生产并发。更换引擎、精度、模型、重要 stage 配置或驱动组合会使对应容量资格失效，需重新验证。公共 API 只暴露逻辑能力与可用性，不写死 GPU 名称或数量。

### 1.2 三层准入

```text
部署入口与资源 / 功能状态检查
  → 参数 / 版本 / 能力验证
  → 部署、工作空间、请求类别的请求与累计额度
  → 队列期限与长度限制
  → 父物理预算 + 引擎 / stage 资源原子预留
  → adapter 提交执行
  → 确认完成 / 取消
  → 结果发布与用量结算
  → 资源释放
```

配额包括活跃实时会话、在途同步请求、后台并发、排队数量、每日输入音频时长、TTS 字符 / 输出时长、存储与导出速率。请求中的 `max_queue_wait_ms` 只能收紧管理策略；普通推理参数不能增大这些配额。当前 Job 请求 schema 只限定该字段的数值范围，不能比较部署策略；此约束须由准入和调度实现并验证，结构校验通过不代表已生效。

以下实时 credit、累计额度和双工准入描述目标协议与计量规则；当前生产组合根尚未装配公开 Realtime WebSocket 路由及真实实时执行链，不能据此认为这些实时控制已经端到端生效。当前入口边界见[语音接口](speech-api.md#2-实时协议与状态机)。

实时累计额度与缓冲 credit 分开管理。每次发放音频 / 文本 credit 前，以原子事务在部署、工作空间和执行类别的适用层级预留相应累计输入额度。ASR 在样本验证并 accepted 时将该区间从预留转为累计使用；缓冲消费、预览结束、clear 或取消不退还已接受音频额度。TTS append 被 accepted 时继续保留文本额度，只在首次冻结该文本区间时转累计使用；取消 / 关闭释放尚未冻结的尾部和未使用 credit，冻结部分不退还。ack 后再次发放缓冲 credit 时仍须核对累计账本，不能凭释放内存重复透支。长连接拿不到新额度时停止发 credit，发送 quota_exceeded 与剩余已接受工作的处理方式；不接受超额输入，有限 drain 后关闭。

计量固定为：ASR input_audio_ms 按验证后 accepted 的 canonical samples 计算；TTS input_text_codepoints 按首次冻结的文本区间计算，未冻结尾部撤销不计入；TTS output_audio_ms 按各 attempt 实际 generated 的 PCM samples 计算，包含取消前已生成但未交付的音频；delivered / played 只作独立诊断，不用于退还生成额度。重复 event、重复 commit 和重试回放不重复记同一输入区间，重试实际重新生成的输出仍是资源消耗。

本地 credit 不是崩溃后的最终账本。ASR accepted samples、TTS 首次冻结输入和 TTS generated PCM 必须在越过不可恢复边界前形成持久接收水位、冻结摘要或生成区间 / 停止证据；恢复时证据缺失的未结量保留原 grant 并 quarantine，不得按零消费、投递量或本地播放进度补账。

冻结每个 TTS 单元后、进入引擎前预留其可强制约束的最大输出预算。这个上界来自已验证的 token / codec frame / 样本限制，不能只靠“生成太多后再断连接”。完成后按实际样本结算并释放余量；没有可强制输出上界的绑定声明 `hard_output_quota=false`，部署策略要求硬输出时长限制时不得使用它。累计额度按部署配置的日界线结算，跨日预留不能在两个日账本重复消费。

双工会话需要 ASR 和 TTS 能力时，一次原子预留所需的资源组合或会话配额；不得持有 ASR 等待 TTS，再让另一会话持有 TTS 等待 ASR。配额预留和实际 active compute slot 分离：活跃会话可保有已批准的实时容量承诺，计算片段按预算分派；承诺总量不超过已验证容量。

音色设计、克隆与校验复用相同准入流程，使用 voice-creation 或受控 batch 类别；创建声音不能免费绕过 ASR / TTS / 辅助阶段预算。其 manifest 申报完整阶段图，试听作为 TTS 消耗记账。首期不统计个人配额，不用浏览器标签分割预算；全局部署上限始终覆盖所有工作空间。

### 1.3 调度算法与公平性

本节是调度目标；目前独立 Scheduler 入口与完整业务装配尚未补齐，不能把以下排序、借用和公平性规则当作已验证的运行行为。部署入口与缺口见[部署单元](deployment-units.md#1-部署单元)。

1. 首先按入口、profile 与部署策略选择 `realtime`、`interactive` 或 `batch` 类别，再选兼容的模型绑定与资源池。
2. realtime 有明确保留容量，interactive 有有限等待预算，batch 使用其自有配额与剩余可用资源。保留比例由部署资格报告设置，不在业务预设中硬编码。
3. 同一类别内先按工作空间做加权 deficit round robin，再按任务意图和估算成本公平分派；realtime 在自己的保留范围内按最近 deadline 优先，batch 在成本公平下使用 FIFO + aging。
4. ASR 成本起点为音频时长，TTS 起点为文本长度 / 预估音频时长，辅助模型单独计价；执行反馈校准成本，不把 vLLM token 数作为唯一的跨 ASR/TTS公平单位。
5. 单任务不能把整本书一次性占满引擎。文件转写按有界音频单元、有声书按 render_unit 排队；单元结束是公平轮转与取消的检查点。
6. 默认不让 batch 借用 realtime 保留容量。以后开放借用时，必须有已测的最坏非抢占执行时间，且不超过实时剩余等待预算；没有证据就保持关闭。已经进入引擎的 batch 不能被假装瞬时抢占。
7. 各类别有自己的队列上限、最长等待和最小服务份额；不能用无限排队掩盖超载，也不能把不断 aging 的 batch 提升为突破 realtime 保留的最高优先级。

一次批任务重试仍参与原工作空间 / 执行类别的资源消耗与限速，不因生成新的 attempt 逃逸公平性。超限明确返回 quota / capacity / queue 错误；只有调用方与预设都允许时才使用显式的降级绑定，并将降级原因和实际 revision 写入 receipt。

### 1.4 多进程一致性与 fencing

每个 pool 的调度 owner 使用关系数据库持久租约与递增 fencing token，数据库访问遵循[可移植数据契约](database-portability.md)。容量预留在事务中原子完成，lease 绑定 operation、engine 与 token；所有回写都验证 attempt 与 fencing。API 副本不能使用各自内存中的 semaphore 充当全局准入。

管理面 `ResourcePool` 是跨节点聚合投影：`realtime_reserved_slots <= max_active_slots`，`active_slots + quarantine_slots <= max_active_slots`；任何计数都不能把隔离容量当成空闲容量。`status=ready` 必须至少有一个贡献节点和正容量，否则只能是 `degraded` / `unavailable`。聚合计数变化与节点租约账目保持同一事务口径，不能先展示可接单再补扣隔离槽位。受控应用事务必须使 host 与 instance 的 reserved / incremental / quarantine 投影等于实例基础预算与 admission lease 状态推导值；通过同一事务维护租约和预算、核对参与资源的当前状态/版本保证一致性，检查失败整体回滚。历史保护和最小写入权限继续保留，后台对账不能替代同步防超卖；不再强制由 PostgreSQL 延迟约束触发器完成跨表校验。

`ExecutionControlPort` 的权威实现是每个 engine / stage 的受控 execution gateway，它独占该引擎网络入口与凭据。gateway 将“核验当前 reservation、attempt、policy / 资源 revision 与 token → 写入唯一 submit intent → 放行本次提交”串行化；先将状态记为 submitting 并占住预算，再向引擎发送。已确认外发须记录原 engine request_id 或确定的引擎侧关联证据；初始 submitting 或结果未知时这些字段可能尚未记录，不能据此断言没有外发。submitting 与传输结果未知都仍占用资源，不能当作未开始而免费重试。

数据库 token 不能撤回已经发到不支持 fencing 的引擎请求，也不能单独阻止旧进程在检查后暂停、恢复后迟到发送。因此 owner 接管前，必须封住旧 token 的提交入口，并协调全部在途与 submitting 请求；旧入口进程退出或被隔离本身也不证明引擎计算已停止。未知执行须隔离并保留其预算；在入口屏障和隔离账目均已确认后，新 owner 可使用已证明安全的其他余量，不能回收未知执行占用的容量。取得相应停止及资源释放证据后才能归还该容量；无法逐请求确认时，可通过 drain / 重建受控实例并使旧连接失效取得所需证据，受影响请求显式失败。具体接管条件见[协调事务](coordination-transactions.md#6-owner提交取消与释放时序)。

网关或 worker 心跳失效后，调度器不能仅凭 TTL 到期回收算力：先由 execution gateway 通过引擎接口查询 / abort 对应执行，并拒绝过期 token 的新提交与结果发布。abort 按原身份幂等重放：网关为每次外发持有有界租约，进程在接收、尝试、引擎接受或结果记录之间崩溃后，恢复按持久尝试事实重发原身份而不新建执行；未裁决的尝试按指数退避重试并有次数上限，用尽后记录 exhausted 并停止重发。回执记录的身份或实例代次与权威执行不一致时按冲突失败且不外发（这些列只在准入写入一次，不存在可持久化的拒发状态），无法裁决的执行保持隔离并继续占用容量。若无法证明旧提交入口已经封锁，或引擎不支持细粒度确认，隔离该 engine / stage 的容量，直到完成上述屏障与在途协调；该池暂不可用也不能重复分配仍被旧计算占用的资源。只在 worker 的库函数里提交前查询数据库不满足此要求。

资源租约状态为 `reserved → executing → stopping → released`，不确定时进入 `quarantined`。Operation 结果状态与资源清理分开：cleanup_state 为 `not_required / pending / complete / quarantined`。只有确认停止才允许 cancelled；取消确认或 drain 期限到期但执行仍未知时，操作以 failed / cancellation_unconfirmed 终结，cleanup_state=quarantined，预算继续被占用且禁止自动重试。后台协调只更新清理事实，不反转唯一结果终态。`quarantined` 不是可重新调度的空闲状态。DB / 调度协调不可用时停止新准入，当前工作只在已有有限策略租期内运行，失效后停止外发并转入停止 / 协调；不能切到未协调的本地计数器继续接单。

隔离账目覆盖物理内存、CPU 解码、PCM 缓冲和 scratch 磁盘，并与 reserved 计数共同受节点 allocatable 上限约束；统一内存节点计 unified 物理内存，离散内存节点计 device / host 内存，不重复计算同一物理内存。隔离量超过 `quarantine_threshold_ratio` 时，节点不得保持 `ready`，同一事务转入 `quarantined` 或 `draining`。退出隔离只能依据执行网关或节点控制器确认旧执行终止且资源释放的证据，或人工独立核验后的 `operator_verified_instance_terminated` 证据；释放事务必须同时扣减隔离账目、关闭 admission lease 并恢复对应槽位。人工释放还必须保存证据摘要、观察时间和原因，观察时间不得晚于实际预算释放时间；重复请求回显原事实，不重新解释证据。阈值以下不会自动恢复接单，仍须通过部署健康检查重新确认节点、入口和容量资格。

依照 ADR 0006，受控应用事务必须执行以下规则：`submit_intents` 只能在仍可执行的 admission lease 上插入；活动 `submit_intents` 不得附上停止证据；终态执行的状态、稳定错误码与停止证据不可改写；admission lease 只有在附属执行离开活动状态后才能进入 `released` / `quarantined`，`released` 不得遗留未关闭的 `unknown_quarantined`；隔离观察时间与释放证据不可改写；gateway fencing barrier 保持 sealed 且 token 不下降；engine generation 只有在所有 lease 已释放且没有非终态 intent 时才能转为 `stopped`。任一检查失败都必须回滚整个协调事务，不能先释放部分预算再等待后台补偿。数据库提供原子性、基础约束和最小权限，不再承诺独立拦截所有绕过受控入口的直接 SQL 跨表违例；所有正常运行写入必须经过明确事务操作，并接受同一套真实并发与故障测试。

### 1.5 准入与引擎内部 batching 的关系

企业队列只把已准入、受总量上限控制的请求送入引擎，引擎内部等候也计入 active / deadline 预算。不得同时在平台与 vLLM 各排无限长队列。模型跨副本路由在提交前完成，实时会话固定 owner；引擎故障后实时会话明确失败并新建 epoch，后台任务可以在取消旧 attempt 并完成协调后重试。

### 1.6 按需加载与实例回收

[ADR 0002](../decisions/0002-speech-models-engines-and-loading.md)规定：已启用实时 ASR、承担实时合成的 CustomVoice / Base 预加载并常驻，VoiceDesign 随音色创作任务按需加载、空闲回收，VAD 在 CPU 常驻且隔离会话状态。实时配方的复核及 required 辅助必须在准入前具备已验证的可服务条件；其余绑定的加载策略由部署资格决定，不能据此默认全部模型常驻或全部按需。

以下自动准备、预算和回收是目标协调流程；已有控制器入口与组件不代表调度、真实模型生命周期及多节点恢复已完成生产装配或资格验证。

平台自动协调实例准备与回收，受限部署侧控制器通过 Compose / 运维基础设施执行批准实例的启停并报告事实。API 与 worker 不持有任意容器管理能力，不在业务进程加载大模型；模型推理入口、凭据、submit fencing、abort 和完成证据仍由 execution gateway 独占。

准备实例前，调度器在共享父物理预算中原子预留完整阶段的加载 / 热身峰值，包括设备与主机内存、临时缓冲和阶段间交接占用。共享物理内存不能被主机预算与设备预算重复当成独立余量。并发准备须共同受父预算约束；稳态预算只有在已取得对应证据后才可替换峰值预留。权重事先准备并锁定，执行请求不下载模型。

VoiceDesign 无预算时创建任务有界排队，不能挤出实时实例或借用实时保留；克隆和复用校验优先使用已就绪 Base，但仍申请音色创作的增量预算并参与公平调度。整个多阶段流程先确认资源方案，不允许先加载一部分模型，再无界持有资源等待剩余阶段。

回收先停止新分派并协调 gateway 的 submitting / 在途执行，满足 drain 与完成 / abort 条件后再停止实例。停止动作须与实例身份及当前调度 owner / fencing 对齐，防止迟到命令停止替代实例。空闲、心跳或租约超时都不能独立证明已停止；启动或停止结果未知时，相关预算保持隔离，旧执行未协调前不启动替代实例占用同一预算。

请求增量预算与实例常驻预算分别记账：请求完成仅释放已确认可释放的增量，实例预算在确认进程 / 容器停止且资源释放后才归还。加载失败也须完成清理证据；结果失败不等于资源已回收。实例卸载不删除模型绑定、音色候选、已发布 revision、来源或校验证据，再次启动重新核对 readiness 与资格匹配。

回收的判定与停止证据由 execution gateway 承担，停止动作与容量归还仍属调度器。gateway 的实例回收服务一次只读一个实例代次已记录的事实：就绪时刻、最近一次执行活动时刻（`terminated_at_us`、`dispatched_at_us`、`updated_at_us` 的最大值）、仍然 reserved 的租约、以及既有 drain 报告的 submitting / 在途 / 隔离三类在途集合；观察时刻由同一权威主库上的独立短事务通过 `SELECT CURRENT_TIMESTAMP FROM schema_meta WHERE meta_id = ?` 读取一次，不取进程时钟，不在持锁写事务内依赖不同品牌的事务时间语义，也不在后续判断中重复取时。空闲锚点取就绪时刻与最近活动时刻的较大值，两者皆无时代次不按空闲处理。判定对每种状态给出唯一结论：

| 代次状态（按判定顺序） | 回收结论 |
| --- | --- |
| `loading_policy` 为 resident | 不回收，常驻策略优先于空闲 |
| 存在 `unknown_quarantined` 执行 | 不回收，该代次的停止未确认 |
| drain 报告 submitting 或在途执行 | 不回收，先满足 drain 条件 |
| 仍持有 reserved 租约 | 不回收，容量尚未归还；已验证的终止也不能覆盖未归还的租约 |
| 已报告停止但释放未确认 | 不回收，停止证据未验证 |
| 无就绪时刻也无执行活动 | 不回收，空闲时长未知 |
| 空闲时长小于 `idle_reclaim_cooldown_ms` | 不回收，冷却中 |
| 已取得实例终止与资源释放证据且不持有租约 | 已回收 |
| 其余 | 可回收，由调度器执行停止 |

表中顺序即判定顺序：前四行（常驻、隔离、在途、未归还租约）优先于释放报告，空闲锚点与冷却两行在释放报告之后。已终止的代次若仍持有租约，答案是"不回收（容量未归还）"而不是"已回收"，因为"已回收"承诺该代次容量已空。

回收答案只是判断：它不写任何行、不发停止命令、不归还预算。停止仍由调度器在满足 drain 后发起，并与实例身份和当前 fencing 对齐。`reclaim_due` / `reclaimed` / `held` 是 gateway 内部推导值，不是机器契约枚举；该答案目前没有公开路由，也没有生产调用方——调度器侧的调用需要先改冻结的内部契约。它读取的事实都在既有链路上：代次、租约与执行行与 drain 报告同源；释放报告取自 node-controller 的 verified-stop 投影（恢复扫描已在生产使用的同一接口），由 `NodeStopEvidenceSource.release_evidence` 校验节点/网关/池/绑定/代次/fencing 与时间窗后**直接构造** `VoiceDesignReleaseEvidence`——回收路径不经 `whole_instance_stop_evidence`，那个转换器只在恢复扫描把已验证停止写成 `execution_stop_evidence` 行时使用。

`execution_stop_evidence` 由两条既有车道写入：gateway 的 `record_stop`（恢复扫描把经内部 verified-stop 接口读到的 released checkpoint 交给 `whole_instance_stop_evidence` 转换后写入）与 backend 的隔离释放车道（`quarantine_release_sql` 按既定预检写入同一张表）。回收路径**不读** `execution_stop_evidence`：它的租约与执行行来自 `admission_leases` / `submit_intents`，释放报告来自 verified-stop 投影；整条回收链不新增写者、不新增表。音色设计的停止回执只做校验、不写行，写入仍归恢复扫描的转换器；引擎 sleep 应答、状态码变化、超时与断连都不构成释放证据，只有容器或进程终止且资源确认释放才记 `reclaimed`。

缺少停止证据不能把公开 Job 投影成失败。gateway 状态为 failed / aborted 时，backend 派发只接受两类形状：`cleanup_state = complete` 且停止证据是已验证种类（abort 应答、引擎终态应答、实例被控制器终止、运维核实终止），或 `not_required` 且未产生任何引擎请求。其余形状记稳定事件 `dispatch_stop_evidence_unverified`（含 Job、原因码、领取次数与租约仍持有）并返回 `stop_evidence_unverified`，Job 保持 running、租约继续持有。这是有意的挂住而不是自动终态：既有取消协调与 `cancellation_debt` 只覆盖有围栏的受理（Job 仍 `cancelling`，或已离开 `cancelling` 且租约仍持有容量），**不会**替 `running` 的这类 Job 收尾。可见面是与 `cancellation_debt` 同族的只读就绪探针 `stop_evidence_debt`，它把这类 Job 计数并逐个列名，永不因此让 `/readyz` 失败。处置是修生产端——让网关（或测试替身）的状态文档带上契约要求的 `cleanup_state` 与 `stop_evidence_kind`——而不是等它自己好；具体判定、detail 形态与处置见[生产 Job 文档的可见面一节](../components/production-jobs.md#隔离不了的时候可见面与处置)。

空闲回收和排队的生效值由部署策略及现行契约确定：[容量清单](../../contracts/capacity-manifest.schema.json)包含 `idle_reclaim_cooldown_ms`，按需加载时要求非空且至少 1000 ms；[公开能力契约](../../contracts/speech-openapi.yaml)包含非负的 `max_queue_wait_ms`。这些结构约束不证明调度或回收已接通，也不替代具体部署的准备时限；本节不新增默认值或状态枚举。资格验证须覆盖 VoiceDesign 冷加载 / 回收与实时 1 ASR + 1 TTS 共存时的峰值占用、延迟、停止证据和预算不足行为；真实回收时序需在 GPU 部署上验证。

## 2. 持久化、任务恢复与数据生命周期

### 2.1 逻辑数据模型

| 模块 / 数据集合 | 关键内容与约束 |
| --- | --- |
| 语音：deployments / workspaces / policies | 部署配置、默认分组、策略版本与生命周期；不含用户或组织目录 |
| 语音：profile_revisions / model_bindings / capacity_manifests | 不可变配置、验证记录与有效资格 |
| 语音：voice_drafts / voice_revisions / voice_validations / pronunciation_revisions | 音色候选、来源确认、兼容绑定、校验 / 发布状态、词典和后端映射 |
| 语音：assets / artifacts / artifact_dependencies | 所属工作空间、摘要、状态、存储引用、依赖与保留期限 |
| 语音：jobs / job_steps / attempts | ASR/TTS / 音色任务意图、检查点、执行 fencing、终态与错误 |
| 语音：operations / receipts | 执行身份、观察到的版本 / 参数与去重信息，不代表人的身份 |
| 语音：realtime_sessions / terminal_operations | 执行 owner、epoch、策略刷新租期与短期终态；不存 PCM |
| 语音：quota_reservations / usage_ledger / admission_leases | 全局与分组额度、实际用量、幂等结算、池容量 |
| 语音：idempotency_records / outbox / job_events / audit_events | 意图去重、可靠派发、任务事件与匿名 / 共享入口操作记录 |
| 工作台：projects / transcript_documents / transcript_revisions | 项目、声学正文引用、校对稿、辅助结果与来源版本 |
| 工作台：books / chapters / render_units / casting_revisions | 有声书项目、文本 / 角色依赖、局部失效及底座 Job / Artifact 来源 |
| 工作台：saved_assets / export_jobs / export_artifacts / export_events | 显式保存的项目副本、独立导出意图、工作台成品、幂等与恢复记录；不写底座 Artifact |

服务端 ID 不可预测，时间统一 UTC timestamptz，显示使用浏览器或部署时区。语音资源引用包含 workspace 以防误关联；工作台使用公开 Job / Artifact ID 和 client_reference 协调，不通过跨 schema 写表操纵底座状态。源转写制品属于语音底座，人工稿件和纪要属于工作台，可由明确保存操作复制快照，不能依赖同步请求的临时 receipt 保存全文。

按分页、外键、队列 claim 和唯一意图建立索引。首期 DDL 不建立用户、成员、授权或 RLS，不依赖未来身份迁移；身份体系是 [身份体系演进](../speechnexus-product-architecture.md#65-未来身份体系的独立演进) 的后续独立工程。具体 DDL、事务隔离和索引执行计划在 P0/P1 固化并验证。

### 2.2 作业与产物发布

本节描述目标生命周期与发布不变量。当前公开 Job 路由只装配创建和读取；取消、重试及事件流虽然已列入机器契约，尚未由该路由提供。派发生产 planner 也尚未装配，不能据此认为下述完整状态流、故障恢复和端到端发布已交付。

Job 创建与 outbox 记录在同一数据库事务中提交；outbox 可能重复投递，worker 按 JobStep 的唯一执行意图和 attempt fencing 去重。正常状态迁移为：

```text
queued → running → succeeded
             ├→ retry_wait → queued
             ├→ cancelling → cancelled / failed
             └→ failed
queued / retry_wait → cancelled / expired
```

取消到达与成功提交竞争时，以数据库中先成功提交的合法状态转换为准：已经 succeeded 的任务不变为 cancelled；已经进入 cancelling 的任务不能发布新成品。取消请求响应回显实际终态，不能先显示“已取消”后又出现新完成结果。

停止确认在取消期限内成功，Job 才进入 cancelled。期限到期仍有未知执行时，Job 从 cancelling 转 failed，error.code=cancellation_unconfirmed；cleanup_state 汇总为 quarantined，并返回未清理 Operation 引用，相关资源继续隔离。后续协调只更新 cleanup_state / 资源清理事实，不将 failed 倒改为 cancelled；在旧执行清理完成前，自动或显式 retry 均拒绝为 `409 execution_cleanup_pending`。Job 查询与取消响应必须显示该差别。

`cleanup_state=quarantined` 是对已落地租约的汇总，不是对判定意图的声明：Job 的全部租约都进入隔离桶（或已释放）之后，才写 `failed/cancellation_unconfirmed`；任一租约的执行事实仍未知或仍活跃时，Job 保持 `cancelling`，`cleanup_state` 保持 `pending`，受理继续按有界退避重试，并把「哪条租约、两侧状态如何」报在 `/readyz` 与 `GET /v1/nexus/admin/diagnostics` 的 `cancellation_debt` 明细里（已离开 `cancelling` 的持有容量由两个并列 scope 覆盖：`left-cancelling-holding-capacity` 只看 24 小时回看窗口内的受理，`abandoned-holding-capacity` 不设回看窗口、从仍持有容量的租约出发（账本 `LEFT JOIN`，因此「没有账本行」的形态也在内），因此窗口外的永久债仍在读面上）；该探针是诊断而不是依赖健康，权限不足或读不到时降级为「哪些 Job 欠容量」或 `unavailable (<类别>)`，从不把 `/readyz` 变成 503。隔离与释放都需要外部事实（停止证据、网关补写的未知执行事实或操作员证词），不得用手工改状态或改租约代替。

每个步骤先写 intent，再执行；输出先写入带 attempt 的私有 staging 对象，验证长度、格式与摘要后，在单个事务中核对最新 policy / 资源状态、Job 取消状态和 attempt fencing，再插入 Artifact 引用、步骤成功和 outbox。与强制禁用 / 删除竞争按 [资源禁用与执行裁决](../speechnexus-product-architecture.md#64-资源禁用执行裁决与操作记录) 的同一数据库边界裁决；普通 retire 对已固定任务的行为也按该节执行。读者只能看到已提交 Artifact，不能看到 staging。失败的 staging 由有作用域的 GC 清理。断电发生在对象写入与数据库提交之间时，恢复只认已提交引用，孤儿对象不得被推断为任务成功。

系统提供 at-least-once 执行与幂等发布，不声称外部推理天然 exactly-once。仅在未向客户端交付实时输出且操作可安全重试、旧 attempt 已协调结束时自动重试；已产生部分实时音频的请求不后台自动重播。辅助步骤失败不覆盖成功正文，按 required / best_effort 策略决定整个 Job 是否成功。

失败分类包括输入 / 功能策略 / 参数永久错误、可重试后端错误、容量等待、执行超时、取消状态未知。目标策略为自动重试默认最多 3 次、指数退避并加入 jitter，总自动重试窗口不超过 24 小时；永久错误不重试。quarantined engine 上的未知执行先协调，不直接换副本再跑。生产 Job planner 已在派发运行时装配（`backend/src/speechnexus_backend/runtimes/job_dispatch_runtime.py:311`），上述策略不是已验证的运行默认值；派发器的 `SPEECHNEXUS_JOB_DISPATCH_MAX_ATTEMPTS` 是单独配置的派发限制，不能据此推断业务重试策略已生效。

用量账本区分 reservation、consumption 与未用预留释放。输入计量按稳定 operation 下的 canonical sample 区间 / 原始 Unicode codepoint 区间去重，键不包含 attempt；同一输入的 event 重发、commit 重发和作业内重试只计一次。TTS 字符为 JSON 解码后有效 Unicode scalar values，计用户正文的首次冻结区间，不将 instructions 或发音展开重复计入。输出以只追加的 `output_sample_intervals` 为权威账本，按 `(operation_id, attempt_id, output_stream_id, sample_interval, meter_kind)` 去重；受控应用事务锁定逻辑流后拒绝同一 meter 的重叠区间，运行角色不得改写或删除区间历史，因而失败 / 重试实际重新生成仍计消耗，标量水位不会覆盖先前证据。`samples + sample_rate` 是权威计量，音频毫秒只按 floor 派生用于展示。重试 API 创建的新 Job 是新意图，重新计输入。结果统计与基础设施消耗分别展示；无实际证据时保持待协调及预留，不伪造 0 成本或重复扣减。

输出追加与原区间查询已由[执行网关](../components/execution-gateway.md#11-append_interval-与原区间查询)实现，
其双库证据只覆盖合成区间事务。真实输出/诊断采集与业务额度、结算消费仍待联调。
实际生成消耗按 generated 区间长度求和，不能用 max-end 水位补齐未生成的空隙。
delivered/played 不减少消耗，但其存在也阻止后续声称从未外发、无需清理。

### 2.3 保存与删除默认值

下表是目标保留策略与建议，不表示每项默认值或管理调整入口均已实现，也不构成法规符合性声明。当前 Asset 上传进程默认 TTL 为 7 天，可通过 `SPEECHNEXUS_ASSET_DEFAULT_TTL_SECONDS` 或请求中的 `ttl_seconds` 调整；实际生效期限在原始记录中固定；更改进程默认值不会修改已有 Asset 或其重放身份，详见[资产保留与引用](../components/production-assets.md#retention-and-references)。延长保存只影响尚未删除的内容，不能恢复从未保存的音频。

当前 Asset 的有效期按数据库时钟在原始记录中确定；即使维护器尚未将状态更新为
`expired`，读取时达到期限也会被拒绝。到期不可读取不等于对象已物理删除：维护器仍需
处理引用、未决写入和删除账本。存在对象证明时，须确认固定版本已清理；无对象证明且
没有写入者时可无需删除对象完成清理，写入结果未决则保持阻断。

普通生成音频的制品保留已按同一原则落到 Artifact 上。结果发布时按配置
`SPEECHNEXUS_ARTIFACT_RETENTION_SECONDS`（默认 30 天，范围 1 小时至 10 年）写入
`expires_at_us = created_at_us + 窗口`，截止时刻随行固化；更改进程配置不会改写已记录
的期限。读取按数据库时钟判定：到达 `expires_at_us` 后内容即返回 `410
artifact_expired`，即使清理进程尚未运行；`410 artifact_deleted` 表示清理已确认移除该
版本；两者都不重建内容，也不隐藏已提交行的元数据。

清理是独立的 `artifact-retention` 进程，一次 pass 有界且分两段：先把已到期且仍为
`ready` 的行改为 `expired`，再删除该行固定版本的对象，取得移除确认后才改为 `deleted`。
选择和状态转移都重复同一条期限谓词，处于保留期内的行不会被选中，放宽的查询也无法提前
删除内容；移除未确认时保留 `expired`，下载答案不变并在下一 pass 重试。行本身保留
`created_at_us` 与 `expires_at_us`，确认移除时在同一条语句里写入 `deleted_at_us`，
`artifact_state` 与移除时刻由此不可能互相矛盾（表级 CHECK；迁移前已存在的 `deleted` 行
因无任何可观测来源而保留 `NULL`，CHECK 以 `NOT VALID` 只约束之后的写入，这段历史按
「迁移前删除、不可追溯」处理，不用推算值填充），删除账本因此是持久记录而不是只有日志：每次决策另输出一行 JSON（制品标识、决策、期限、移除时刻、数据库时刻）与 pass
汇总，清理范围可在事后回放到行。该进程使用独立身份 `sn_artifact_retention` 与
`artifact_retention_grants`（`SELECT` 加 `UPDATE (artifact_state, deleted_at_us)`），启动时
拒绝任何更宽的写权限，包括 API 运行身份持有的 schema 级权限。

期限由两个时钟共同决定，差值要计入运维预期：`created_at_us` 在发布时取应用时钟
（`time.time_ns() // 1000`），而到期判定使用锁后独立短探针读取的数据库 `CURRENT_TIMESTAMP`。设
δ = 应用钟 − 数据库钟，则实际保留时长 = 配置窗口 − δ：应用钟偏快会让内容比配置提前 δ
到期，偏慢则推迟 δ；已写入的 `expires_at_us` 本身不会因此改变，判定始终只对一个数据库时刻
比较。δ 应保持在节点时间同步误差量级（秒级以内），差异较大时先修时间同步，不要靠调大窗口
掩盖。

Job 终态不受保留期影响：保留期届满只改 Artifact 的状态，Job 行与其结果引用不被删除，
`GET /v1/nexus/jobs/{job_id}` 的制品投影仍要求该 Artifact 为 `ready`，因此内容已退休的旧
Job 读取返回 `503 artifact_service_unavailable`，这是既有投影契约（一个 Job 的结果必须
仍可服务），不是本次新增的拒绝。结算不受影响：调度器在保留期届满后重放同一发布仍可结算
为 `succeeded`，因为重放判定的是「这是不是本次 Job 的已提交发布」，而不是「内容是否仍可
下载」。

| 数据 | 默认行为 / 保留建议 |
| --- | --- |
| 实时 PCM / TTS 网络音频块 | 只在受限内存缓冲；不永久保存，不进入日志和调试导出 |
| 普通同步请求与结果 | 不自动建立供用户浏览的永久内容记录；执行与恢复可能持久保存私有命令、输入或 staging 结果，按具体链路和清理规则处理，不将公开 receipt 当作内容重放保证 |
| 文件转写输入 | 用户通过受控上传提交保存意图，目标默认 7 天；创建 Job 时检查与任务期限相容。上传可能被拒绝或结果未知，只有完成检查和发布才可视为 ready。当前 Asset 默认 TTL 为 7 天，但公开音频检查尚未接入 |
| 普通生成音频 | 默认 30 天；显式保存到项目的成品按项目保留策略 |
| 会话转写 / 项目文本 | 默认仅经用户选择保存；选定工作空间自动保存策略时，开始前明确提示；建议 90 天 |
| 有声书原稿与成品 | 工作台随项目保存输入和已选择保留的结果副本，独立于底座临时 Artifact TTL；删除工作台内容按项目依赖执行 |
| 声音参考材料 / 特征 | 仅创建声音流程明确提交后保存，随 voice revision 生命周期与来源 / 使用确认记录管理 |
| 审计 | 建议 180 天，尽量只保存元数据；备份恢复后仍执行到期与删除规则 |
| Job 事件与终态元数据 | 建议 30 天；幂等记录至少符合 [错误与幂等](speech-api.md#16-错误分页与幂等)，活动意图不按短 TTL 删除 |
| 实时终态协调元数据 | 会话终结后 15 分钟；不构成历史音频恢复能力 |

执行中的输入与待发布成品使用有界引用租约，防止 TTL 在任务中途删除依赖；租约不能无限延长过期数据。创建时发现输入有效期不足，应拒绝或按部署策略显式延长引用保留。已发布声音所需的参考 / 特征材料形成随音色生命周期管理的已提交声音资产，不依赖原始上传输入的短期 TTL 或无限续租。当前 Asset 维护器能检查已有引用，但 Job / 工作台引用写入尚未由该组件交付；不能仅凭引用表存在认定任务输入已受到上述保护。

普通删除先列出有效的持久依赖与执行租约并拒绝破坏，包括当前无任务执行但仍被 VoiceRevision 引用的重建材料。级联删除须经预检和明确范围确认，活动执行按原身份取消并协调清理；删除契约不提供绕过停止证据的强制删除标志。执行未确认停止前不释放预算或删除仍被使用的材料。绑定禁用是独立生命周期操作，不能替代删除确认或停止证据。

底座源 Artifact 删除或到期不自动追删已提交的工作台独立副本；项目删除按工作台自己的依赖和保留策略执行。跨模块引用须由各自所有者分别处理并重新预检，不跨模块自动级联。

删除覆盖数据库、对象存储、缓存、搜索投影和旧 staging；备份按明确周期自然淘汰，并保存最小删除账本，恢复后在对外服务前重新应用删除与强制禁用。级联范围须显式列明，不能悄悄破坏其他项目或独立保存副本。内容摘要只在部署 / 工作空间内去重；共享分组不构成保密空间，不输出可用于任意探测内部对象的存储查询接口。

上述覆盖与恢复是目标要求，不代表当前删除闭环已验收。工作台现有对象清理按固定前缀执行有界扫描，未逐版本删除，也不保证完成标记证明前缀已空；底座主动删除与跨模块停止协调仍待实现。具体状态和限制见[数据删除](data-deletion.md#workbench-当前实现与恢复边界)。

### 2.4 上传与网络边界

文件以有界流上传至私有 staging，检查 magic bytes、MIME、大小、解码后时长和采样参数后转为 ready；解码器运行在无网络、有限 CPU / 内存 / 时间的受限进程。只接受 allowlist 格式，拒绝归档炸弹、未知序列化权重与用户提供的本地路径。首版不提供任意远程 URL 导入、动态下载模型或外部回调 URL。

这是音频输入的目标检查链；当前默认 Asset 工厂使用文本检查器，公开音频检查尚未接入，见[音频资产检查](../archive/components/audio-asset-inspection.md)。不能仅凭上传入口或沙箱组件存在认定音频已经按上述条件检查并 ready。

模型与 tokenizer / codec 文件在部署准备阶段离线准备，核对来源、revision、文件集与摘要后发布绑定。voice 特征采用经过校验的安全格式与已批准生成流程，不允许上传任意 pickle / 代码。声音素材的来源与使用确认作为资源元数据记录；访问与删除遵守当前部署功能策略和依赖裁决，不宣称已有按人授权。

工作台 LLM 仅接部署批准的本机 / 内网服务，内容不得出网；普通请求不能指定端点，内网代理也不能将业务内容转发到公有云。该约束同时适用于观测导出和浏览器资源。模型与镜像的制品准备独立于业务运行，运行时不依赖外部下载。若内网 LLM 与语音服务同机，其占用计入部署物理预算，不能成为实时保留之外的隐形竞争者；见 [ADR 0003](../decisions/0003-workbench-llm-network-boundary.md)。


主动删除的机器入口、依赖版本 pin、确认范围、异步清理状态、独立副本和恢复屏障
见[数据删除与依赖裁决](data-deletion.md)。容量每槽六维下限、运行角色权限与同步
事务投影见[应用事务方案](coordination-transactions.md)和[精简协调草案](distributed-coordination-schema.md)，
删除不得清除协调与执行证据。
