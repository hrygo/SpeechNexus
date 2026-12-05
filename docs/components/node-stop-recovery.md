---
title: "节点停止检查点与进程崩溃恢复"
status: active
version: "0.2.0"
date: 2026-10-24
---

# 节点停止检查点与进程崩溃恢复

控制器删除容器后、保存最终回执前可能崩溃。仅有“容器不存在”无法证明它退出过，旧流程因此会
永久保留未知占用。本单元在节点私有 SQLite 中保留停止检查点，恢复已接受的原 stop，
保留原目标、退出和释放事实。调度预算由共享 PostgreSQL 中的原协调事务管理。

## 契约与所有权

内部 HTTP 仍遵循 [runtime-control](../../contracts/internal/runtime-control.openapi.yaml)，
请求、响应、错误码和同键重放没有新增字段。节点私有格式由
[stop-checkpoint.schema.json](../../node-controller/contracts/stop-checkpoint.schema.json) 定义，
`request` 引用原 HTTP 请求 schema，并额外要求 `action=stop`，不复制身份字段定义。
该格式由节点包维护，正负契约测试进入 CI；不修改 A 的共享生成器、生成产物或预算表。

`StopCheckpointStore` 独立于 `IntentStore`，只提供按原请求读取、保存单调检查点两个端口。
生产 Docker adapter 必须显式注入它；组合根把同一个本地 `SqliteIntentStore` 装配到两种端口。
内存实现仅用于测试，CPU 探针也使用真正的 SQLite。

每个 `intent_id` 只允许一个不可变完整原请求和固定容器 ID：

| 字段 | 语义 |
| --- | --- |
| `format_version` | 私有记录格式，与 SQLite schema 分开。格式 2 用于无 Kubernetes 观察锚点的记录，格式 3 额外记录列表快照版本 |
| `request` | 完整原 stop；身份、预算、fencing 和 deadline 均沿用原协议 |
| `container_id` | Docker 容器 ID 或 Kubernetes Pod UID，固定于原停止请求 |
| `pod_watch_resource_version` | 按名称匹配的 Kubernetes Pod 列表快照版本，随目标持久化 |
| `deletion_requested_at` | Kubernetes 接受带原 Pod UID 前置条件的删除请求的时间 |
| `exit_code`、`exited_at` | 原容器的退出码与确认时刻。API 已确认删除但未观测到容器状态时，退出码为空 |
| `released_at` | 已提交退出事实且确认删除后才可存在，生成稳定 `verified_at` |

记录拒绝未知字段、重复 JSON 字段、错误版本、无时区时间、布尔退出码和缺半边的证明。
相同身份重复写保留第一次确认时间；不同请求、目标或退出码不能覆盖原事实。

## Docker 执行顺序与恢复

| 持久阶段 | 已有事实 | 下一步 |
| --- | --- | --- |
| `targeted` | 原 stop 已持久接受，目标已核对并固定 | 停止同一容器、wait，并重新 inspect 核对退出码 |
| `exited` | 退出事实已经同步提交 | 删除原容器，再确认其缺失，且该 generation 没有替代容器 |
| `released` | 退出、删除确认均已同步提交 | 以原 `released_at` 生成证明，CAS 更新最终意图回执 |

阶段由字段推导，不另存一份可漂移的枚举。每个检查点是独立短事务；stop、wait、
inspect、delete 均在事务外。首次必须先写 target；不能跳过已提交 exit 直接写 release。
提交失败会尝试回滚，调用方拿不到成功检查点，也不能进入下一步破坏性操作。

节点循环区分 prepare 与 stop：prepare 继续 inspect；stop 调用 `recover_stop`，恢复已经
持久接受的原请求。它可能重试固定目标的 Docker stop/wait/delete，不创建新 stop、不重放
prepare、不外发业务执行。GET 和同键 POST 仍只读持久回执，不驱动容器动作。

