---
title: "受限节点控制器：接口、规则与当前实现"
status: active
version: "0.5.0"
date: 2026-10-24
---

# 受限节点控制器：接口、规则与当前实现

受限节点控制器（`node-controller`）是节点级的部署控制器，认领调度器为**本节点**创建的
`runtime-control` prepare / stop 意图，报告实例观察与停止证据。机器契约唯一权威是
[`contracts/internal/runtime-control.openapi.yaml`](../../contracts/internal/runtime-control.openapi.yaml)；
本文记录端口草图、可执行规则与实现状态，不重新定义协议字段。

控制器只接受批准模板对应的实例，不接受任意镜像、宿主挂载或 shell 命令；它不接收业务音频
或正文，也不拥有预算权威：实例内存的扣减、peak → steady 的账目变更与 lease 释放仍由
Scheduler 在自己的事务中完成，控制器只提供意图与观察事实。角色与部署边界见
[ADR 0004](../decisions/0004-cluster-ready-architecture-and-single-node-mvp.md)，
生命周期用例见[应用事务方案](../architecture/coordination-transactions.md#7-实例生命周期与详细实施要求)。

## 1. 端口草图

领域与应用层的规则不需要 HTTP 或容器即可验证；HTTP 外壳、持久意图存储与容器 adapter 另有
真实进程级探针与合成容器探针（见第 2、3 节结尾）：

```text
scheduler ──HTTP/组件凭据──▶ interfaces/http ──▶ NodeRuntimeControlService ──▶ IntentStore
                                                    │                          (本地持久意图)
                                                    │                          │
                                                    │                          └─ 幂等键 (node_id, intent_id)、版本
                                                    └──prepare/stop/inspect──▶ NodeRuntimePort ──▶ 容器 daemon
scheduler ◀──GET 原意图的持久观察事实─────────────┘
诊断调用方 ──POST reconcile──▶ 仅比较本地记录并返回差异，不写事实或调用 daemon
```

| 端口 / 位置 | 职责 | 实现状态 |
| --- | --- | --- |
| `domain/intents.py` | 意图身份、留宿内存值、观察状态、停止证据与实例头派生 | 已实现并有单元测试 |
| `domain/templates.py` | 批准模板注册表：镜像摘要固定、允许池、内存架构与峰值上限 | 已实现；模板清单与部署绑定待接入 |
| `domain/ports.py` | `IntentStore`、`StopCheckpointStore`、`NodeRuntimePort`、reconcile 快照 | 已有 SQLite 与 Docker 实现，真实联调范围见探针记录 |
| `domain/stop_checkpoint.py` | 原 stop 固定目标、退出/释放检查点、严格私有记录投影 | 已实现；机器契约在节点包内 |
| `application/runtime_control.py` | 认领意图、幂等重放、generation / fencing 门、drain 门、本地观察折叠与快照诊断 | 已实现并有单元测试 |
| `infrastructure/docker_api.py` | 本地 daemon 的最小 Engine API 客户端（固定操作集合，不接任意镜像/挂载/shell） | 已实现并有 double 测试 |
| `infrastructure/docker_runtime.py` | 受控容器 adapter：镜像摘要核对、标签化实例身份、prepare/stop/inspect 与停止双证据 | 已实现；合成容器真实探针见下文 |
| `infrastructure/template_config.py` | 批准模板配置文件加载（未知字段拒绝） | 已实现并有单元测试 |
| `infrastructure/sqlite_intent_store.py` | 本地持久意图事实（版本守卫、schema 版本、WAL + 同步提交） | 已实现并有单元测试 |
| `infrastructure/local_observer.py` | 随进程启停、有界轮转未决意图、调用节点自身 inspect | 已实现；合成容器重启后自动推进的证据见 HTTP 探针第 7 节 |
| `interfaces/http/` | `internal/runtime-control` 路由、组件凭据、`X-Request-ID`、契约错误信封与 `/healthz`、`/readyz` | 已实现并有单元测试与合约校验 |
| `app.py` / `main.py` / `settings.py` | 组合根、进程入口 `speechnexus-node-controller`、启动即校验的配置 | 已实现；独立镜像源码候选已有，实际部署与资格仍须验证 |

`tests/fake/controller.py` 与 `tests/fake/docker_api.py` 提供确定性的 `InMemoryIntentStore`、
`ScriptedNodeRuntime` 与容器 daemon double，
它们不接触真实容器；`tests/contract/test_node_controller_contract.py` 断言本包的错误码、
状态、池与内存架构枚举、请求字段与契约逐项相等，并把本包可产生的每种意图状态序列化成
契约响应形状校验，避免出现第二套字段定义。

## 2. 受控容器 adapter 与批准模板

adapter（`DockerNodeRuntime`）通过本地 daemon socket 操作容器，并把「能运行什么」全部留在
批准模板里：镜像引用与本地 image id、argv、readiness 规则、GPU 请求、只读制品绑定都由模板
声明，请求本身无法放宽其中任何一项。

- **镜像核对**：创建容器前 inspect 本地镜像，`image id` 必须等于模板的 `image_digest`；
  不匹配报 `unapproved_runtime_template`，不自动 pull。
- **实例身份**：容器写入 `nexus.*` 标签（node / intent / instance / generation / template /
  config digest / pool / gateway / binding / manifest / fencing token），因此控制器重启后仍能
  按 `(instance_id, instance_generation)` 找到自己的实例，也能识别身份不一致的容器。
- **容器加固**：`Privileged=false`、`CapDrop=["ALL"]`、`no-new-privileges`、`RestartPolicy=no`、
  `Init=true`、不发布宿主端口，绑定只来自模板的只读制品目录；GPU 请求按模板的
  `gpu_device_count` 生成 `DeviceRequests`。模板必须显式声明
  `container_memory_limit_bytes`（整数，至少 6 MiB，不大于模板峰值上界），同时设置 Docker
  `Memory` 与相同的 `MemorySwap`，禁止额外交换额度。请求的 unified peak 或 discrete host
  peak 必须覆盖这个固定上限；device peak 不用于覆盖宿主内存。
- **prepare 幂等**：同一 `(instance_id, generation)` 已有容器且标签摘要一致时复用，不再创建
  第二个；标签摘要不同则报 `intent_conflict`。
- **readiness**：模板声明 `process_running`、`tcp_port_accepting:port`，或
  `http_status_ok:port/path`，或需要真实预热的 `http_warmup_ok:port`。HTTP 健康探测只访问 daemon
  返回的容器 IP 与模板固定绝对路径，只认
  200，不使用环境代理、不跟随重定向、不读取健康响应正文；拒绝 URL、查询串、fragment、编码路径
  和相对路径。503、其他状态、断连与超时继续 `loading`（保持 peak）。
- **warmup 门**：`http_warmup_ok` 模板必须声明固定 `path`、`content_type`、只读 `body_path`
  与其 `sha256`、`attempts`（1–4）、整次动作的 `timeout_seconds` 与响应字节预算。端口可达后控制器
  逐次发送同一请求，每次都重新读取并核对请求体摘要；只有每次都拿到 200、身份编码且响应在
  字节预算内完整结束时才累计一次成功，达到 `attempts` 才报告 `ready`，否则保持 `warming_up`
  与 peak。摘要不符或请求体不可读时**不发送**任何请求。控制器不解析响应正文的语义，正文是否
  完整可信仍由拥有该协议的引擎适配器判定；HTTP 健康本身仍不是业务 warmup 或模型资格。
  尝试计数按容器与 generation 保存在 adapter 内存中；单次预热动作只有一个 wall-clock
  截止，按 instance 与 generation 锚定在首次 PREPARE 起点（镜像检查、容器创建/启动与
  inspect 之前），取模板 `timeout_seconds` 与意图 `deadline_at` 的较早者，地址选择、全部
  attempts 与响应读取共享剩余预算，`attempts` 不再乘大总时长；`deadline_at` 已过时预算
  视为已耗尽。同一代次内旧容器消失后重建的容器继承原截止，不重新起算；只有达到 ready、
  确认停止/释放或代次变化才结束该动作并丢弃锚点。预算耗尽后保持非 ready，不再发起地址
  探测或预热 POST；重复 prepare 不重置截止。控制器重启后按持久意图 `version` 判定恢复：
  `version > 1` 的未决动作只有同一进程内仍持有该 `(instance_id, generation)` 的锚点或
  进度时才按剩余预算继续；没有锚点则 fail-closed，保持 `warming_up`，不新建截止、不发起
  地址探测或预热 POST。重启后提交的新意图（`version == 1`）重新获得一份模板预算，不继承
  重启前的窗口。
- 一次预热观察先从 daemon 返回的 IP 中选定一个端口可达地址，地址选择的 TCP 探测共用
  `READINESS_TIMEOUT_SECONDS` 且不超过整次动作剩余预算；随后最多向该地址发送一次预热
  POST。普通 TCP 或 HTTP 健康探测则逐地址使用各自的配置超时，不承诺整个地址列表共用该
  预算。失败、断连或结果未知后不在同次观察换 IP 重发，后续观察仍按原容器/generation 继续
  预热，但全部尝试共享同一截止。
- `warmup.timeout_seconds` 是整次预热动作的硬截止：从首次 PREPARE 开始计时，覆盖镜像检查、
  容器创建/启动、inspect、地址选择、连接、发送、响应头、完整正文与多次 attempts，持续缓慢
  回包或 daemon 调用不能延长它；到期主动结束客户端等待，成功响应若越过期限也不累计成功。
  预算耗尽后保持非 ready，重复 prepare 或同代次容器重建都不会重新开始。耗尽的未决 prepare
  意图在 `error_code` 记录 `warmup_deadline_exceeded`，`intent_state` 仍为 `reconciling`、
  `memory_hold` 仍为 `peak`：预算耗尽是一个可观察原因，不是失败终态，也不转 steady 或释放峰值
  预算。该原因随意图持久化，控制器重启后仍保留（重启后的适配器没有内存锚点，观察不到原因，
  但不得用它覆盖已记录的原因）；达到 ready 时清除，实例转为 `stopped`/`absent` 时意图落为
  `failed` / `instance_prepare_failed`，代次变化属于新动作。调用方超时后查询原持久意图，不能
  把超时当作实例失败、已就绪或引擎已经停止。
- **停止与证据**：先优雅停止、等待退出、删除容器，再 inspect 确认不存在，才写出
  `process_or_container_exited` 与 `resources_released_confirmed` 双确认证据；等待超时、删除
  失败或容器仍存活时只报告当前观察，不伪造证据（意图留在未解决或 quarantine）。
- **退出码语义**：停止证据记录 wait 与 inspect 一致的实际退出码，代码不把 0 或 143 作为唯一
  成功条件；容器是否成功服务由网关的执行事实判断，控制器不把退出码当作执行结果。
- **加载预算**：传输预算（等 Pod 报告 Ready 的时间）由模型规模决定，所以由批准模板声明
  `load_budget_seconds`，缺省时退回部署默认值
  `SPEECHNEXUS_CONTROLLER_K8S_POD_READY_TIMEOUT_SECONDS`。降级到退回值是唯一会让「还在正常
  加载」变成报警的路径：实测这台机器上引擎从建 Pod 到 `/health` 200 约 240 秒（两次采样
  3m47s、4m10s），而旧默认 180 秒会把正常的冷加载报成 `warmup_deadline_exceeded`，让人去查
  一个不存在的故障。预算真的被超出时仍然报同一个原因——那条原因要表示「超过预期」，不表示
  「还没好」。
- **显存上限**：批准模板不带显存数字（同一份文件要跑在不同显存的卡上），上限只能由部署声明：
  直接给份额 `SPEECHNEXUS_CONTROLLER_ENGINE_GPU_MEMORY_UTILIZATION`，或给额度
  `..._GPU_MEMORY_MIB` 加卡的总量 `..._GPU_TOTAL_MIB` 由控制器派生（向下取整，不会超过额度）。
  模板要 GPU 而三者都缺时，prepare 在创建任何对象之前被拒绝，`error_code` 为
  `gpu_budget_undeclared`：不追加上限并不等于不限，引擎自己的默认是整卡 92%，在独占时看不出来、
  在共享时直接起不来（#1262）。判定只有 `domain/gpu_budget.py` 一处。
  这种「创建前拒绝」会随观察记下 `nothing_was_created`，head 因此把该代次视为 `voided`：
  下一代的 prepare 不再要求它「带证据停止」——它从来没有过引擎，那个证据永远拿不到。否则一次
  配置性拒绝就会把这台实例永久封死。
- **配置来源**：批准模板来自部署配置文件（`template_config.py`，未知字段拒绝），不是请求。
  `network_name` 可引用批准的自定义 Docker 网络，不能选择 `host`、`container:*` 等网络
  模式；省略时保留 daemon 默认网络行为。网络名本身不证明出站受限，真实内容路径须另外验证
  网络隔离与部署边界；ASR 探针要求实测 `Internal=true` 的 bridge 网络。
- **镜像证明**：就绪的含义是「跑的就是批准的那份字节」，prepare 与周期性观察共用同一个证明点：
  运行中容器报告的镜像摘要必须等于模板的 `image_digest`，否则观察是 quarantined，意图不转 ready。
  这个摘要的口径随运行时而异——docker 驱动比的是镜像 id（config digest），k8s 驱动比的是
  containerd 的 imageID（target digest），同一份字节在两边并不是同一个值；因此模板的该字段属于
  「面向某个运行时的批准」，取值从节点上读，不从构建机抄。这类批准记在
  `deploy/cluster/image-inventory.json`（每行一个「镜像 × 运行时」，含 `digest_kind` 与取值对象），
  由 `deploy/images/verify-image-inventory.py` 在部署期按运行时自己报告的摘要核对：模板抄了构建机的
  docker 口径、或运行时的摘要不是批准的那份，都在部署时点名失败，而不是等到 prepare 变成隔离码
  （[#1273](https://github.com/hrygo/SpeechNexus/issues/1273)）。
- **重新发现**：容器查找包含 node、instance 与 generation 标签；只在当前运行容器的实际
  Memory/MemorySwap 和显式网络配置均匹配模板时报告就绪。旧无限额或漂移容器进入
  quarantine，仍允许按原身份停止、删除并取证，不把重启当作资源保证已生效。
- **上限含义**：cgroup 控制其实际记账的宿主内存；不能据此承诺独立 GPU 显存或 GB10 全部 CUDA
  分配都被隔离，不能据此降低 Scheduler 预留。统一内存、CUDA 空闲、系统可用、加载峰值与
  steady 资格须分别取证，观察值不用于直接扣账。
- **daemon 故障**：daemon 无应答或返回错误状态时，adapter 报
  `runtime_controller_unavailable`（可重试），调用方不会拿到假的准备成功或停止成功；模板与实例
  身份等**领域拒绝**仍原样抛出，不被这条翻译吞掉。

合成容器上的真实 prepare → ready → stop 证据（含为何需要 `Init=true`）见
[B02 容器生命周期探针](../archive/audits/2026-10-24-b02-controller-container-lifecycle-probe.md)。
两个真实 ASR 引擎的有界加载、HTTP 健康、合成语音、回执重建与停止证据见
[B02 真实 ASR 探针](../archive/audits/2026-10-24-b02-real-asr-controller-probe.md)；其静音幻觉与长
非语音慢响应仍未解决，不能宣称实时资格。

**模板配置升级**：旧模板文件缺少 `container_memory_limit_bytes` 时启动即拒绝，不能静默继续
无限额运行。部署方应冻结新模板/配置摘要，给现有模板补齐经过核对的上限；已有 generation
不能靠更改模板宣称上限已生效，须先安全停止后新建。默认的旧 process/TCP readiness 语义
不变；`runtime-control` wire、请求字段、数据库与本地回执格式均不变。

### Kubernetes Pod 预热

`KubernetesNodeRuntime` 使用 Kubernetes API 提供的引擎 Pod 字面 IP。对于 `http_warmup_ok`，
Pod 的 Ready condition 提供端口就绪信号，控制器再从批准模板读出固定正文并核对摘要。
`vllm_api_key_v1` 模板发出预热前还核对实际镜像、引擎启动参数与环境，并使用同一代次派生的凭据。
每次完整 HTTP 200 回包后复读 Pod，只有 UID、引擎容器 ID、地址与批准配置仍匹配才累计成功。
满足规定次数后，原意图进入 `ready`，资格查询可读取与该次观察对应的证据。

首次 prepare 锚定单一截止时间，Pod 创建和读取、预热请求与成功后的身份复读共用剩余预算。
未决意图在同一控制器进程内按原预算继续。进程重启后，对持久意图的观察只读取 Pod 状态，
缺少预算锚时保持 `warming_up`。配置身份漂移进入 `quarantined`，过期保留 peak 并报告
`warmup_deadline_exceeded`。根密钥与固定预热文件的投影见[集群部署手册](../../deploy/cluster/README.md#customvoice-凭据和预热文件)。

### 文件 TTS 同代次活体观测

受管 `tts-batch` 首次成功预热时，SQLite 同时保存原 READY 证据和物理进程身份。
Kubernetes 使用 Pod UID、指定引擎容器 ID 与运行时提供的启动时间。Docker 使用容器 ID
和保留原始精度的 `State.StartedAt`。已有记录继续返回原资格观测，缺少持久身份的记录拒绝活体观测。

`GET /internal/v1/nodes/{node_id}/instance-intents/{intent_id}/continuity-observation` 需要节点组件凭据。
原 prepare 必须仍是本节点当前代次和 fencing token 对应的已就绪事实，且没有待处理的 prepare 或 stop，
已批准模板摘要须与首次观察一致。适配器在同代凭据调用 `GET /v1/models` 前后复核进程身份和实际配置。
只有返回目录包含固定预热正文中的模型才生成新观测时间。连接失败、鉴权失败或进程漂移返回
`503 runtime_controller_unavailable`，本地意图不满足生命周期条件返回 `409 intent_conflict`。

成功响应带 `Cache-Control: no-store`，附带原资格观测、经核验的原生模型名和本次验证时间。物理身份与凭据留在受信内部边界，
原意图及预算记录不随查询写入。该证据覆盖进程与模型目录当时可读；应用侧还需核对网关到引擎的路径、所有权、
fencing 和当前收据，才能以共享协调事务延长准入窗口。

## 3. HTTP 外壳、组件凭据与本地持久意图

`interfaces/http/` 实现私有控制契约和运维端点，进程入口是
`speechnexus-node-controller`（`app.py` 为组合根，`main.py` 用 uvicorn 工厂启动）。

- **路由与节点范围**：路径里的 `node_id` 必须等于本控制器的 `node_id`，否则
  `target_node_mismatch`；路由只把 HTTP 转成应用服务调用，节点范围、幂等、generation / fencing
  与停止证据的规则仍留在领域与应用层。
- **组件凭据**：每个节点一份 bearer 组件凭据（`SPEECHNEXUS_CONTROLLER_COMPONENT_TOKEN`），与
  scheduler、gateway、公共和 admin 凭据分开，使用常量时间比较；缺失或不匹配返回
  `401 component_credential_invalid`。它是组件凭据，不建立用户身份，也不放宽节点范围检查。
- **错误信封**：契约枚举的每个拒绝码都映射到唯一 HTTP 状态，映射表由单元测试断言无遗漏；
  `409` 是节点范围 / 幂等 / generation / fencing / drain 冲突，`422` 是 schema 或批准模板校验
  失败，`404 runtime_intent_not_found` 表示本节点没有该意图，`503
  runtime_controller_unavailable` 表示节点运行时没能完成或核验该动作——此时意图保持未解决，
  绝不报告成已停止。请求体不符合冻结形状时同样返回契约错误信封，而不是框架默认形状。
- **`X-Request-ID`**：校验客户端传入的相关 ID，非法或缺失时生成一个并在响应回显。
- **阻塞边界**：应用服务是同步的（要 inspect 本地 daemon 并等待容器退出），路由把调用放到工作
  线程执行，不阻塞事件循环。
- **本地持久意图**：`infrastructure/sqlite_intent_store.py` 把一个节点的意图事实保存在本地
  SQLite 文件里（WAL、`synchronous=FULL`、短事务、`version` 守卫、显式 schema 版本），控制器
  重启后仍能重放、识别并继续折叠观察。它**不是第二份协调权威**：权威意图、预算与结算仍在
  Scheduler 的数据库里，控制器只通过协议报告事实。本地 schema 2 的升级/回退见
  [停止恢复](node-stop-recovery.md)，不增加共享数据库专有协调逻辑。
- **本地共享编解码**：HTTP 响应与持久记录都由 `domain/payloads.py` 从同一份领域事实投影出来，
  避免出现第二套字段定义；合约校验会同时验证生产投影与冻结响应形状。
- **生命周期头（`getInstanceHead`）**：`GET /internal/v1/nodes/{node_id}/instances/{instance_id}/head`
  回答本节点为该实例派生出的代次事实：`current_generation`、`generation_high_water`、
  `last_fencing_token`、未决的 prepare / stop 意图，以及两份**证词列表**——
  `stopped_generations`（本节点准备好、随后确认已停止的代次，升序）与 `voided_generations`
  （点了 prepare 但从未跑起来的代次，升序；`gpu_budget_undeclared` 这类创建前拒绝记在这里）。
  两份列表分开是因为它们证明的事情不同：前者能当「那一代已经不在服务」的证词，后者说明
  「那一代从来没有引擎」，因此不需要、也永远拿不到停止证据。账本收敛工具
  （`speechnexus-adopt-generation`）只在这些证词上退役一代；两者都空时它拒绝收养，而不是
  假定节点忘了说。头部没有该实例的任何意图时，代次字段答 `null`（不是错误）："没问过这个实例"
  与"读不到意图库"是两件不同的事。节点从不自己改协调账本，头只是它的证词。

真实进程级证据（生产入口进程、一次性真实凭据、真实 daemon、真实持久存储、重启后意图仍在）见
[B02 控制器 HTTP 外壳与持久意图探针](../archive/audits/2026-10-24-b02-controller-http-shell-probe.md)。

## 4. 可执行规则

- **节点范围**：`target_node_id != self.node_id` 直接拒绝（`target_node_mismatch`），不留意图。
- **批准模板**：`approved_template_id` 必须解析到已批准模板，且请求池在该模板允许集合内，
  峰值不超过模板上限，内存架构一致；否则 `unapproved_runtime_template` 或
  `invalid_runtime_request`。
- **幂等**：`(node_id, intent_id)` 为幂等键。完全相同的规范请求返回原记录并标记
  `idempotent_replay = true`，不再调用节点运行时；同键不同请求返回 `intent_conflict`；
  终态意图不会被改写为新请求；新 `intent_id` 本身不授权重新执行，仍须满足原状态、
  generation、fencing 和停止证据等准入条件。
- **generation**：prepare 意图的 generation 必须严格大于该实例已持久化的 high water，
  否则 `stale_instance_generation`；旧 generation 的意图行保留，历史不被改写。
- **fencing**：同一实例的 fencing token 不得下降，下降时返回 `stale_fencing_token` 并带上
  观察到的当前 token。
- **drain 门**：前一 generation 尚未取得验证过的停止时，拒绝建立替代 generation
  （`gateway_drain_incomplete`）；旧准备流程未解决时同样保持未 drain，直到其迟到观察被折叠。
- **peak → steady**：加载与 warmup 期间意图保持 `reconciling` 且报告 peak；只有观察到
  `ready` 才转 `succeeded` 并报告 steady。暂时失败不提前退还峰值。
- **停止证据**：stop 意图只有在同时取得容器退出与资源释放确认时才能转 `succeeded`；
  观察到 `stopped` 却没有证据时进入 `quarantined` 并继续报告原留宿内存，不能凭超时或断连
  冒充停止。
- **迟到观察隔离**：节点本地观察的实例身份、generation、模板与配置摘要必须与原意图完全一致，
  不一致时保留隔离和占用。外部快照只报告诊断名单：未认领而存在、模板/摘要不符、
  本地仍持有却报告消失、或本地已停止/不再持有却报告存在。未决 prepare/stop 仍视作持有；
  本地已验证停止优先于同代次更早的未决 prepare。诊断名单不写入隔离状态，不认领新代次，
  不影响健康的已认领实例。
- **外部快照边界**：`POST reconcile` 只比较调用方报告与本地持久记录。所有状态和
  `stop_evidence` 都是诊断断言；即使包含正确容器 ID、退出码、双确认和时间，也不更新意图、
  检查点、版本、留宿内存或 drain 资格，不触发 prepare/stop/inspect/recover_stop。
  `accepted_at` 使用节点处理时间，`reported_at` 不成为证据时间。
- **快照任期边界**：为兼容保留正整数 `fencing_token` 字段，但它没有诊断以外的权力。
  各资源池 owner 任期独立，不能跨池取最大值后用来拒绝节点意图，也不能通过快照改变原意图
  的 fencing 高位。prepare/stop 的既有原身份与实例准入规则仍生效。协议升级、消费边界与时序
  见[停止恢复与证据来源](node-stop-recovery.md#外部快照与权威证据来源)。
- **reconcile**：同一快照内同一 `(instance_id, instance_generation)` 出现两次即拒绝，
  不采用不确定的“最后一次观察”。

控制器记录的原因码（`RuntimeIntentErrorCode`）与 HTTP 冲突码（`RuntimeControlErrorCode`）
分开：前者写入意图事实，后者是契约冻结的响应枚举。

## 5. 部署接口

控制器进程可以独立运行；已有[独立镜像源码候选](../../deploy/images/node-controller.md)，默认 Compose 不启动控制器。镜像构建证据、节点卷、凭据注入与实际部署资格须分别核对；这里只固定进程需要的接口。

- 入口：`speechnexus-node-controller`（uvicorn 工厂 `speechnexus_node_controller.app:create_app`）。
- 配置（`SPEECHNEXUS_CONTROLLER_*`；缺少组件凭据、批准模板文件或意图存储路径时启动失败）：
  `COMPONENT_TOKEN`、`APPROVED_TEMPLATES_FILE`、`INTENT_STORE_PATH`；`NODE_ID` 在 production 必须显式设置为非默认有效身份，其他环境可使用默认值；另可配置 `HOST`、
  `PORT`（默认 8020）、`DOCKER_SOCKET_PATH`、`DOCKER_REQUEST_TIMEOUT_SECONDS`、
  `STOP_TIMEOUT_SECONDS`、`EXIT_WAIT_SECONDS`、`READINESS_TIMEOUT_SECONDS`、`LOG_LEVEL`。
- 本地观察默认启用：`LOCAL_OBSERVER_ENABLED=true`，`OBSERVATION_INTERVAL_SECONDS=2`
  （大于 0、至多 3600），`OBSERVATION_BATCH_SIZE=50`（1–500）。显式关闭时需要另行运行可信
  节点观察生产者；GET 与同键 POST 不会因此主动检查 daemon。
- 一个节点的进程入口固定一个 uvicorn worker。生命周期动作与观察在本进程串行，观察遇到
  在途动作就跳过并轮转重试，防止重复预热；GET 不获取该动作锁，仍只读本地持久事实。
- 健康检查：`/healthz` 报进程存活，`/readyz` 检查本地容器 daemon 与意图存储，任一不可用即
  `503`；两者遵循 [运维契约](../../contracts/operations.openapi.yaml)。
- 需要挂载：容器 socket（只给控制器进程，业务 API、worker 与工作台不挂载）、批准模板文件、
  意图存储目录。
- 传输安全：组件凭据不替代 TLS；控制面内部仍需 TLS 或等价保护。

### 5.1 节点内观察循环

进程启动后读取自己的 SQLite 回执，按 `intent_id` 升序、有界游标读取
`pending/reconciling/quarantined`，每轮结束后等待配置间隔。到页尾下一轮回到起点；
长期 loading、未知停止或失效模板不会让后续记录永久饥饿。游标只决定检查顺序，不是新租约、
预算或执行权威；重启从起点继续。prepare 不重放动作；stop 恢复已经持久接受的原停止流程。

每项在检查前重新读取，跳过其他节点、已终结的意图或撤销模板；复用 `reconcile_instance`
同一份观察折叠与版本守卫：prepare 调用 inspect，stop 调用 `recover_stop`。重启恢复的
prepare 以持久 `version > 1` 标记 resumed，观察循环本身不重新授予预热预算。
单条运行时失败或陈旧写入保留原持久事实并继续后续项。
完整批次读取失败留待下一轮，日志只记录固定分类和数量，不记录异常正文、路径或凭据。
同一进程的生命周期变更串行；多节点由各自控制器维护，不引入新的全局协调权威。

循环不创建容器或外发业务执行，也不写 A 的权威数据库。stop 可以恢复原固定容器的
stop/wait/delete；[本地停止检查点](node-stop-recovery.md)确保目标在动作前、退出在删除前落盘。
Docker inspect 看到 `absent` 本身不构成停止双证据；没有已提交 exit 时仍隔离并保留预算。
控制器 ready 也不构成资格凭据；A 只有核验固定 binding/拓扑/资格后才可 peak→steady。
TLS＋PG/InnoDB 回归分别验证自动 ready 无资格不得缩减、自动 absent 无停止证明不得退还基线。

关闭进程先发出停止标记，结束当前有界 inspect、停止本批后续项并等待观察线程退出，再关闭
进程拥有的 SQLite 和 Docker 客户端。等待时间受当前 daemon/模板预热请求的配置期限约束，
不能把任务取消误认为线程已停止。终结意图不会在本循环中重新检查；停止中途恢复已有合成容器
真实进程证据，ready 实例持续监控、多控制器接管与真实 ASR 故障资格仍需后续单元。

### 5.2 可信停止事实查询

`getVerifiedInstanceStop` 只读取原 stop 回执与本地 released 检查点，完整请求、容器 ID、
退出码与时间都匹配才返回200；无检查点的旧成功记录不追溯认证，缺失/半证据404，
矛盾或多个合格来源503。查询不操作 daemon、不写记录，原本地循环继续负责 stop 恢复。
网关以固定 TLS 来源消费，完整绑定/代次/同池任期/时间校验后复用原停止事务；
预算仍由 A 原事务归还。详见[可信停止消费](trusted-node-stop.md)与
[CPU进程及双库验证](../archive/audits/2026-10-24-b02-trusted-node-stop-probe.md)。
网关恢复驱动及其边界见[执行网关](execution-gateway.md)；真实引擎故障与部署资格须单独验收。

## 6. 当前未实现与交接

[受控文件 ASR 原生鉴权](controlled-asr-generation.md)补充原生代次 key、容器实际配置核对、
受保护路径预热及网关命令的 I/O 前目标检查。它不授予准入、停止或预算权威；
默认真实工厂、网络隔离和公开业务链仍需各自联验。

- 默认 Compose 是开发预览，未启动 node-controller；节点生命周期由外部操作或独立部署承担，见[Compose 部署面](../operations/compose-minimal.md)。不能从 Compose 存在推断控制器已随栈启动。
- 批准模板清单（`approved_template_id` → 固定镜像摘要、峰值上限）需要 B00 制品摘要与
  部署绑定共同落地，当前只有校验规则、注册表与配置文件加载。
- warmup 门已实现到 adapter 与批准模板：`http_warmup_ok` 声明固定请求、请求体摘要与成功次数，
  未完成时报告 `warming_up` 并保持 peak。真实 0.6B/1.7B 容器已取得
  `loading → warming_up → ready` 序列与首轮/立即重复耗时（0.6B 约 30–32 秒 → 0.4 秒，
  1.7B 约 50 秒 → 2.2 秒），见
  [B02 预热门探针](../archive/audits/2026-10-24-b02-warmup-gate-probe.md)。这些是一次性单并发证据，
  不是稳态 P95、并发资格，也不能单凭该探针证明 A 控制循环中的 peak→steady 预算缩减。
- 已有 Qwen3-ASR 0.6B/1.7B 的真实 GPU `DeviceRequests`、固定容器上限、HTTP ready、合成
  语音、回执重建、warmup 与停止证据。文件 CustomVoice TTS 适配器另有真实探针；
  请求级 abort、GPU/统一内存完整隔离、真实 ASR 进程故障恢复与 A 完整控制循环仍未验证；
  单句合成语音不能替代模型质量/容量资格。
- 真实多实例竞争、跨节点 `intent_id` 复用、控制器不可用时的接管与恢复没有真实证据；进程被
  杀死后的恢复已验证合成容器在 loading 期间重启后自动推进 ready，不等于故障接管已具备。这些属于
  [B02 #29](https://github.com/hrygo/SpeechNexus/issues/29) 的 G1/G2 检查项。
- 本包不写 Scheduler 的预算表；`create_runtime_intent`、`observe_runtime` 的事务侧实现由
  runtime 端口维护者提供，控制器通过协议报告事实。

[架构文档](../architecture/README.md) · [整体技术方案](../architecture/technical-blueprint.md) · [应用事务方案](../architecture/coordination-transactions.md)
