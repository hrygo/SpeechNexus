# 引擎可达性：直连 Pod IP 还是 Service，以及「不可达」怎么被看见

2026-12-01 的故障演练把一个设计问题摆上了桌面：执行面（算力网关）到引擎的那一跳，
应该继续直连引擎 Pod 的 IP，还是必须经过稳定的 Service/shim？本文把选项、代价与影响摆出来，
给出推荐；**不改运行态**，也不预设结论。实施项见 #1344。

## 1. 现状：声明的是 Service 链，实际渲染的是回环地址

仓库里声明的是「没有任何一跳依赖 Pod IP」（`deploy/cluster/README.md`「引擎地址链」）：

```text
算力面网关（host 网络）──> ENGINE_ADDRESS=<引擎 Service ClusterIP>:18190
                              └──> Service engine-asr-1 ──> 当前代次 Pod
应用面就绪续租/小时报（集群内 Pod）──> http://engine-asr-1:18190/health
```

集群上渲染出来的事实与这条链一致（2026-12-01 实测；跳板删除后于 2026-12-02 复核）：

| 事实 | 值 |
| --- | --- |
| 网关读取的受控端点文件 `address`/`port` | `10.43.25.107` / `18190`（= `engine-asr-1` 的 ClusterIP） |
| 宿主 `127.0.0.1:18190` 的监听者 | **没有**（端口转发跳板 `engine-shim` 已删除） |
| `engine-asr-1` 的端点 | 当前代次的引擎 Pod，`10.42.0.x:18190` |

端点文件同时携带 `target`：`host_node_id`、`gateway_id`、`pool_id`、`instance_id`、
`instance_generation`、`binding_revision_id`。网关启动时校验它与自己所在的节点/网关一致，
否则拒绝启动（`execution-gateway/.../file_asr_runtime.py`）。也就是说这一份「地址」不只是
「往哪拨」，它同时是**这次执行落在哪个代次上的证据**。

## 2. 演练暴露的两个事实

1. **执行窗口只有 1–2 秒**。2 s 音频端到端约 2 s；110 s 音频（3.52 MB，VAD 切段后一次调用）
   同样是「提交后 2 s 内 succeeded」。人手注入（stop/delete 之后才观察）落在窗口之外，
   所以「执行中被打断」这类注入在当前拓扑上不是「没有注入点」，而是**注入晚于执行结束**。
2. **无语音的音频根本不碰引擎**。合成正弦音被 Silero VAD 判成无语音，执行产生空转写、
   不发出引擎调用（引擎日志里没有任何 `/v1/*` POST）。因此拿合成音做的「引擎故障」演练，
   实际演练对象是「派发与结算」，不是引擎。

两条合起来说明：**引擎不可达这件事今天既难以注入，也难以观测**——因为默认演练输入与
默认执行窗口都不经过它。

## 3. 选项

### A. 保持直连 Pod IP，另给一个可用的隔离手段

代价与影响：

| 手段 | 现状 | 代价 |
| --- | --- | --- |
| NetworkPolicy 拒绝引擎入站 | **不生效**：在 `speechnexus` 建了 deny-all-ingress 策略后，pod→pod 的 `/health` 仍 200 | 0 改写，但需要先让策略真的被执行（kube-router netpol 未生效，属集群配置项） |
| 宿主 `iptables` 丢包到 Pod IP | 可逆（`-I`/`-D`），但只能从宿主 netns 生效 | 要写进 runbook 并保证回滚；多节点各写一份 |
| 网关侧「引擎地址覆盖」开关 | 需要新配置项与启动校验分支 | 把「演练开关」带进生产二进制，需默认关、启动即红、审计 |
| 停 shim / 删 Service | 可逆，但**只对经过那两跳的调用有效** | 若某一跳被旁路（历史出现过），演练会假绿 |

结论：A 的麻烦不在「有没有办法造」，而在「造了以后凭什么相信它生效」。如果没有一个
**观测**确认这次执行真的走了引擎，A 的任何注入都可能像这次演练一样打空。

### B. 让 shim/Service 真正成为唯一路径

改动面：