- 停止前崩溃：有 target 时只操作原容器；首次认领未完成而容器仍在时，先核对并持久固定目标。
- 退出后、写 exit 前崩溃：容器未删除，重新 wait/inspect 取证，再提交 exit。
- exit 后、删除前崩溃：读取原退出事实，确认容器未被重新启动，再继续删除。
- 删除后、写 release 前崩溃：必须已有持久 exit，再确认原容器及该 generation 缺失，补 release。
- release 后、最终回执前崩溃：复用原证明时间；回执 CAS 失败保留竞争者状态，下轮重新读取。

没有持久 exit 而容器消失时仍无证明。同 generation 换容器、固定容器重新运行、退出码或身份
矛盾时不能删除替代目标或生成成功证明。另一 generation 的容器不能被原 stop 误停。
撤销模板、节点不符、存储或 daemon 不可用继续保持未决/隔离；TTL、取消和丢响应均不是释放证据。
本地历史中的 deadline 已过不等于一个已接受 stop 被撤销，也不能替代物理证明。

## Kubernetes 执行顺序与恢复

控制器通过按名称过滤的列表取得 Pod 与快照版本，核对实例、代次、模板及所在节点，再写入原 UID
与快照版本。API 接受带该 UID 的删除请求后进入 `deletion_requested`。控制器通过轮询捕获退出码，
也可在 Pod 消失且退出码未记录时，从持久化的版本重读该 UID 的 `DELETED` 事件。
轮询中的终态、删除事件中的终态及最终 API 缺失均作用于原目标。

事件历史过期或缺少容器终止状态时，原停止记录保留空退出码。Gateway 的 `verified-stop` 查询
要求原停止请求与本地 released 检查点一致，并同时具备容器退出码和资源释放确认。

## 外部快照与权威证据来源

`POST /internal/v1/nodes/{node_id}/reconcile` 只接收诊断输入。组件凭据证明调用资格，
不能证明调用方亲眼确认过本节点的物理退出或释放。应用层不把 `ReportedInstanceFact`
转换为 `InstanceObservation`，也不通过这个端点调用 runtime 或写 store。
可信事实只经原授权意图的 prepare/stop、本地 inspect 和 `recover_stop` 写入，再由
GET 原意图供 A 消费；readiness 资格与最终预算释放仍由 A 自己的事务核验。

| 输入 / 事件 | 允许结果 | 禁止结果 |
| --- | --- | --- |
| 加载期间上报 ready、absent 或 stopped | 比较本地身份和存在状态、返回诊断名单 | prepare 成功/失败、缩减占用、允许替代代次 |
| 未决/隔离 stop 收到双确认、正确容器 ID 和退出码 | 保留原意图及检查点，报告消失矛盾 | stop 成功、清除隔离、补 release 或归还预算 |
| 未认领/迟到代次、模板/摘要不符、已停止却报告存在 | 返回去重的 `quarantined_instance_ids` | 持久隔离当前代次、自动认领、停止替代实例 |
| 任意大小的合法快照 token、过去或未来 reported_at | token 仅兼容保留，accepted_at 取节点当前时间 | 抬高 fencing 高位、跨资源池裁决任期、采用调用方证据时间 |
| GET、精确同键 POST、重复诊断、同库重启 | 返回原持久事实 | 通过读或重放制造新证明 |
| 节点恢复原 stop，补齐已持久 exit 与实际释放 | 单调写检查点及原回执，供消费者重新查询 | 修改另一代次、重复释放预算 |

诊断名单只是响应中的差异提示，不是已经持久生效的 quarantine。空名单同样不授予
就绪、停止、代次替换或预算释放资格。请求仍按原 schema 验证：其他节点为
`409 target_node_mismatch`，重复 generation 或形状错误为 `422 invalid_runtime_request`，
缺少组件凭据为 `401 component_credential_invalid`；没有为诊断添加新错误码或端点。

