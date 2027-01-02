# SpeechNexus 实施计划

当前主入口为 [PRD](../prd.md)、相关设计和[需求矩阵](delivery-tracking.md)；[总控 #336](https://github.com/hrygo/SpeechNexus/issues/336)下十个 MECE Epic 维护能力边界。
[结构化关联源](delivery-issues.json)记录完整需求、设计、主责、实现/集成/验证事实、证据及可为空的实施关联。[GitHub 快照](github-issues-snapshot.json)保存渲染所需的 issue 字段与抓取时刻。刷新矩阵分三步：先抓取快照（`python3 scripts/dev-env/refresh-implementation-tracker.py --refresh-snapshot docs/plans/github-issues-snapshot.json`），再由该快照离线渲染（`--snapshot docs/plans/github-issues-snapshot.json --output docs/plans/delivery-tracking.md`；需要固定表头时加 `--snapshot-at <ISO 时刻>`），最后提交快照、关联源与矩阵。快照输入不变时重跑逐字节一致；CI 用同一离线命令重渲染并比对矩阵，手改矩阵会失败。
一个实施 issue 只登记一个需求；跨切面工作必须拆卡或只登记在唯一需求下。需求和事实变化先更新 PRD 或关联源。具体实施 issue 由[按需规划技能](../../.agents/skills/speechnexus-next-delivery/SKILL.md)在需要时创建，每张直属唯一 Epic，不提前铺 backlog。
远端刷新失败时保留旧输出，离线快照不替代实时状态。

当前战略规划：[最小同构集群实施规划](2026-11-20-minimal-isomorphic-cluster.md)（MegaCube 算力面 + 本机 k8s 应用面；2026-11-20 三项决定已裁决，按 S0–S8 切片执行）。

下一阶段全局架构收敛采用 **`1+7` 文档群**维护：主入口见[全局架构收敛与工程优化总纲](2026-12-28-architecture-optimization-blueprint.md)（配套拟议架构决定见 [ADR 0017](../decisions/0017-architecture-convergence-and-runtime-simplification.md)），下辖六份正交专题设计分册（[WS-1 连接池与权限预检](2026-12-28-architecture-optimization/01-ws1-db-pool-and-privilege-preflight.md)、[WS-2 组合根与三 Target 镜像](2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md)、[WS-3 Schema 授权同源与迁移屏障](2026-12-28-architecture-optimization/03-ws3-schema-grants-and-migrations.md)、[WS-4 跨面代次与协调守护](2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md)、[WS-5 唤醒总线与版本化媒体管线](2026-12-28-architecture-optimization/05-ws5-wakeup-admission-and-media.md)、[WS-6 前端 Query 与契约分包](2026-12-28-architecture-optimization/06-ws6-frontend-query-and-contracts.md)）及[分册 07：14 个独立 PR 实施与回退手册](2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md)；双中心生产拓扑与高可用定案见[双中心生产架构优化方案](2026-11-21-architecture-optimization.md)。

双端企业级 UI 全栈落地主计划见[企业级双端 UI 全栈实施方案](2027-01-02-enterprise-ui-full-implementation-plan.md)：基于已合入的明亮企业浅色双强调色 Token 基线与 [企业级双端 UI 详细设计规范](../design/speechnexus-ui-detailed-design.md)，按 6 波次 × 16 刀原子 PR 拆解契约扩展、后端/媒体真实读源、三栏工作站外壳与 12 项高可视化原语、管理端 6 屏与工作台 9 屏落地、遗留入口退役及五维真实验收门禁。

引擎运行时的切片与验收记录见[引擎运行时切到 Kubernetes](2026-11-25-engine-runtime-k8s.md)；其后续迭代顺序、判据与待决事项见[下一迭代规划](2026-11-26-engine-runtime-next-iteration.md)。

当前执行顺序与判据见[下一交付切片](2026-11-29-next-delivery-slice.md)：#1250 现场验收 → #1235 取消返还 → #1253 续租地址与失败面 → #1273+#1244 部署期镜像证明 → #1213 锁序 → #1217 表集合派生，并列 #1245/#1241 与 #1248 现场收口。

以下带日期材料保留各自时点，仅在查证相关决定或证据时读取，不承担当前排期或派工。

- [2026-11-04 Delegra 交付工作流设计](../archive/plans/2026-11-04-delegra-delivery-workflow-design.md)：历史平台化交付方案、试跑与阻塞记录；平台队列依赖已退役，现行规则见[交付 SOP](../operations/agent-delivery-sop.md)与[多 Agent 协作](../operations/agent-collaboration.md)。
- [2026-11-04 文档审阅清单](../archive/audits/2026-11-04-document-review-tracking.md)：本轮文档用途、核对依据与验证范围的历史记录。
- [2026-10-26 团队 A 最终交接](../archive/plans/2026-10-26-team-a-final-handoff.md)：A00–A07、媒体/回执及原件/资源交接；原候选与验证保留时点，后续集成修复见项目经理基线。
- [2026-10-26 团队 A 进展复盘与原下一阶段计划](../archive/plans/2026-10-26-team-a-review-and-next-phase.md)：历史基线、KR 与故障矩阵，已由收尾交接取代当前派工。
- [2026-10-26 团队 C 最终交接](../archive/plans/2026-10-26-team-c-final-handoff.md)：C00–C08 已集成范围、未决风险、A/B 接收方式、证据归档和全量 issue 核对；后续由新负责人重新安排。

- [2026-10-26 Paperclip 工作流与环境准备](../archive/plans/2026-10-26-paperclip-bootstrap-plan.md)：历史环境准备方案；保留当时的三机与 Harness 自检、回传和启用阻塞记录，当前执行按具体任务核验。

- [2026-10-24 团队 C Meeting/Minutes HTTP](../archive/plans/2026-10-24-team-c-meeting-http-handoff.md)：五项持久业务操作、原子封存/纪要关联、原键恢复及会议删除依赖；默认工厂13项，显式装配18项，生产/会议页面及完整资格继续。

计划按基准日期保存，阶段完成状态须有实际交付和验收证据。C 的旧 Goal 与[联审协作方案](../archive/plans/2026-10-26-team-c-next-phase-execution-and-collaboration.md)保留原范围与审查处理，已停止自动执行。

- [2026-10-24 团队 C 7cd18879集成](../archive/plans/2026-10-24-team-c-7cd-integration-handoff.md)：安全吸收#77/#79/#80/#81，保留237文件并重生成交集，新增Meeting/Minutes与公开realtime解析依赖；Python2735/PG269/Web1150及Chromium合成流程通过，实际handlers/会议与实时业务继续。
- [2026-10-24 团队 C 项目与稿件版本工作台](../archive/plans/2026-10-24-team-c-c1-editor-handoff.md)：正式生成客户端/页面、草稿与原键恢复、历史/冲突校对；53项针对性、Web940及4个Chromium合成上下文，一次终审两项Important已TDD修复，生产装配与完整资格继续。步骤见[实施计划](../archive/plans/2026-10-24-team-c-c1-editor-plan.md)。
- [2026-10-24 团队 C C1列表、状态与删除HTTP](../archive/plans/2026-10-24-team-c-c1-management-handoff.md)：3b8052安全集成、完整13项C1操作、作用域游标与版本化删除；Python2414/PG269/Web891，生产装配及完整资格待接入。步骤见[实施计划](../archive/plans/2026-10-24-team-c-c1-management-plan.md)。

- [原整体实施总控 #6](https://github.com/hrygo/SpeechNexus/issues/6)：已迁移的历史 Epic/工作包/Gate 结构，不作为当前派工入口。
- [2026-10-23 实施跟踪矩阵](../archive/plans/2026-10-23-implementation-tracking.md)：历史快照；原规划及 #142/#149 的范围由新矩阵完整承接。[旧编排清单](../archive/plans/2026-10-23-implementation-issues.json)保留原时点结构，当前刷新工具不读取此格式。
- [2026-10-23 三团队整体实施计划](../archive/plans/2026-10-23-three-team-delivery-plan.md)：三环境责任、25 个工作包及六阶段关口的历史规划；当前执行按新总控和矩阵。
- [2026-10-23 agent 三队启动指令](../archive/plans/2026-10-23-agent-team-startup-briefs.md)：历史启动与交接模板，保留原时点输入，不作为当前派工依据。
- [2026-10-23 团队 A 执行目标](../archive/plans/2026-10-23-team-a-goal.md)：A00–A07 的历史目标、KR 和完整范围；已转交新负责人重新安排，不再作为当前排期。
- [2026-10-23 团队 B 执行目标](../archive/plans/2026-10-23-team-b-goal.md)：B00–B07 原目标、范围与 AC，以及环境、停止探针和阻塞条件的历史来源；由新交付承接，不据此续开 Goal 或派工。
- [2026-10-24 团队 C 执行目标](../archive/plans/2026-10-24-team-c-goal.md)：C00–C08 的历史目标、原接力与完成条件，现已转为 superseded；[C00 版本单元交接](../archive/plans/2026-10-24-team-c-c00-version-handoff.md)、[C00 生成请求消费交接](../archive/plans/2026-10-24-team-c-c00-project-boundary-handoff.md)、[C00 元数据分页交接](../archive/plans/2026-10-24-team-c-c00-listing-handoff.md)、[C00 PostgreSQL 事务交接](../archive/plans/2026-10-24-team-c-c00-postgres-handoff.md)、[C00 删除事务交接](../archive/plans/2026-10-24-team-c-c00-deletion-handoff.md)、[C01 Admin 任务中心交接](../archive/plans/2026-10-24-team-c-c01-task-center-handoff.md)、[C02 文件任务与 A00 消费交接](../archive/plans/2026-10-24-team-c-c02-file-flow-handoff.md)、[C02 原始转写导入交接](../archive/plans/2026-10-24-team-c-c02-transcript-import-handoff.md)、[C04 合成播放交接](../archive/plans/2026-10-24-team-c-c04-media-handoff.md)、[C04 浏览器采集交接](../archive/plans/2026-10-24-team-c-c04-capture-handoff.md)记录本地实现与未验证项。
- [2026-10-24 原命令与对象输入接入](../archive/plans/2026-10-24-b03-frozen-inputs.md)：B01/B03 原持久命令、固定版本 MinIO 和当时文件消费者的历史输入接入边界。
- [2026-10-25 持久文件执行接线](../archive/plans/2026-10-25-b03-durable-file-runner.md)：提交后启动、原身份恢复、私有回执及后台生命周期；不替代真实引擎与公开业务链资格。
- [2026-10-22 分阶段实施计划](../archive/plans/2026-10-22-speechnexus-implementation-plan.md)：P0–P5、工作包、契约产物与初始预算。

- [2026-10-24 团队 C C00 文本字符边界交接](../archive/plans/2026-10-24-team-c-c00-text-handoff.md)：统一拒绝不可存储字符、保留合法文本，记录失败回滚与同键重试证据。
- [2026-10-24 团队 C C02 文件任务跨刷新恢复交接](../archive/plans/2026-10-24-team-c-c02-recovery-handoff.md)：记录创建/取消原键、只读恢复、事件水位及 Chromium 刷新证据；生产入口仍待接入，上传阶段恢复见后续交接。
- [2026-10-24 团队 C C02 文本配音交接](../archive/plans/2026-10-24-team-c-c02-tts-handoff.md)：固定文本素材及声音/参数版本，记录合成音频试听下载与 TTS 刷新证据。
- [2026-10-24 团队 C C02 上传阶段刷新恢复交接](../archive/plans/2026-10-24-team-c-c02-upload-recovery-handoff.md)：原输入与原上传键恢复、素材确认到 Job 的单记录交接，记录合成 HTTP/浏览器证据。
- [2026-10-24 团队 C C02 固定版本文本导出交接](../archive/plans/2026-10-24-team-c-c02-text-export-handoff.md)：固定原文/校对 revision 的 UTF-8 输出、事务外编码、删除后拒绝读取及 A00/C02 接入清单。
- [2026-10-24 团队 C C02 文本下载契约候选](../archive/plans/2026-10-24-team-c-c02-download-contract-handoff.md)：显式 revision、完整 UTF-8/空稿、响应头/错误和正负验收；待 A/C 正式冻结。
- [2026-10-24 团队 C C01 任务事件与正式入口](../archive/plans/2026-10-24-team-c-c01-events-handoff.md)：同源公开 Job/SSE、已确认水位/历史过期、正式 Admin 宿主及生产 bundle 的合成 HTTP 验证。
- [2026-10-24 团队 C C01 Admin 同标签页恢复](../archive/plans/2026-10-24-team-c-c01-recovery-handoff.md)：取消原键/目标、水位跨刷新与存储故障阻断，记录生产 bundle 的 Chromium 合成 HTTP 证据。

- [2026-10-24 团队 C C02 素材 HTTP 原身份恢复](../archive/plans/2026-10-24-team-c-c02-asset-reconcile-handoff.md)：A uploadAsset/Location 消费、原 Asset hint 跨刷新、无替代上传与合成 Chromium 证据。

- [2026-10-24 团队 C C02 正式文件转写入口](../archive/plans/2026-10-24-team-c-c02-host-handoff.md)：真实文件与同源公开 API、跨刷新原状态/事件/取消、原始 JSON 下载及正式 Chromium 页面证据。

- [2026-10-23 架构与契约修复验收](../archive/plans/2026-10-23-architecture-contract-repairs.md)：已完成的逐项交付与闭环证据。
- [2026-10-23 集群协调重构计划](../archive/plans/2026-10-23-cluster-coordination-refactor.md)：历史 DDL、事务契约和双库原型交付，以及当时的生产接入与集群资格计划。

[项目主设计](../speechnexus-product-architecture.md) · [文档索引](../README.md)

- [2026-10-24 团队 C C02 正式文本配音入口](../archive/plans/2026-10-24-team-c-c02-tts-host-handoff.md)：固定模型/声音/参数版本、原文本与原 Asset 恢复、WAV 试听下载与切换释放的正式 Chromium 证据。

- [2026-10-24 团队 C C05 固定稿件封存](../archive/plans/2026-10-24-team-c-c05-seal-handoff.md)：追加不可变 sealed revision、精确历史源、owner-only v2 迁移及真实 PG 重放/删除证据；会议页面和公开接口待接入。

- [2026-10-24 团队 C C05 提词跟随与手动阅读](../archive/plans/2026-10-24-team-c-c05-prompter-handoff.md)：有限窗口/旧稿旧epoch隔离核心、正式手动阅读、显式浏览器保存与恢复；自动语音接线及服务端持久化待完成。

- [2026-10-24 团队 C C05 服务端提词持久化](../archive/plans/2026-10-24-team-c-teleprompter-persistence-handoff.md)：接入两项已声明提词操作的独立 PG 事务、旧稿 revision 拒绝与原键重放、tombstone/cleanup 级联与最小权限；实时接线和真实语音跟随待完成。

- [2026-10-24 团队 C a98b2bb 集成核验](../archive/plans/2026-10-24-team-c-a98-integration-handoff.md)：保留173文件改动并吸收上游 #65–#68，记录组合验证及明确生成入口依赖。

- [2026-10-24 团队 C C06 内网 LLM 与纪要候选](../archive/plans/2026-10-24-team-c-c06-llm-handoff.md)：默认关闭、固定调用/预算/取消、sealed 源重检与真实 PG 删除屏障；持久任务、公开页面、助手和真实部署资格待完成。

- [2026-10-24 团队 C C06 持久纪要任务](../archive/plans/2026-10-24-team-c-c06-tasks-handoff.md)：原意图任务/attempt、绑定固定、提交未知恢复、最终发布屏障及未知请求物理清理保护；公开接入和真实资格待完成。

- [2026-10-24 团队 C 2874c839 集成核验](../archive/plans/2026-10-24-team-c-2874-integration-handoff.md)：保留191文件并吸收#69–#71；原样1659测试、隔离PG探针262、Web530和四条正式Chromium合成流程通过，公开生成入口和真实资格仍待完成。

- [2026-10-24 团队 C C07 固定依赖与局部失效](../archive/plans/2026-10-24-team-c-c07-render-handoff.md)：不可变版本指纹、显式生成代次、改文/角色换声局部stale核心；真实持久化/保存副本/独立导出及页面资格待完成。步骤见[实施计划](../archive/plans/2026-10-24-team-c-c07-render-plan.md)。

- [2026-10-24 团队 C C1 JSON消费者与7372778集成](../archive/plans/2026-10-24-team-c-c00-c1-handoff.md)：保留198文件、吸收#72–#74，接稿件命令及项目/稿件生成响应，记录1902测试/PG262/Web584/四条浏览器合成证据；HTTP和完整业务资格待完成。步骤见[实施计划](../archive/plans/2026-10-24-team-c-c00-c1-plan.md)。

- [2026-10-24 团队 C C1 HTTP与e0d8992集成](../archive/plans/2026-10-24-team-c-c00-http-handoff.md)：保留204旧C文件及双方README，消费生成HTTP入口和补充错误契约，七个项目/稿件操作与一致历史快照；2205测试/PG265（含真实loopback）/Web815，终审默认docs出站问题已TDD修复，生产root/迁移、页面和完整真实资格待完成。步骤见[实施计划](../archive/plans/2026-10-24-team-c-c00-http-plan.md)。

- [2026-10-24 团队 C 会议记录与纪要工作台](../archive/plans/2026-10-24-team-c-meeting-ui-handoff.md)：批准模板发现/源CAS、正式页面与标签页恢复；生产 Chromium→真实 C HTTP→隔离PG/fake LLM证据，真实模型/设备与生产装配仍待完成。步骤见[实施计划](../archive/plans/2026-10-24-team-c-meeting-ui-plan.md)。

- [2026-10-24 团队 C 9eea859 依赖集成](../archive/plans/2026-10-24-team-c-9ee-integration-handoff.md)：保留266文件，吸收#82/#83/#84；264个文件字节不变、README双语合并，Python3006/Web1268/PG295和C生产bundle真实浏览器回归。专业运行资格仍分别验收。
- [2026-10-24 团队 C 删除预检、确认与恢复页面](../archive/plans/2026-10-24-team-c-deletion-ui-handoff.md)：正式页面、原键恢复和完整范围确认；Web1283、隔离PG296及生产bundle真实HTTP浏览器。saved_asset完整图与A07恢复资格仍待联验。
- [2026-10-24 团队 C 实时ASR消费与字幕页面](../archive/plans/2026-10-24-team-c-realtime-asr-handoff.md)：生成事件语义、有界credit/PCM、原键恢复、最终正文草稿、断线gap及正式页面；生产bundle的合成REST/WS/麦克风验证，生产实时/TTS/双工/真实资格继续。[实施计划](../archive/plans/2026-10-24-team-c-realtime-asr-plan.md)。

- [2026-10-24 团队 C 实时TTS消费与播放](../archive/plans/2026-10-24-team-c-realtime-tts-handoff.md)：固定引用、文本冻结/credit、原键恢复、PCM有界Worklet与独立生成/网络/渲染水位；合成真实浏览器证据，生产TTS/双工与真实资格待验。[实施计划](../archive/plans/2026-10-24-team-c-realtime-tts-plan.md)。

- [2026-10-24 团队 C eb299f7 依赖集成](../archive/plans/2026-10-24-team-c-eb299-integration-handoff.md)：保留309文件并吸收#85–#88；Python3314/Web1471/隔离PG及业务浏览器296，ASR/TTS合成浏览器回归通过，专业运行资格及完整工作包继续验收。

- [2026-10-24 团队 C 音色设计/克隆创建任务](../archive/plans/2026-10-24-team-c-voice-create-handoff.md)：正式输入、已有voice_reference材料确认、持久Job及原键/存储屏障；候选/校验/发布/复用与真实资格继续。[实施计划](../archive/plans/2026-10-24-team-c-voice-create-plan.md)。

- [2026-10-24 团队 C 工作空间读取与2a46依赖集成](../archive/plans/2026-10-24-team-c-workspaces-read-handoff.md)：生成GET列表/详情、分页/历史/迟到隔离、正式Admin与合成浏览器，保留生产资格余项。

- [2026-10-24 团队 C Workspace 实际 HTTP / PG 浏览器联验](../archive/plans/2026-10-24-team-c-workspaces-live-handoff.md)：吸收 #94，生产 Admin 经真实 A GET/SQL 读取隔离 PG；显式服务注入，不宣称完整 AssetRuntime/S3 资格。

- [2026-10-24 团队 C 独立工作台服务入口](../archive/plans/2026-10-24-team-c-runtime-root-handoff.md)：真实 PG 装配、只读启动检查、非 owner 权限与默认关闭的 LLM；fresh owner baseline 由 A 协调迁移，完整生产资格继续。