| 项 | 内容 | 影响 |
| --- | --- | --- |
| 网关端点 | 端点文件 `address` 从 `127.0.0.1` 改为 `engine-asr-1`（或直接把 ClusterIP 写进 `ENGINE_ADDRESS` 并由 shim 保持语义） | 网关多一跳 DNS/Service 解析；同一进程已按文件加载，改动集中在渲染器与校验 |
| shim 语义 | 变成唯一出口，或直接删除（宿主 netns 直接拨 ClusterIP） | 删掉一个「看起来在路径上、实际可能被旁路」的组件，减少一次假绿 |
| 延迟 | 集群内 ClusterIP 一跳约 0.1–0.3 ms；相对 1–2 s 的执行时间可忽略 | 可忽略，但不能拿「可忽略」当实测：需要一次带缓冲的延迟采样 |
| 单机/多机一致性 | 每实例一个 Service（现有 `engine-asr-1` 命名法已支持） | 多节点时每节点各自的 gateway 按自己的实例 Service 拨号，渲染器已按实例渲染，扩展面小 |
| 代次证据 | `target` 已含 `instance_generation`，经 Service 后仍是同一份证据 | 不损失 fencing：证据来自文件而非地址 |

结论：B 把「声明」和「实际」对齐，代价主要是一次渲染器 + 启动校验的改动，外加一次延迟采样。
它是唯一能让「不可达 = 真的不可达」的选项。

### C. 保留直连，但把「引擎可达性」做成显式可观测事实

内容（不改拨号地址）：

1. 网关持有端点后做一次**周期性健康探针**（`GET /health`，带 target 身份），把
   `{instance_id, generation, reachable, last_error, observed_at}` 作为自身 `/readyz` 的一部分暴露；
2. 引擎调用失败时按**具名原因**拒绝并记录（`engine_unreachable` + target 身份），不落成笼统的
   `asr_transport_unknown`；
3. 集群体检器把这条事实纳入 `runtime_check`（例如 `engine_reachability`），与既有六项同级；
4. 演练输入换成真实语音（VAD 能切出段），并至少一次验证「引擎日志里出现这次调用的 POST」。

代价：约一次网关探针 + 一次体检器条目 + 一条命名错误码；不改变执行路径，不改变延迟，
不改变 fencing。收益：即使「不可达」不可注入，也能被**看见**，并且「注入是否生效」有了判据。

## 4. 决定（2026-12-01）

**C 已落地，B 已按 A→(c) 收口并完成删除：网关经 ClusterIP 直拨引擎 Service，端口转发跳板已不存在。**

- **D1 = ClusterIP**。网关跑在宿主网络，宿主与宿主网络容器都没有集群 DNS（`engine-asr-1`
  解析失败、`<ClusterIP>:18190/health` 200），所以「写 Service 名」不可实施；ClusterIP 换代由
  渲染器承担（唯一生成点 + `--check` 漂移红）。若网关将来移入 Pod 网络，D1 应改回 Service 名。
- **D2 = 已删除**（2026-12-02）。跳板先收窄到「只做单跳转发、不在路径上」，停掉它整条链仍绿之后
  才删除：`deploy/cluster/compute/engine-port-shim.py`、compose 服务、`render-gateway-endpoint.py`
  的 `--mode shim`、就绪单元里指向宿主回环的引擎健康地址、bridge 的 18190 转发一并移除；
  `--mode shim` 现在以退出码 2 拒绝并说明跳板已删。删除后 `check-engine-path.py` 三段验收、
  真实转写、体检器自跑与网关重启全部复验通过。
- **判据不是文档而是可执行检查**：`GET /engine-reachability`（网关自报，含 address 与代次）、
  体检器 `engine_reachability` 条目、`scripts/dev-env/check-engine-path.py`（三段演练）、
  `scripts/dev-env/check-engine-service.py`（Service 实际选中的代次 == 账本代次）、
  `deploy/cluster/render-gateway-endpoint.py --check`（地址漂移）。

A 仍然是过渡期的演练手段（停 shim / 改 selector + 观测），但它不再是维持「经过 Service」的手段：
这条事实现在由渲染产物与启动校验保证。

## 5. 已完成的入口

1. 演练输入：真实语音样本在 `scripts/dev-env/acceptance-audio/`；runbook 写明「没有引擎 POST 的
   演练不算引擎演练」（合成正弦音会被 VAD 判成无语音，见
   [运行手册 §四](../operations/runtime-health.md)）。
2. C：网关探针、`engine_unreachable` 具名拒绝、体检器条目与注入即红的契约用例（`#1351` / `#1355`）。
3. B：端点地址来自渲染产物且越界拒绝启动、C 的事实接成回归证据、Service 代次可判、
   hop 延迟采样（跳板那一跳与直拨差 0.67 ms）、回退演练、文档同批（`#1359` 及其后续片），
   以及跳板的最终删除（`--mode shim` 拒绝、就绪地址统一为 Service 名、bridge 不再转发 18190）。
