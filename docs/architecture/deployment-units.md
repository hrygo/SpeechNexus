---
title: "SpeechNexus 部署单元与平台规划"
status: active
version: "0.3.0"
date: 2026-11-21
---

# SpeechNexus 部署单元与平台规划

本文维护部署单元、平台边界、节点绑定与装配顺序。决定依据为
[ADR 0011](../decisions/0011-distributed-deployment-and-platform-boundaries.md)，
集群与事务要求继续沿用 [ADR 0004](../decisions/0004-cluster-ready-architecture-and-single-node-mvp.md)
和 [ADR 0006](../decisions/0006-cluster-coordination-and-storage-portability.md)。

**分布式部署是产品目标，单节点是同一架构的验证拓扑。** 部署单元可以分布在不同主机，
同一 Python 包、仓库或镜像不意味着必须同机运行。以下平台要求是设计目标，
不表示跨平台、跨主机或高可用资格已经通过。

**以松耦合、尽量跨平台为目标。** 应用依赖公开或内部契约、显式配置和持久事实，
平台特定实现留在执行适配器；逻辑角色不自动增加网络服务、数据库或独立发布包。
同一制品可提供多个明确入口，但每个运行进程必须有确定职责、权限和依赖范围。

## 1. 部署单元

| 单元 | 职责与当前入口 | 平台目标 | 节点与依赖边界 |
| --- | --- | --- | --- |
| 入口代理、AdminUI、Workbench 前端 | TLS、同源路由、静态资源；两个 Web 应用独立构建 | 静态资源不绑定推理平台；代理按其运行时验证 | 可独立于业务与算力主机；工作台页面与 Workbench API 是不同单元 |
| Speech API | 公开语音资源、任务与管理投影；已有 `speechnexus-api` | 业务与控制代码不依赖 CUDA 或 Linux 内核 API；以 macOS、Linux 分别验证 | 通过 PG、对象存储及内部协议协作，不直接管理引擎或容器 |
| Workbench API | 项目、稿件、会议、纪要、保存副本；已有 `speechnexus_backend.workbench.runtime:create_app_from_env` 工厂 | 与 Speech API 相同的应用平台目标 | 独立配置和表所有权；只经公开语音协议消费底座，可选 LLM 是批准的内网端点 |
| Realtime Gateway | 实时连接、会话 owner / epoch 和有界流 | 不因实时接入而要求 GPU 或 Linux 专属 API | 按固定会话 owner 路由；独立进程部署与正式业务装配待补齐 |
| Scheduler、Job Worker | 完整准入、分池调度、任务 claim、outbox 与恢复 | 与推理运行时解耦，分别验证应用平台 | 以 PG 持久事实协调；独立启动入口及完整业务装配待补齐 |
| 工作台后台处理 | 纪要、导出、保存副本与删除恢复 | 按实际媒体依赖单独验证，不要求本机运行语音引擎 | 当前部分循环由 Workbench runtime 按配置和依赖条件管理；导出循环只认领排队任务，运行中 claim 和结果未知需单独恢复；独立 worker 入口待补齐 |
| 已有专用后台入口 | `speechnexus-runtime-delivery-worker` 投递运行时意图；`speechnexus-asset-maintain` 维护 Asset；`speechnexus-job-dispatch-worker` 已注册公开 Job 派发入口 | 应用平台按入口分别验证 | 前两者不代表通用 Job Worker；派发入口已装配生产 planner 与结果发布器，planner/对象存储未就绪时仍在领取前 fail-closed，不代表真实引擎、GPU 或部署资格已验收 |
| Binding 停用协调 worker | `python -m speechnexus_backend.workers.binding_disable_worker` 处理持久停用意图 | 应用平台和网关连接按实际部署验证 | 需要独立扫描与结算身份；默认 Compose 不启动，`binding-disable` profile 按需启用。停用回执不代表清理完成或预算已释放，见[运维说明](../operations/compose-minimal.md#12-按需启用-binding-停用-worker) |
| 同步 TTS 结算 worker | 跟随持久结算记录，协调停止证据与租约释放；同步 TTS 配置与资格检查通过后，工厂在 API 生命周期内启动循环，也提供 `python -m speechnexus_backend.workers.tts_settlement_worker` 独立入口 | 应用平台和网关连接按实际部署验证 | 结算循环使用独立数据库身份；具体配置、资格和恢复条件见[同步语音合成](../components/synchronous-speech.md) |
| Execution Gateway | 持久提交屏障、执行、取消、观察与停止证据；已有 `speechnexus-gateway` | 协议和编排不要求 CUDA；当前节点适配器随 Linux 算力栈资格验证，其他平台未资格化 | 绑定受管 `node_id` / `gateway_id` 与引擎代次；现有 `fcntl` 入口锁要求同节点、同网关身份的候选进程共享私有锁目录 |
| Node Controller | 批准模板的容器生命周期；已有 `speechnexus-node-controller` | 当前 Docker daemon 适配器服务于 Linux 容器节点；控制协议不绑定调用方平台 | 与实际受管 daemon 所在节点绑定；独占受限容器管理权限，不要求业务调用方同机 |
| 推理引擎、引擎扩展及模型 | 当前选定的 CUDA / vLLM、vLLM-Omni 和固定模型组合 | 当前路线以 Linux 为目标，按硬件、镜像与模型组合资格化 | 独立镜像、依赖锁和 Python 环境；API、工作台不安装或直接调用 GPU runtime |
| 音频安全检查 | 独立检查容器：非特权、只读根、无出站网络，私有 HTTP 检查接口 | 需要 Linux 容器与 CPU，不需要 GPU | 是 CPU 媒体执行边界；不持有 PG/对象存储凭据，不写持久状态；默认 API 未启用，设计见[独立检查容器](../components/asset-inspection-container.md) |
| PostgreSQL、S3 兼容对象存储 | 全局权威记录与固定版本输入、制品 | 按各数据服务的平台支持和部署资格验证 | 两种数据服务可分别部署；不要求与业务或算力同机 |
| 迁移与部署工具 | 版本化 DDL、最小授权、批准模板和制品准备 | 按工具及目标环境验证 | 使用独立部署身份；正常业务启动不执行迁移或扩大权限 |

macOS 原生进程、Linux 原生进程与 macOS 上的 Linux 容器是不同验证对象。
同一单元在其中一种环境通过，不能替代另外一种；本规划不自动承诺其他操作系统支持。
CPU VAD、编解码与导出按 CPU、内存、磁盘和原生依赖验证，不因使用音频库就认定需要 GPU。
当前首批原生资格目标为 macOS、Linux。可移植协议应避免增加不必要的平台假设；
Windows 等平台保持未验证，支持范围扩展以单元的安装、启动和行为证据为准。

### 1.1 必须保留与可以消除的耦合

| 边界 | 规划决定 | 验证方式 |
| --- | --- | --- |
| 完整配方的 PG 事务 | 保留原子准入、预算、租约及 Job/outbox 的共同事务域；不拆成跨库补偿 | 复用协调事务验收，多进程部署不能改变一次提交或整体回滚 |
| 网关、引擎与控制器节点身份 | 保留真实节点、generation、入口所有权与停止证据；不得仅凭 HTTP 可达就迁走现有网关 | 同节点替换与旧进程恢复、错误节点/代次拒绝；物理接管另验 |
| API、工作台与后台循环 | 通过明确入口和配置独立运行；后台可暂由声明进程托管，不要求每个循环新增服务 | 关闭 Workbench 不影响 Speech；多副本不重复领取；入口声明与实际启动一致 |
| 包与依赖 | 按实际能力裁剪运行依赖；允许共用基础层，GPU runtime、daemon 权限和 Linux 沙箱不扩散到通用应用 | 干净环境只安装声明制品并启动，记录依赖闭包和权限 |
| 服务地址与进程通信 | 显式注入服务端配置；经既有协议或 PG/outbox 协作，不新建无必要 RPC | 独立上游、非回环端点与错误配置反例；禁用隐式本地回退 |

新适配器应复用稳定的能力接口。只有调用方和实现确实需要独立部署、扩缩或权限边界时，
才增加远程协议；更换操作系统本身不构成引入新协调服务或消息中间件的理由。

## 2. 物理拓扑

部署关系分为两张 **3840 × 2160** 终态目标图：总览表达服务与主机集群，细节图表达模型、引擎、实例和资源池。
主机与副本数量为拓扑示意，实际共置和容量受完整配方与各节点父预算约束。
实施与验收状态继续由本文后续章节及对应 issue 维护。

[![SpeechNexus 部署集群总览，4K](diagrams/deployment-clusters-v3-4k/01-cluster-overview-4k.preview.png)](diagrams/deployment-clusters-v3-4k/01-cluster-overview-4k.png)

[集群总览 4K PNG](diagrams/deployment-clusters-v3-4k/01-cluster-overview-4k.png) ·
[可编辑 SVG](diagrams/deployment-clusters-v3-4k/01-cluster-overview-4k.svg)

[![SpeechNexus 模型、引擎与实例拓扑，4K](diagrams/deployment-clusters-v3-4k/02-model-instance-topology-4k.preview.png)](diagrams/deployment-clusters-v3-4k/02-model-instance-topology-4k.png)

[模型拓扑 4K PNG](diagrams/deployment-clusters-v3-4k/02-model-instance-topology-4k.png) ·
[可编辑 SVG](diagrams/deployment-clusters-v3-4k/02-model-instance-topology-4k.svg) ·
[构图分析、来源与验证](diagrams/deployment-clusters-v3-4k/README.md)

### 2.1 各类扩容关系

| 对象 | 扩容方式与持续成立的约束 |
| --- | --- |
| 入口代理、Speech API、Workbench API | 同角色增加副本；不同角色独立扩缩，幂等、配额与业务权威记录保持持久共享 |
| Realtime Gateway | 多副本承接不同会话，单会话固定 owner 与 stream epoch；故障接管遵守新 epoch 和缺口协议 |
| Scheduler | 多进程分配不同逻辑池；单池只有一个有效 owner，以 PG 租约和 fencing 约束接管 |
| Job Worker、工作台后台 | 并发认领各自模块的持久工作，保留 attempt、fencing、幂等与恢复证据 |
| 同模型引擎实例 | 相同绑定修订部署多个独立 `instance_id` / `generation`；每实例属于一个节点、一个逻辑池，准入选定实例后提交 |
| 不同模型与运行时 | ASR、CustomVoice、Base、VoiceDesign、对齐和分人使用各自实例；同机共置仍共享父预算，跨模型配方一次核算全部阶段 |
| 计算主机 | 各真实 HostNode 拥有自己的 Gateway、Controller 和父物理预算；新增主机、实例与容量声明后纳入池聚合 |
| CPU 执行能力 | CPU VAD 运行副本隔离会话状态，媒体沙箱按 Linux 隔离能力部署；具体装配依照第 4 节设计，不因图示自动增加 RPC 服务 |
| PostgreSQL、S3 | PG 保持单写权威与备副本；S3 通过统一端点提供存储集群，复制、持久性和接管按各数据服务方案验证 |

模型副本图中的同色点线表示同绑定的独立副本关联；请求路由、节点故障处理与容量隔离以运行时协议为准。
同模型横向副本与单实例多 GPU 切分分别规划和资格化。

同一资源池可覆盖多个算力节点，实例与物理父预算归属真实 `host_node_id`。
不能给不同主机配置相同节点身份来绕过绑定检查，也不能以主机有空闲 GPU 推断该节点具备资格。
业务服务和算力节点分机时，网络延迟与实时流缓冲须进入实际容量和延迟测量。

## 3. 通信、权限与持久状态

- **业务与执行分离**：Workbench 只消费公开语音协议；Scheduler / Worker 经内部协议请求
  Gateway 和 Controller。业务 API、工作台与通用 worker 不持有引擎凭据或 Docker socket。
- **单一事务权威**：完整配方的配额、节点/实例预算、全部阶段租约及 Job/outbox 仍在同一
  PostgreSQL 事务域内准入。按部署单元拆进程、表所有权或凭据，不拆成跨库双写。
- **内容传输**：跨单元的持久输入和制品使用固定版本、长度与摘要的对象引用；实时流使用
  约定的网络协议。不以共享宿主目录或本地文件描述符跨主机传递业务内容。当前文件 ASR
  命令引用不含 S3 version ID；输入适配器在每次读取时固定 HEAD 所得版本并核验长度和摘要，
  不能将其视为命令直接固定了对象版本，详见[冻结执行输入](../components/frozen-execution-inputs.md)。
- **节点本地事实**：Gateway 的本地锁只保护同一节点网关的进程入口；Controller 的 SQLite
  保存本节点操作回执和停止检查点。它们不承担全局准入、预算或业务数据库权威，
  节点故障后不能仅凭本地记录缺失推断已停止或可释放预算。
- **服务配置**：各进程使用明确身份、服务端点、最小凭据、Host / Origin 与连接池配置。
  内部跨主机连接使用 TLS；业务内容、代理、浏览器资源与观测均遵守部署网络边界。
  `localhost` 仅表示该进程所在主机，不能作为远端服务的隐式发现或回退。
- **网关组件凭据的明文边界**：所有出示 `SPEECHNEXUS_EXECUTION_GATEWAY_COMPONENT_CREDENTIAL`
  的入口对网关 origin 共用一条规则：HTTPS 放行，明文 HTTP 只在 loopback 放行。非 loopback 的
  明文部署必须在 `SPEECHNEXUS_EXECUTION_GATEWAY_ALLOW_PLAINTEXT_ORIGIN` 中逐字写出该 origin
  （形如 `http://gateway:8010`），没有默认值、不从网关地址推导，也不按私有网段或服务名自动放行。
  这是「接受凭据在该网络上明文可见」的显式决定：单机 Compose 网桥可以接受，跨主机或共享
  网段应改用 TLS。规则的唯一实现是 `speech/domain/gateway_origin.py`，各入口只做配置校验；
  校验在配置解析或构造期执行，不按请求执行，因此错误配置在使用凭据之前就停止启动。
  覆盖的入口是：API 进程的同步转写、同步语音合成、ASR 结算运行时与 TTS 结算运行时，
  Job 派发 worker、独立 TTS 结算 worker、binding 停用 worker、TTS 恢复命令，以及取消对账
  worker（`job_cancellation_runtime.py`）。`tests/ci/test_gateway_origin_coverage.py` 从源码
  推导「读取凭据环境键的模块」，要求每个都调用该规则，因此新增入口不会静默绕过。

对象发布、删除账本、提交未知、取消与预算释放继续由既有契约和所有者负责。
本规划不新增状态、错误码、公开路由或用户身份体系。

## 4. Linux 媒体检查边界

音频检查是**独立部署单元**：一个非特权、只读根、无出站网络的检查容器，经部署内网的私有 HTTP
接口接收一次上传的字节，返回可被 API 复核的解码回执。平台边界、调用协议、输入传递、安全加固、
容量、生命周期与配置见[独立检查容器](../components/asset-inspection-container.md)。

该容器不需要 `CAP_SYS_ADMIN`：命名空间、只读挂载与能力集由容器运行时在创建时建立，容器内进程
不调用 `unshare`/`mount`/`pivot_root`/`setns`，也不在容器内再起 bubblewrap。业务内容只经
「客户端 → API」与「API → 检查容器」两条链路，检查容器不持有对象存储或 PG 凭据，不写任何持久状态。

实现上，`SPEECHNEXUS_ASSET_INSPECTOR=audio` 时
[AssetRuntime](../../backend/src/speechnexus_backend/runtimes/asset_runtime.py)在创建连接池与对象存储客户端
之前装配 HTTP 适配器，解码与内容判定全部由检查容器完成；API 进程内不再有 bubblewrap 检查组，旧
监督器已删除（[历史边界](../archive/components/audio-asset-inspection.md)保留其设计事实）。默认
`text` 装配 `TextAssetInspector`，公开音频路径返回 `503 asset_inspection_unavailable`。不能把沙箱
代码位于 backend 包内等同于 API 启动必须使用 Linux，也不能以健康检查或镜像存在推断该单元已验收。

容器形态不改变既有约束：机器契约先冻结再新增路由；本地 `BinaryIO` 接口不能当作远程协议使用；
检查版本、限额与可验证回执必须显式定义；Linux CPU 媒体组件可与算力组件同机，但要独立核算资源，
不占用 GPU 槽位；不得以忽略类型错误、改用普通 PID 或降低隔离/停止证据要求取得跨平台通过。

## 5. 当前装配与证据

| 已核对事实 | 能证明的范围与缺口 |
| --- | --- |
| [当前 Compose](../../deploy/compose.yaml)默认包含 PG、MinIO、对象存储初始化、Speech API 和 Gateway；两个 Web 容器及部分运维入口须显式启用 profile | 单节点 bootstrap；不含独立 Workbench API、Controller、完整后台角色或真实模型装配，也未提供同步 TTS API 配方及结算数据库配置，不能据此宣称公开 TTS 可用 |
| Compose 映射到宿主的 PG、MinIO、API、Gateway 和可选 Web 端口均绑定 `127.0.0.1`；容器间使用默认网络 | 这些绑定限制的是宿主端口监听地址，不构成容器网络出站隔离或生产入口认证；远程访问和部署网络策略须另行配置并验证 |
| Compose 中 API 访问 Gateway 与 MinIO 的默认地址使用 HTTP | 这是单节点 bootstrap 连接，不能证明跨主机 TLS；分机部署须为各连接配置并验证认证与传输保护 |
| Compose 的对象存储初始化、API 及网关文件执行配置复用 MinIO 根凭据 | 这是本地 bootstrap 配置，不证明生产对象存储最小权限；生产须分别配置并验证受限身份与授权 |
| [Web 代理](../../deploy/web/nginx.conf)监听 HTTP `8080`，通过显式配置分别转发 Speech 与 Workbench 路径 | 此配置不终止入口 TLS，也未装配独立 Workbench runtime 或实时 owner 路由；跨主机上游须使用受信 TLS 并另行验证 |
| [Backend 主入口](../../backend/src/speechnexus_backend/main.py)固定启动 Speech ASGI 工厂 | `process_role` 是身份声明；设置为另一个角色不会自动选择其服务入口 |
| [Workbench 工厂](../../backend/src/speechnexus_backend/workbench/runtime.py)可单独启动，部分后台循环由其生命周期托管 | Workbench 后台尚无独立 worker 入口；其他职责的专用后台命令见第 1 节，不能据此认定 Workbench 后台已独立交付 |
| [Python 镜像](../../deploy/images/python.Dockerfile)当前同步所有 workspace 包 | 共享镜像不要求服务同机，但尚未按部署单元收敛运行依赖与检查范围 |
| [Backend 依赖](../../backend/pyproject.toml)直接包含 `av`，Workbench runtime 内托管部分后台循环 | 媒体原生依赖与 Web 生命周期仍有装配耦合；不证明必须使用 Linux，也不证明已经可以独立扩缩 |
| [现有 CI](../../.github/workflows/ci.yml)使用 Ubuntu runner | Linux 检查不替代 macOS 原生安装/启动/行为验证；共享镜像和模块导入均不能补足平台资格 |
| 2026-10-26 的检查中四个 ASGI 模块在 macOS 上导入成功，未加载 Linux 音频沙箱 | 只证明当时的模块导入；未证明当前版本在各平台的服务启动、数据库操作、媒体能力或完整业务链通过 |
| [开发脚本](../../scripts/dev-env/bootstrap.sh)固定 Linux ARM64 / APT / systemd | 当前开发环境约束；不能推广为所有产品部署单元的操作系统要求 |

历史审查与交接文档保留其原时点事实；当前支持声明应同时给出单元、平台、启用能力和证据。
全仓 `mypy --platform linux` 通过只证明相应静态检查，不能作为 macOS 兼容性或多机验收证据。

## 6. 装配顺序与验收

1. **整理部署制品**：为每个实际服务列出唯一启动入口、依赖、环境变量、身份、最小权限、
   镜像/依赖锁、持久目录、私有临时区及健康/就绪检查。按需提供应用、数据和算力节点配置，
   不复用 bootstrap owner；迁移与授权使用独立部署步骤。
2. **接通业务与后台角色**：补齐独立 Workbench 上游、正式 Job/调度入口、实时 owner 路由，
   明确各后台循环是嵌入哪个已声明进程还是独立 worker。关闭可选工作台不影响语音底座，
   worker 重启恢复须逐类验证持久队列、已有 claim 与结果未知的处理，不能仅凭循环重启认定
   在途工作已恢复，也不能因同机运行跳过 claim、fencing 或提交屏障。
3. **封装平台特定执行**：保持引擎环境独立锁定，媒体检查按上一节完成边界设计和资格验证。
   CPU 预处理若拆到另一节点，仍须纳入完整配方的原子准入、资源预算及恢复证据。
4. **建立分层平台检查**：业务与控制模块在 macOS、Linux 分别检查依赖安装、导入、配置、
   服务启动和适用测试；Linux 沙箱、daemon 与 GPU 测试在对应环境执行。平台专属代码按
   部署边界维护，不能只在全仓检查中屏蔽错误或把必要测试跳过记为通过。
5. **联调并验证分机拓扑**：可先把业务/控制服务与算力服务放在不同主机或隔离虚拟机中联调，
   经实际网络完成公开文件 ASR/TTS 链和已启用实时链；记录平台、版本、实例/代次、拓扑、
   延迟与容量。正式发布资格须按[当前需求](../prd.md#o-physical)验证物理多主机，备用 GPU 接管另验；单机不同进程、
   回环 TLS 或隔离 VM 不替代既有物理要求。
6. **验证故障和内容边界**：覆盖网络中断、响应丢失、业务 worker/Gateway/Controller 重启、
   DB/对象存储不可用及引擎仍运行的取消未知；核对原身份恢复、无重复发布、无提前退预算，
   并验证内容不出部署网络。多副本接管与 HA/RPO/RTO 仍需各自验收。

上述未交付项按实际实现和验证逐项更新；设计状态不替代运行配置、部署制品或机器契约的交付。下一阶段针对多网关通道合一（`GatewayLaneCatalog`）、独立 `realtime-gateway` 与 `speechnexus-workbench-worker`（含导出桶租约崩溃接管与按 attempt 隔离的对象暂存屏障）、常驻主备选主 `speechnexus-reconciler`、K8s 无状态控制器及 `python.Dockerfile` 三 Target 瘦镜像（配合既有独立 `node-controller.Dockerfile`）的具体拆解步骤与回退开关，见[全局架构收敛总纲](../plans/2026-12-28-architecture-optimization-blueprint.md)及下属[分册 02（WS-2）](../plans/2026-12-28-architecture-optimization/02-ws2-composition-lanes-and-images.md)、[分册 04（WS-4）](../plans/2026-12-28-architecture-optimization/04-ws4-cross-plane-control-and-reconciler.md)、[分册 07（14 刀实施与回退手册）](../plans/2026-12-28-architecture-optimization/07-execution-playbook-and-rollback.md)与 [ADR 0017](../decisions/0017-architecture-convergence-and-runtime-simplification.md)。

## 7. 实施任务与门禁

2026-10-26 按“松耦合、尽量跨平台”完成[方案审查](../archive/audits/2026-10-26-deployment-units-review.md)。
以下任务和门禁保留当时的跟踪关系，不能作为当前任务状态或完成分母；当前需求、实施和验证关联见
[交付跟踪矩阵](../plans/delivery-tracking.md)。任务创建与文档修订不代表实现、CI 或运行资格通过。

| 交付 | 跟踪项 | 范围与既有职责 |
| --- | --- | --- |
| 服务入口清单、按能力裁剪依赖及制品 | [#225](https://github.com/hrygo/SpeechNexus/issues/225) | 平台制品；不代替 #22/#24 的正式业务循环 |
| 独立 Workbench API 上游与部署装配 | [#226](https://github.com/hrygo/SpeechNexus/issues/226) | Web/Workbench 装配；真实业务分别按既有 Gate 验收 |
| Linux 音频检查部署适配决定与契约交接 | [#227](https://github.com/hrygo/SpeechNexus/issues/227) | 先确定最小形态；公开音频 ready 与真实检查仍由 #21/#30 负责 |
| macOS/Linux 原生 CI 与平台依赖隔离 | [#228](https://github.com/hrygo/SpeechNexus/issues/228) | 实施可失败的检查和必需汇总；当时尚未交付 |
| 松耦合与原生平台联合证据 | [Gate D1 #229](https://github.com/hrygo/SpeechNexus/issues/229) | 接收上述制品并核验实际行为，接入 G5，不自动放行 |

| 门禁 | 必需证据 | 放行限制 |
| --- | --- | --- |
| D1：服务与平台 | 逐单元/能力的入口、依赖、权限；macOS 与 Linux 原生安装、严格检查、启动、持久行为；独立上游和 Linux 专属执行验证 | 必需角色未装配、失败、跳过与未运行均保留缺口；不能靠忽略类型错误、Linux 类型模式或容器导入补齐 |
| G5：真实部署与发布 | 延续 [#18](https://github.com/hrygo/SpeechNexus/issues/18) 的前置与全部 AC；业务/控制面与算力分处物理主机，公开文件 ASR/TTS、已启用实时及跨机故障实际结果；备用 GPU、HA/RPO/RTO 各有证据 | 隔离 VM 可用于前置联调，但不替代既有物理多主机/备用 GPU 要求；D1 或 CI 绿灯不替代完整发布资格 |

检查结果应绑定集成版本、制品、平台/架构、配置能力与拓扑。门禁按对应维护者联合确认和
既定用户放行要求维护；子任务关闭、测试数量或文档状态不自动关闭 Gate。

[部署入口](../../deploy/README.md) · [整体技术方案](technical-blueprint.md) ·
[工程目录与依赖](../components/repository-layout.md) · [验证指南](../agent-verification.md)

## 8. 开发环境同构

开发环境的职责是验证生产形态，不是"能跑就行"。基线规则见
[ADR 0014](../decisions/0014-development-environment-isomorphism.md)：
部署单元清单以生产为基线，只允许两类差异——数据面实现（自建 PostgreSQL / MinIO
代替 SaaS）与 GPU 有无。省略一个单元就少一条被验证过的路径。

当前两台开发机：MacBook（Docker Desktop k8s）承担应用面与数据面，MegaCube（k3s）
承担算力面并为引擎提供真实 GPU。逐单元状态与同构缺口见
[目标架构图](target-architecture.svg)。

已声明为**开发环境无法验证**的项，不得在验收材料中计为覆盖：

| 项 | 原因 |
| --- | --- |
| 实时链路（Realtime Gateway） | 入口尚未实现，两台机器都不部署 |
| 中心级切换与对账 | 只有单库，无跨中心复制；只能靠演练脚本验证收敛 |
| 平台侧 GPU 行为 | 开发机是裸卡，不经智算平台 |
| 真实 RTT 与带宽 | 只能注入固定延迟 |

显存额度不依赖硬件上报，由部署配置声明并由 `libvgpu` 执行，见
[ADR 0015](../decisions/0015-gpu-memory-quota-by-configuration.md)。