生产/消费范围已核对：B 的 HTTP 路由生产诊断响应，HTTP 进程探针和控制器测试消费该响应；
A 的 `HttpRuntimeController` 仅 submit 原意图、GET 原身份，交付 worker 复用这个客户端。
仓库内未找到将 reconcile 响应作为预算事实的生产客户端；生成 TS/Python 形状仍需遵守上述
语义。结构索引覆盖核对后另外搜索了路由字面量，不能由缺少图调用边单独断言无消费者。

此次收窄保留 URL、operationId、字段、必填性和错误信封，仅改运行语义与契约说明；
生成工具未改，说明及源摘要经原生成命令更新。老诊断调用方可保持原 wire，但依赖外部快照
推进状态的外部部署必须改为查询原意图并等待节点本地观察。应先升级全部可接收控制请求的
节点进程，再开放入口，不能在新旧控制器混合服务时宣称来源边界已修复。没有数据库迁移；
回退到仍会采信快照的旧程序会重新暴露该旁路，回退期间应关闭外部 reconcile 入口，
保留原意图与停止检查点。收窄不能追溯证明旧版已经记录的外部事实，历史可疑占用需另行核验。

## 存储升级与回退

SQLite schema 从 1 原子升级到 2，新增 `runtime_stop_checkpoints(intent_id, record)`；
原意图 JSON、版本、终态与 HTTP 形状保持不变。外键绑定原意图，保存时再次核对完整原请求。
未知 schema 拒绝启动，升级失败回滚。旧控制器只支持 schema 1，会拒绝 schema 2，
不能通过改版本号、清空回执或删除检查点强行回退。

升级前在控制器停机后保存一致本地快照。回退代码时使用匹配快照和版本，或继续使用能够读取
schema 2 的代码；旧快照只包含保存时点的事实，恢复前必须核对其后产生的意图和检查点，
不能用旧副本覆盖尚未可靠保留的后续证据。回退不能伪造已经丢失的证明，未知占用仍由 A 保留。
本地格式与 A 的共享数据库迁移分开，没有引入数据库专有协调能力。
当前控制器读取私有记录格式 1、2 和 3。存在格式 3 记录的数据库需要能够解析该格式的控制器。

## 验证与当前范围

- 机器契约正负例覆盖三个阶段、闭合原请求、版本、时间与部分证明。
- 真正 SQLite 覆盖重开、两个连接、阶段不可跳越、身份/退出事实不可覆盖、提交失败与 v1 升级。
- 原生应用与 Docker adapter 在 fake daemon 上覆盖五个崩溃点、存储失败、CAS 竞争、
  无 exit 的消失、替代 generation、同 generation 替代容器及固定容器被重启。
- 原生 app/SQLite/TLS 与 PG/InnoDB 验证：只有 exit 时占用不退，重启恢复双证据后由 A 事务归还。
  daemon/资格为合成事实，不证明真实 GPU 已停止或模型资格。
- [真实 CPU 进程探针](../archive/audits/2026-10-24-b02-stop-recovery-probe.md)使用生产入口、真实 daemon、
  SQLite 和 SIGKILL；故障闸只在探针子进程包装原方法，生产没有故障开关。
- [外部快照来源验证](../archive/audits/2026-10-24-b02-reconcile-proof-source.md)覆盖伪造就绪/停止证明、
  只读回执及双库占用保持，节点本地恢复仍可产生可信双证据。

上述测试和探针各自只证明其记录的环境、版本和范围；源码中的测试定义不代表当前环境已通过。

节点的[可信停止查询与网关来源](trusted-node-stop.md)已接入现有恢复扫描端口：
原 stop 回执与本地 released 检查点一致后才出具证明，没有检查点的旧成功回执不追溯认证。
网关复用原停止事务关闭每条执行，预算仍由 A 的原事务独立归还。

网关已有可配置的周期恢复 worker；启用要求恢复配置与独立节点凭据。仍待真实 ASR/TTS 的同类故障资格、ready 实例持续监控、
完整执行/lease/预算联合闭环和物理多主机。外部快照仅诊断的来源边界已收窄，
不表示已经取得真实引擎或物理多主机资格。
