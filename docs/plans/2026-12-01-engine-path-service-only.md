# 让 Service/shim 成为引擎唯一路径：实施计划

状态：**已完成**（2026-12-01 收口）。四个决策点 D1–D4 按建议批准，步骤 1–7 全部落地并在
**一条运行路径**上验收：`speechnexus-python:5a92a6d8-r1` 发布后，网关直拨 `engine-asr-1` 的
ClusterIP，shim 停掉仍绿，`check-engine-path.py` 三段、真实转写（非空文本）与体检器自跑三件全过。
前置与背景见[引擎可达性选项](../architecture/engine-reachability-options.md) 与
[#1344](https://github.com/hrygo/SpeechNexus/issues/1344)；C 步已在 `#1351` 落地，B 步的实施
记录见 `#1359`，发布与验收记录见
[运行手册](../operations/runtime-health.md#发布记录2026-12-01speechnexus-python5a92a6d8-r1)。

**收尾（2026-12-02）**：D2 的最后一步已执行——跳板删除。`engine-port-shim.py` 与其 compose 服务、
`--mode shim`、就绪单元指向宿主回环的引擎健康地址、bridge 的 18190 转发一并移除，`--mode shim`
改为退出码 2 明确拒绝。本文其余部分是当时的计划与决策记录，保留原时点事实；当前形态见
[引擎可达性选项](../architecture/engine-reachability-options.md) §4 与
[集群部署手册](../../deploy/cluster/README.md#引擎地址链)。

## 一、要解决的问题

今天的声明与运行态有一处结构性含糊：

- 声明（`deploy/cluster/README.md`「引擎地址链」）：网关 → `engine-shim`（host 网络）→
  `engine-asr-1` Service ClusterIP → 当前代次 Pod；
- 运行态：网关读到的受控端点文件写着 `address=127.0.0.1, port=18190`，宿主该端口由 shim 转发。

也就是说「经过 Service」这件事只由**一次人工部署动作**（起 shim 并把它填进
`SPEECHNEXUS_ENGINE_SHIM_TARGET`）维持，代码与清单里没有任何一处保证它。谁把 shim 停掉、谁把
端点文件改成 Pod IP，声明就与运行态分叉，而且**分叉不会立刻显形**——这正是 2026-11-30 那次
演练把「注入无效」误读成「路径被旁路」的原因（更正见
[五类故障演练](../validation/2026-12-01-cluster-fault-drills.md) §2.2）。

目标：让「引擎可达性只经过 Service」成为**由渲染与启动校验保证的事实**，而不是部署纪律。

## 二、决策点（已拍定 2026-12-01）

四个决策点按下列「建议」列全部确认，实施时不再改动方向；改变方向需要重新提交评审。

| # | 决策 | 选项 | 建议 |
| --- | --- | --- | --- |
| D1 | 网关端点文件里的 `address` 取什么 | (a) 保留 `127.0.0.1` + 强制 shim；(b) 直接写 `engine-asr-1`（Service 名）；(c) 写 ClusterIP | **定案 (c)**（2026-12-01 改判，见下）：网关在宿主网络，宿主与宿主网络容器都没有集群 DNS——`getent hosts engine-asr-1` 与容器内解析同一失败，而 `http://<ClusterIP>:18190/health` 返回 200。(b) 需要给宿主侧新增解析（CoreDNS 上游 / hostAliases / stub）来解决渲染器已能解决的问题，且 hostNetwork 下改 `/etc/hosts` 是动宿主共享文件。ClusterIP 换代由渲染器负责：唯一生成点 + `render-gateway-endpoint.py --check` 报漂移 |
| D2 | shim 的去留 | (a) 保留且强制；(b) 简化成纯转发、去掉额外语义；(c) 删除，网关直拨 Service | 建议 **先 (a) 到 (b)**，(c) 单独一片：删除要先把「集群 DNS 对 host 网络容器可用」验证清楚 |
| D3 | 每实例 Service 的命名 | 现有 `engine-asr-1`；多实例时 `engine-<pool>-<n>` | 沿用现有命名，渲染器已按实例渲染 |
| D4 | 校验发生在哪 | (a) 网关启动即校验「端点解析到 Service」；(b) 部署脚本校验；(c) 两者 | **(a) + (b)**：启动校验给出拒绝，脚本校验在 apply 前拦住 |

## 三、步骤

共 **7 步**，每步一个可独立评审的 PR；预计 **5–7 人日**（含一次集群演练与一次回退演练）。

### 步骤 1｜端点文件的地址来源（0.5–1 人日）

- 渲染器把 `controlled_endpoint_file` 的 `address` 从「宿主回环」改成可配置项，默认取
  `render-config.py` 里已有的引擎地址常量（`ENGINE_SERVICE_HEALTH_URL` 的 host 部分），不再
  手写。
- 网关加载端点时校验：`address` 必须属于「部署允许的引擎地址集合」（`SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES`，
  未声明时只允许回环），否则拒绝启动并点名值与允许集合；越界的出口写在拒绝消息里，不依赖该服务。
- 判据：把端点文件改成任意 Pod IP → 网关启动失败并打印该值与允许集合；恢复即启动。

### 步骤 2｜shim 语义收窄（0.5 人日）

- shim 只做 `监听 127.0.0.1:18190 → 转发 ${ENGINE_ADDRESS}`，去掉任何「地址改写/重试」类逻辑。
- 端口与目标都从同一份渲染产物取；容器启动时打印一次目标，便于与网关事实对照。
- 判据：目标改成死端口 → 步骤 3 的探针必须报不可达（这就是 C 的判据在 B 上的复用）。

### 步骤 3｜把 C 的事实接成回归证据（0.5 人日）

- 网关 `engine_reachability` 事实（`#1351`）在部署后必须为 `ok`；体检器同一条目必须为 `ok`。
- 判据：`docker stop shim` → 网关事实一个周期内变 `reachable=false`、体检器
  `engine_reachability` 变 `problem`、`/readyz` **仍为 200**；`docker start shim` → 一个周期内回绿。
  `/readyz` 保持 200 是 C 的决定（见 §四之一）：就绪讲控制面，引擎可达性是能力红灯，
  引擎容器重启期间 abort/恢复仍须可用。本步骤初稿曾把「`/readyz` 非 200」写成判据，
  与 C 的决定冲突，以 C 为准。
  这一条是 B 的**验收器**，不再需要人手判断「注入有没有生效」。

### 步骤 4｜每实例 Service 的显式化（1 人日）

- 引擎代次与 Service 名的对应写进渲染产物（实例 → Service → 端点），并在 `runtime_check` 的
  `generation_agreement` 侧补一条「Service 的 `selected` 代次 == 账本代次」的事实读取。
- 判据：把 Service selector 指向旧代次 Pod → 该事实变 `problem`（今天这种情况只会表现为「执行
  结果来自旧代次」而没有任何报错）。
- 实施（2026-12-01）：`scripts/dev-env/check-engine-service.py` 读三件事——端点文件的
  `target.instance_generation`（由 `render-endpoint.py` 从 `runtime_instance_heads` 写入，即账本事实）、
  Service 实际选中的 EndpointSlice 目标名（`<prefix>-<generation>`）、以及网关配置的地址
  （`--mode direct` 时要求它等于 Service 的 ClusterIP）。`runtime_check` 侧的 `generation_agreement`
  仍只比较账本与节点上报的代次；Service 选择事实需要 `kubectl`，而体检容器镜像里没有它（与
  `host_facts` 同一条限制），所以这条事实落在宿主侧检查器，由 runbook 在重建后调用。
- 实测：selector 指向不存在的实例 → 20 s 内 `engine_reachability` 变 `reachable=false`
  （`consecutive_failures=2`）、检查器报「the Service selects no Pods」并退出 1；把端点文件的代次
  改成 10 → 检查器点名「selects generation 11 … current generation is 10」；还原后两者同时回绿。

### 步骤 5｜延迟采样口径（0.5–1 人日）

- 采样方式：同一段 7.33 s 验收音频（`scripts/dev-env/acceptance-audio/`），分别经
  「shim 一跳」与「直拨 Service」各取 30 次端到端执行耗时，报中位数与 p95；同时在网关侧记录
  `engine_reachability.probe` 的 RTT。
- 口径：只比较**同一引擎代次、同一音频、同一执行路径**下的差异；集群内一跳的期望影响是
  亚毫秒级，若实测超过 10 ms 必须解释（含 shim 的用户态转发开销）。
- 判据：采样脚本落 `scripts/dev-env/`，一条命令产出两个分布。
- 实施（2026-12-01）：`scripts/dev-env/measure-engine-hop.py` 对每个 hop 取 N 次独立连接的
  `GET /health`（独立连接是最贵的诚实口径：keep-alive 会把建连时间藏掉），报中位数/p95/min/max
  与中位数差，并打印网关视角的 `address`（避免在网关指向别处时量出无意义的数）。实测 30 次：
  shim 一跳中位数 1.98 ms、直拨 ClusterIP 1.31 ms，差 **0.67 ms**，远低于 10 ms 阈值。
  口径说明：这里量的是 **hop**，不是整笔执行；staging/解码/引擎计算两条路径相同，所以 hop 差就是
  shim 的贡献。端到端执行耗时另需提交客户端，本步骤不引入。

### 步骤 6｜回退方式（0.5 人日）

- 每次 apply 前留渲染产物快照（`*.rendered.yaml` 与其 SHA），回退 = 重新 apply 上一份快照 +
  重启网关与 shim（两者都可单独重启，不动引擎 Pod）。
- 演练一次：改地址 → 观察红 → 回退 → 观察绿，记录耗时。

### 步骤 7｜声明与事实同批更新（0.5 人日）

- `deploy/cluster/README.md`「引擎地址链」、`docs/operations/runtime-health.md` 的体检条目说明、
  `docs/architecture/engine-reachability-options.md` 的「推荐」段一起更新，避免文档留在 A 方案。
- 判据：`check-doc-refs.py` 通过，且文档里不再出现「网关直连 Pod IP」的旧说法。

## 四、为什么这个顺序

1. **先让地址来源可校验**（步骤 1–2），否则后面每一步都在一个「地址可以被人随手改」的地基上做。
2. **先接回归证据**（步骤 3），这样后面任何一步做错都当场变红，而不是等到下次演练。
3. **代次与 Service 的对应**（步骤 4）是唯一能防「执行落在旧代次上」的判据，它比延迟修复更值钱。
4. 延迟（步骤 5）与回退（步骤 6）是发布纪律成本，放最后，避免它们挡住结构改动。
5. 文档（步骤 7）必须同批，否则下一个人会照着旧文档把地址改回去。

## 四之一、B 完成的硬条件（2026-12-01 追加）

B 的验收器是 C 的事实，所以完成判定加一条：**C 的 `engine_reachability` 必须能从「直拨 Service」
路径上取到事实**。具体地——把 shim 摘出链路后（D2 的删除态或临时旁路），网关按 D1 的 ClusterIP
探到 `/health`，`GET /engine-reachability` 返回 `observed/reachable=true`（`address` 为 ClusterIP），
体检器的同名条目同为 `ok`；只证明「经 shim 时能探测」不算 B 完成，那样 B 等于没验收。

## 五、风险与不做的事

- **D1 取 ClusterIP 的取舍（2026-12-01 定案）**：网关跑在宿主网络，宿主与宿主网络容器都没有集群 DNS
  （`getent hosts engine-asr-1` 失败、容器内同失败），所以 (b)「写 Service 名」在当前拓扑上不可实施；
  ClusterIP 一跳实测可达（`/health` 200）。代价只有一个：`svc/engine-asr-*` 重建会换 ClusterIP，
  因此重建后必须重跑渲染 + `--check` + 重启网关，流程写在
  [deploy/cluster/README.md](../../deploy/cluster/README.md)「引擎地址链」。
  **若网关将来移入集群内（Pod 网络），D1 应改回 Service 名**：(b) 的 DNS 前提那时自动成立，
  它的成本也随之消失。这不是对 (b) 的永久否决。
- **不删除 shim 就宣布 B 完成**：删除 `shim` 仍需一次「摘掉直拨」的完整演练（硬条件见 §四之一）；
  若届时仍不能直拨，保留 shim 并把目标写成渲染出的地址，同样满足「唯一路径」。
- **不改引擎 Pod 的生命周期**：全程不重启引擎（bare Pod，`restartPolicy: Never`）。
- **不动 NetworkPolicy 作为主手段**：它在 `speechnexus` 命名空间当前不生效（实测 deny-all 后
  pod→pod `/health` 仍 200），B 的判据不依赖它。
- **不做跨节点方案**：本计划只覆盖单节点 MegaCube；多节点时每个节点的网关按自己的实例 Service
  取地址（渲染器已按实例渲染）。
- **不引入新的持久化**：Service↔代次的对应可以从现有账本与渲染产物派生，不需要新表。

## 六、验收清单（B 完成时逐条）——已全部成立

1. ✅ 端点文件地址只由渲染器写；手改一处 → `--check` 退出 1 并点名文件值与声明值（`tests/ci/test_render_gateway_endpoint.py`；现场：端口改 18191 → `port is 18191, declared 18190`）。
2. ✅ 越界地址让网关**拒绝启动并点名该值与允许集合**，不是悄悄换路径（`tests/unit/gateway/test_engine_allowed_addresses.py`）。
3. ✅ shim 只做单跳转发，不解析名字、不改写、不重试（`parse_target` 与「shim 不说协议」两条用例）。
4. ✅ 同一套事实在 **shim 形态与直拨形态**都能取到：`--mode shim` 与 `--mode direct` 各自绿，切换形态不换判据。
5. ✅ `check-engine-path.py` 三段在直拨形态实跑：`10.43.25.107:18190` up → down 4.1 s（`/readyz=200`）→ back 10.1 s。
6. ✅ Service 实际选中的代次 == 账本代次；selector 指向不存在实例 → 20 s 内变红并点名（`check-engine-service.py`）。
7. ✅ 把渲染出的 ClusterIP 改一个字节（`.107` → `.108`）→ `--check` 红、退出 1；另有守卫证明端点地址只有渲染器一个写者。
8. ✅ `svc/engine-asr-*` 重建后的流程写进 runbook 并实测过（重渲染 → `--check` → 重跑 `config-init` → 重启网关 → `GET /engine-reachability` 核对 `address`）。
9. ✅ 回退演练：快照 SHA 留底 → 改死端口 1.1 s 变红 → 从快照回退 1.1 s 回绿、文件逐字节一致。
10. ✅ 硬条件（§四之一）：**发布后**在直拨形态下取到事实——`{"address":"10.43.25.107","reachable":true}`，停掉 shim 仍绿，真实转写返回非空文本。

## 七、剩下一件不在本计划内

shim 的**删除**。它现在保留、不在路径上；删除要等一次「删掉之后回退演练仍能走完」的确认，
届时 `deploy/cluster/compute/compose.yaml` 的 `engine-shim` 服务与
`SPEECHNEXUS_ENGINE_SHIM_*` 两个键一起退场，`render-gateway-endpoint.py` 的 `--mode shim` 保留为
历史口径或同批删除。
