# 运行态体检（runtime_check）

CronJob `runtime-check` 在 `speechnexus` 命名空间每 7 分钟跑一次 `speechnexus-runtime-check`，
把平台的六个问题各问一遍，打一行 JSON，`problems` 非空即非零退出——失败的 Job 就是告警
（`failedJobsHistoryLimit: 3`，成功的留 2 条）。

体检器不判断业务对错，只**调用**已有判据（[判据纪律](../prd.md)）：同一条规则只有一个定义点。
它存在的理由不是多一层监控，而是把散落在准入、清收、取消账本、代次账本里的结论变成同一条
时间线上的信号；再写一份判据只会造出第三个能互相矛盾的权威。

## 一、看告警

```bash
kubectl -n speechnexus get cronjob runtime-check
kubectl -n speechnexus get jobs --sort-by=.metadata.creationTimestamp | grep runtime-check | tail -5
kubectl -n speechnexus logs job/<最近的失败 job> --tail=-1
```

唯一一行输出：

```json
{"event":"runtime_check","schema":1,"problems":[],
 "checks":[{"check":"quarantine","status":"ok","problems":[],"facts":{…}}, …]}
```

四种结论，两种「没有给结论」要分清：

| `status` | 含义 | 退出码 |
| --- | --- | --- |
| `ok` | 判据跑过且干净 | |
| `problem` | 判据跑过且点名了对象，`problems` 里有修复命令 | `1` |
| `not_configured` | 这套部署**没有接**那条身份（例：没配 `SPEECHNEXUS_READINESS_CANCELLATION_DSN`）。是覆盖缺口，不是故障 | `0` |
| `unavailable` | 身份接了但读不到（权限、连不上、列不存在）。**没有给结论**，先修依赖 | `3` |
| `host_only` | 事实只在操作宿主上，这一跑看不到（见三） | `0` |

`not_configured` 与 `unavailable` 分开是有原因的：把「这套部署根本没接取消债务读身份」报成
`unavailable`，CronJob 会每 7 分钟红一次、永远红——恒红的哨兵教人忽略告警，比诚实地说「未覆盖」
更坏。反之，接了却读不到（权限/连接）必须红，那才是要人起来的信号。

- `exit 4`：用法错误。

## 二、七项结论与各自的判据

| 检查 | 它回答什么 | 判据来自（唯一实现） |
| --- | --- | --- |
| `quarantine` | 有没有槽位被「结果未知」的提交占着 | `quarantined_leases` / `quarantined_attempt_count` |
| `unsettled_leases` | 有没有超期 `reserved` 租约，重试也拿不到 | `lease_reconciliation_sql.candidate_rows` |
| `abandoned_judgments` | 系统停止重试了多少作业、最后一次是什么时候、有没有缺审计时刻 | `abandoned_judgments` + `judged_at_us` 不变量 |
| `image_parity` | 应用面 / 算力面 / `versions.env` 是否同 tag；`versions.env` 声明的每个 `*_IMAGE` 是否真在跑（**双向**：跑的东西必须有声明，声明的东西也必须有人跑）；有没有 Pod 拉不到镜像 | `init-env.render_compute` + `versions.env` 的 `*_IMAGE` 声明面 |
| `generation_agreement` | 账本代次与节点已准备代次是否一致 | `engine_readiness.generation_agreement_rows` + `controller_head.generation_disagreement` |
| `live_inventory` | 运行态镜像摘要是否等于批准摘要 | `verify-image-inventory.verify` |
| `engine_reachability` | 引擎的 `/health` 从**体检器自己的网络位置**是否答应 | 一次有界 `GET` `SPEECHNEXUS_ENGINE_HEALTH_URL` |
| （宿主侧，不进入 CronJob）`check-engine-service.py` | `engine-asr-*` 这个 Service **实际选中的代次**是否等于账本代次、网关配置的地址是否等于该 Service 的 ClusterIP | `kubectl get svc/endpointslice` + 端点文件；体检容器没有 `kubectl`，所以这条事实在宿主侧跑 |

修复动作（`problems` 里会点名对象）：

- `quarantine` → `speechnexus-quarantine-release --check` 看形态，确认「这次提交结果未知且不会再有
  writer」后 `--confirm --operation <id>` 释放；释放只归还槽位，不改容量策略。
- `unsettled_leases` → 由 `lease-reconciler` 清收；持续出现查派发为什么到期还没被认领。
- `abandoned_judgments` → `missing_judged_at_us>0` 是账本缺审计时刻：`exhausted` 行必须有时刻
  （`0073` 加列、`0074` 补历史行）。时刻是**排程决定**，不是算力停止的证据，不释放槽位。
- `image_parity` → 三种形态分别处置：① 两面 tag 不一致 → 重渲染算力面并 apply，或回退
  `versions.env`；② Pod 跑的 tag 与 `versions.env` 声明的不一致 → 重新 render + apply（清单里的
  `image:` 全是占位符，值只来自 `versions.env`）；③ Pod `ImagePullBackOff`/`ErrImagePull` 且 tag
  与声明一致 → **镜像没构建或没导入**：按 `versions.env` 的 tag 构建并
  `sudo k3s ctr images import -`，再滚动一次。第③类不会因为 tag 正确而消失，2026-11-30 的
  `admin`/`workbench` 就是这样坏了 26 小时。
- `generation_agreement` → `speechnexus-adopt-generation`（方向永远是账本 → 节点）。
- `live_inventory` → 按 `repair` 换回批准镜像。
- `engine_reachability` → 先分位置：体检器报的是**集群内**到引擎 Service 的那一跳，网关自己那份
  事实在 `GET http://<gateway>:8010/engine-reachability`（周期探针，条目同名），两者不同跳，不要
  互相代言。网关默认经引擎 Service 的 **ClusterIP** 直拨（宿主没有集群 DNS，Service 名解析不了），
  所以它自报的 `address` 就是 ClusterIP：`address` 还是 `127.0.0.1` 说明端点文件或
  `gateway-config` 卷里的副本还没换过来（重渲染 → `--check` → 重跑 `config-init` → 重启网关）。`problem` 说明引擎没答应：查引擎 Pod 就绪、Service 端点、`engine-asr-1` 的 ClusterIP
  是否还有后端；`unavailable` 说明集群没渲染 `SPEECHNEXUS_ENGINE_HEALTH_URL`——这是**接线丢了**，
  不是引擎坏了，按 `render-config.py` 的 `readiness_env` 重新渲染并 apply。

## 三、宿主侧两项（`image_parity` / `live_inventory`）

这两项的事实只在操作宿主上（kubeconfig、docker、`.runtime/cluster/*.env`），集群内如实报
`host_only`——不是故障，是「问错了地方」。运维照抄下面两条即可，全部在宿主仓库根目录执行：

```bash
# 1. 采样：一次读齐 kubectl / docker / 环境文件的事实，写成一份快照
speechnexus-runtime-check --capture-host-facts /tmp/host-facts.json --repo-root .

# 2. 判定：只用快照判这两项（DB 四项在宿主上没有身份，用 --only 跳过）
speechnexus-runtime-check --host-facts /tmp/host-facts.json --only image_parity,live_inventory --repo-root .
```

- `--expect-context` 建议**显式给**（例如 `--expect-context default`，取值就是
  `kubectl config current-context` 的输出）。不给时用的是当前上下文；给错时拒绝采样、零写入，
  理由与演练 ③ 相同。
- 采样那一步也会打一行 JSON，其中 DB 四项因为没有 DSN 而 `unavailable`（退出码 3）——**这是预期的**：
  宿主不是跑体检的地方，采样的产物 `/tmp/host-facts.json` 才是。判定那一步只判两项，退出码 0 即为绿。
- 集群内跑同样的命令会一直是 `host_only`：Pod 里没有 kubeconfig、没有 docker、没有
  `.runtime/cluster/*.env`。要让集群也判这两项，得把宿主事实喂进去（`--host-facts`），不要给 Pod
  装 kubeconfig 或 docker socket。

宿主侧实测（发布当天，`speechnexus-python:eb5a8084-r1`）：

```console
$ speechnexus-runtime-check --host-facts /tmp/host-facts.json --only image_parity,live_inventory --repo-root .
{"checks":[{"check":"image_parity","facts":{"app_pods_checked":26,
 "compute":{"CONTROLLER_IMAGE":"speechnexus-node-controller:465c9f94",
 "PYTHON_IMAGE":"speechnexus-python:eb5a8084-r1"},
 "compute_containers_checked":3,
 "versions":{"CONTROLLER_IMAGE":"speechnexus-node-controller:465c9f94",
 "PYTHON_IMAGE":"speechnexus-python:eb5a8084-r1"}},"problems":[],"status":"ok"},
 {"check":"live_inventory","facts":{"approved_images":6,"expected_context":"default"},
 "problems":[],"status":"ok"}],"event":"runtime_check","problems":[],"schema":1}
$ echo $?
0
```

`image_parity` 只判**现在在跑**的东西：`Succeeded`/`Failed` 的旧 Pod 是历史，不参与比较——
否则每次发布后到 CronJob 历史过期之前，判据都会红成一片（这条是发布当天修掉的，见
四.「发布当天修掉的三处」）。

## 四、演练（2026-11-30 首次，2026-12-01 补做五类注入）

演练目的是证明本手册在真实拓扑上**可照抄**。三段的输出都是现场原文。

2026-12-01 的补充演练覆盖五类注入（网关重启、引擎不可达、数据面短暂不可用、API 重启、
派发 worker 中断）与两条既有判据，逐类的注入命令、现场输出与问题清单见
[集群故障演练记录](../validation/2026-12-01-cluster-fault-drills.md)。三条与本手册直接相关的
订正先写在这里：

- **执行窗口只有 1–2 秒**（2 s 音频端到端约 2 s；120 s 音频因资产上限被拒，见下）。人手注入
  只能落在「提交后、执行前/执行中前段」，因此这类演练证明的是「故障期间的提交不丢、不假绿、
  容量不提前释放」，不能证明「执行中被打断」；后者要等 #1344 的注入点。
- **集群侧体检走 CronJob**：在 api Pod 里直接跑 `speechnexus-runtime-check` 会看到
  `abandoned_judgments: not_configured`，因为该 Pod 的 env 里没有
  `SPEECHNEXUS_READINESS_CANCELLATION_DSN`（只有 `runtime-check-env` secret 有）。要一份与
  CronJob 同口径的结果用 `kubectl create job --from=cronjob/runtime-check <name>`。
- **宿主上下文名要与 kubeconfig 对齐**：本机是 `docker-desktop`，不是旧例里的 `megacube`；
  照抄 `--expect-context megacube` 会得到 exit 2 的拒绝（这正是它该做的，但手册的命令得写成
  本机真实的名字）。

### ③ 错误上下文拒绝

宿主上 `kubectl config current-context` 当时为 `default`（2026-12-01 已是 `docker-desktop`），
请它按 `megacube` 采样——命令里的期望值要写本机真实上下文，否则永远是这条拒绝：

```console
$ sudo python3 deploy/images/verify-image-inventory.py --live --expect-context megacube
refusing --live: kubectl's current context is 'default', not the expected 'megacube';
nothing was observed. Run `kubectl config use-context megacube` first, or pass the context
this kubeconfig really points at.
$ echo $?
2
```

零写入：执行前后 `find . -newermt '-2 minutes'` 只命中 macOS 的 `._` 元数据，无仓库文件变化。
给出真实上下文后同一条命令给出结论：

```console
$ sudo python3 deploy/images/verify-image-inventory.py --live --expect-context default
ok: 6 approved digest(s) match what their runtime reports
$ echo $?
0
```

### ② 放弃判定的审计时刻

集群账本里本来就有 8 条真实 `last_outcome='exhausted'` 行（`attempts` 1–11）。迁移前：

```console
alembic_version|0072_readiness_voids
reconciliations_rows|8
exhausted_rows|8
judged_at_us_column_present|0
```

`updated_at_us` 与 `next_check_at_us` 逐行相等——最后一次写这行的语句就是放弃判定那条
`UPDATE`，也就是说这个时刻**记在旧列里**，只是没进新列（`0073` 只加列、历史行留 NULL）。
`0074_cancellation_backfill` 把它复制过去之后：

```console
alembic_version|0074_cancellation_backfill
judged_at_us_column_present|1
judged_check_constraint_present|1
job-4e178ad114eb4d55a1bd43a7fb26f635|1795923842303254|1795923842303254|t
…（8 行全部 judged_at_us = updated_at_us）
```

槽位没有被放弃判定占住：这 8 个 operation 的租约全部是 `released`，`quarantined_attempts = 0`，
`lease_state <> 'released'` 的行数为 0——`exhausted` 与持有容量互斥（#1033）。

体检器现场结论（集群内真实库）：

```json
{"check":"abandoned_judgments","status":"ok","problems":[],
 "facts":{"exhausted":8,"latest_judged_at_us":1795924899804044,"missing_judged_at_us":0}}
```

### ① 隔离释放（只在隔离真实发生时触发，不在集群伪造）

2026-12-01 的补充演练又试了五次引擎侧注入（停宿主 shim、整棵进程树 `SIGSTOP`、删 Service、
`NetworkPolicy` 拒绝、宿主 `iptables` DROP），没有一次让编码器不可达，`quarantined_leases` 全程 0
——所以本类**仍然没有合法对象可释放**。原因与后续注入点见
[#1344](https://github.com/hrygo/SpeechNexus/issues/1344)，现场记录见
[演练记录第 2.2 节](../validation/2026-12-01-cluster-fault-drills.md)。

**这一步不是「演练做不了」，而是「在集群上演练等于制造事故」**，两条造假路径都比不演练更坏：

- 中断一次真实提交：让一次正在进行的算力提交结果未知，才换来一条 `quarantined` 租约。生产上
  这就是故障注入，代价是真实作业的槽位被占、结果不可判定。
- 直写 SQL 插入一条隔离行：账本与运行态从此不一致，之后的 `--confirm` 释放、容量归还都在对
  一条伪造事实做判断，还会污染 `held_slots`/`quarantined_slots` 投影的可信度。

所以判据分两层，各自诚实：

1. **集群侧只读取现状**（演练当天）：`quarantined_slots = 0`、`quarantined_attempts = 0`、
   `admission_leases` 里没有 `quarantined` 行；`speechnexus-quarantine-release --check --operation
   <任意 id>` 回 `refused: no unsettled lease for operation …`，即没有对象可释放。
2. **释放路径本身由真实 PG 上的集成用例覆盖**（同一 CLI、同一 SQL、真库真事务，只差不是集群）：

   ```console
   $ SPEECHNEXUS_TEST_DATABASE_URL=… pytest tests/integration/test_quarantine_release.py -q
   51 passed in 4.26s
   ```

真实隔离发生时按 `quarantine` 项的修复命令走：先 `--check` 看形态，确认「这次提交结果未知且
不会再有 writer」后 `--confirm --operation <id>`；释放只归还槽位，不改容量策略。

### 迁移往返（可逆性实测，不是声明）

`0074` 的 `downgrade` 是有意空操作（补出来的值与正常写入的值不可区分），要撤就撤 `0073` 的列。
往返实测：

```console
$ … upgrade head          # 0072 -> 0074
done upgrade head
$ … downgrade 0072_readiness_voids
done downgrade 0072_readiness_voids
  alembic_version|0072_readiness_voids
  judged_at_us_column_present|0
  reconciliations_rows|8          # 数据行不受影响
$ … upgrade head          # 0072 -> 0074 再来一次
done upgrade head
  judged_at_us_column_present|1
  …（8 行回填值与第一次逐行相同：幂等）
```

#### 事故形状：版本戳列装不下 revision id

| 项 | 事实 |
| --- | --- |
| 症状 | 迁移在真实库上失败，报 `sqlalchemy.exc.DataError: (psycopg.errors.StringDataRightTruncation) value too long for type character varying(32)`，SQL 是 `UPDATE speech.alembic_version SET version_num='0074_cancellation_judged_backfill'` |
| 触发条件 | revision id 比列宽长。`alembic_version.version_num` 是 `VARCHAR(32)`，由 Alembic 自己建、不会自动加宽；`0074_cancellation_judged_backfill` 是 33 字符 |
| 为什么 CI 抓不到 | CI 从空库重放，永远不会写一个「更长的名字」；只有真实库的健康路径才会写版本戳，所以它是**演练才暴露**的那类缺陷 |
| 影响面 | DDL 已执行、版本戳写不进去 → 整笔事务回滚：库仍停在旧版本（实测仍在 `0072`）、新列未出现。**没有半迁移状态**，因为 DDL 与版本戳在同一个事务里；这一点也由往返实测证明（`0074 → 0072 → 0074` 干净可逆） |
| 修法 | 把 revision 改短（`0074_cancellation_backfill`，26 字符）；不要靠加宽 `version_num` 解决——那是 Alembic 的版本表，改宽度会与工具自己的迁移脚本冲突 |
| 守卫 | `tests/ci/test_migration_revision_width.py`：逐文件扫 `versions/*.py` 的 `revision`，超过 32 字符当场红；另有一条注入用例把 33 字符的 id 加进集合，断言报「is 33 characters」；链完整性（每个 `down_revision` 存在、只有一个 head）同批守 |

复算方式（不依赖集群）：

```console
$ uv run pytest tests/ci/test_migration_revision_width.py -q
4 passed
```

写新迁移时先看一眼名字长度：`0075_<短名>` 这类前缀加十几个字符就到上限了。

### 收尾：集群内一次全绿

迁移后用同一份源码在集群内跑体检器（当时镜像还不含该 console script，所以用
`speechnexus-python:45b808ae-r1` + 只读源码挂载；发布后由 CronJob 自己跑，见五）：

```console
$ kubectl -n speechnexus logs runtime-check-drill
{"checks":[{"check":"quarantine","facts":{"quarantined_attempts":0,"quarantined_leases":0,"quarantined_slots":0},"problems":[],"status":"ok"},
{"check":"unsettled_leases","facts":{"eligible":0,"limit":256,"reserved_slots":0,"truncated":false},"problems":[],"status":"ok"},
{"check":"abandoned_judgments","facts":{"adoption_command":"speechnexus-adopt-generation","exhausted":8,"latest_judged_at_us":1795924899804044,"missing_judged_at_us":0},"problems":[],"status":"ok"},
{"check":"generation_agreement","facts":{"disagreements":0,"ready_instances":1},"problems":[],"status":"ok"},
{"check":"image_parity","facts":{"reason":"needs facts that exist only on the operator host …"},"problems":[],"status":"host_only"},
{"check":"live_inventory","facts":{"reason":"needs facts that exist only on the operator host …"},"problems":[],"status":"host_only"}],
"event":"runtime_check","problems":[],"schema":1}
$ … phase Succeeded, exit=0
```

### 演练留下了什么

| 对象 | 变化 | 现状 | 谁能清 |
| --- | --- | --- | --- |
| `speech.alembic_version` | `0072_readiness_voids` → `0074_cancellation_backfill` | 集群库已在 head | 回退走 `0073` 的 `downgrade`（删列）；`0074` 的 `downgrade` 故意为空 |
| `speech_job_cancellation_reconciliations` 8 行 | `judged_at_us` = `updated_at_us`（回填） | 与账本旧列一致，体检器显示 `missing_judged_at_us = 0` | 随 `0073` 删列一起消失；单独清空等于毁审计证据，不建议 |
| 演练 Pod `runtime-check-drill`、`runtime-check-migrate-drill` | 创建后删除 | 已不存在（`kubectl get pods` 无残留） | 已清 |
| `runtime-check-env` Secret、`runtime-check` CronJob | 演练当时只做 server dry-run；同日发布时已 apply（见五） | 现在两者都在集群里，CronJob 每 7 分钟自跑 | 回滚按五删 CronJob 与 Job |
| 宿主机 `/tmp/sn-rc`、`/tmp/sn-rc2`、`/tmp/*.yaml` | 演练用的源码与清单副本 | 待清（`rm -rf`，不含仓库内容） | 操作者随时可删 |

## 五、发布与回滚

体检器跟平台镜像一起发布，没有单独的发版通道：CronJob 用的是应用/算力两面同一个
`PYTHON_IMAGE`，所以「装上体检器」和「升级平台」是同一件事。顺序固定如下，任何一步失败就停在那里，
不要跳步。

```bash
# 1. 构建并导入本提交的镜像（在拥有 docker + k3s 的宿主上，构建上下文是仓库根）
docker build -f deploy/images/python.Dockerfile -t speechnexus-python:<sha>-r1 .
docker save speechnexus-python:<sha>-r1 | sudo k3s ctr images import -

# 2. 改唯一取值点，然后由生成器写回算力面，不要手改 compute.env
$EDITOR deploy/cluster/versions.env          # PYTHON_IMAGE=speechnexus-python:<sha>-r1
python3 deploy/cluster/init-env.py           # 写回 .runtime/cluster/compute.env

# 3. 渲染应用面清单（image: 全是占位符，值来自上一步）
python3 deploy/cluster/app-plane/render-config.py --output-dir .runtime/cluster/app-plane
python3 deploy/cluster/app-plane/render-manifests.py

# 4. 应用面：Deployment 滚动 + CronJob 换镜像
kubectl apply -f .runtime/cluster/app-plane/runtime-check-env.yaml
kubectl apply -f .runtime/cluster/app-plane/api.yaml
kubectl apply -f .runtime/cluster/app-plane/workers.yaml
kubectl apply -f .runtime/cluster/app-plane/workbench.yaml

# 5. 算力面：容器换镜像（env 文件在算力面宿主上）
cd <算力面目录> && cp compute.env /tmp/compute.env.bak && cp <新 compute.env> compute.env
docker compose --env-file compute.env -f compose.yaml up -d gateway binding-disable-worker

# 6. 两面同 tag 的判据
grep '^PYTHON_IMAGE=' deploy/cluster/versions.env .runtime/cluster/compute.env   # 两行同 tag
docker ps --format '{{.Names}} {{.Image}}' | grep speechnexus-cluster-compute    # 两个容器同 tag
kubectl -n speechnexus get pods -o custom-columns='NAME:.metadata.name,IMAGE:.spec.containers[0].image' \
  | grep speechnexus-python                                                       # 运行中的 Pod 同 tag

# 7. 批准摘要：按运行时自己报告的摘要核对（宿主侧，见三）
speechnexus-runtime-check --capture-host-facts /tmp/host-facts.json --repo-root .
speechnexus-runtime-check --host-facts /tmp/host-facts.json --only image_parity,live_inventory --repo-root .

# 8. 等 CronJob 自己跑一次；判据是 lastSuccessfulTime 有值，而不是手工 apply 一份 Job
kubectl -n speechnexus get cronjob runtime-check -o jsonpath='{.status.lastSuccessfulTime}'
```

发布时会遇到的两类现象，都不是故障：

- **旧 tag 还出现在 `get pods`**：CronJob 的 `Succeeded` Pod 是历史（`successfulJobsHistoryLimit`），
  `image_parity` 只看在跑的容器，不会因为它们红。别去删历史 Pod 来「让判据变绿」。
- **`not_configured`**：这套部署没有接某条可选身份。要让对应检查真正跑起来，按 `facts.reason`
  里点名的那条环境变量补上授权与 DSN，再 apply 一次 Secret；不要为了变绿去改判定。

只换前端两个镜像时（`backend/`、`packages/` 没有变化，Python 面不动），按这四步走，判据与整面发布相同：

```bash
# 1. 按当前提交构建两个前端（构建上下文是仓库根；一个 APP_NAME 一个镜像）
sha="$(git rev-parse --short HEAD)"
for app in workbench admin; do
  docker build -f deploy/images/web.Dockerfile --build-arg APP_NAME="$app" \
    --label "org.speechnexus.source.commit=$(git rev-parse HEAD)" \
    --label "org.speechnexus.source.dirty=$(git status --porcelain | wc -l | tr -d ' ')" \
    -t "speechnexus-$app-web:$sha" .
done
# 宿主（arm64）上导入两个运行时；save 到文件再 scp，别用管道喂 sudo
k3s ctr -n k8s.io images import web-images.tar && docker load -i web-images.tar

# 2. 改唯一取值点：versions.env 的 WORKBENCH_WEB_IMAGE / ADMIN_WEB_IMAGE
python3 deploy/cluster/app-plane/render-manifests.py
kubectl -n speechnexus diff -f .runtime/cluster/app-plane/web.yaml   # 差异应只有两个 image: 行
kubectl -n speechnexus apply -f .runtime/cluster/app-plane/web.yaml

# 3. 批准摘要：按两个运行时各自报告的摘要补 image-inventory.json 四行，再核对
speechnexus-runtime-check --capture-host-facts /tmp/host-facts.json --repo-root . --expect-context default
speechnexus-runtime-check --host-facts /tmp/host-facts.json --only image_parity,live_inventory --repo-root .

# 4. 界面验收必须走真实部署（不是 vite preview）：界面 → 提交 → 零手动动作 → 制品按钮与 text
```

前端 tag 与 Python 面 tag 不是同一个提交是允许的：`image_parity` 按 `versions.env` 里**每个**
`*_IMAGE` 各自核对，注入「`ADMIN_WEB_IMAGE` 停在旧 tag」会点名在跑的 Pod 与两个 tag——实测见本节
「发布记录：2026-12-02（Web 面 `speechnexus-{workbench,admin}-web:0a25a9ae`）」。

## 隔离占用：维持拒绝，但必须看得见、退得出（#1322 政策裁定）

单槽平台上「结果未知」的那一次提交会把整台机器关掉。裁定是**继续拒绝、继续占住槽位**：未知意味着
可能有算力正在跑，超发的代价（两个执行争显存/内存、引擎崩、连带在跑的作业一起死）比停机更难恢复。
**不允许**带着旧的未知占用开下一条。但「安全地停机」不等于「无声地停机」，所以验收是三条：

1. **429 点名对象与出口**。拒绝体里的那句话来自唯一出处 `quarantine_clause()`
   （`speech/domain/quarantine_visibility.py`），同时被创建拒绝与就绪报告调用：它写明
   `N of M slot(s) on instance <id> generation <g> are quarantined … (held <h>)`，并给出
   `speechnexus-quarantine-release --check` → 同参数 `--confirm` 的原文命令。**不要**在别处再拼一遍
   这句话，两份实现必然漂移。
2. **配额视图必须反映隔离占用**。`quarantined_slots` 与 `held_slots` 是两个列，准入算术用
   `held + quarantined + extra > max_slots`（`engine_registration`），所以「`held_slots=0`」从来不等于
   「没有占用」。体检器的 `quarantine` 检查把这组数字放进 `facts`
   （`quarantined_leases` / `quarantined_slots` / `quarantined_attempts`），读这份 JSON 就是读配额视图，
   不要只看 `held_slots`。
3. **观察窗口：0 次延迟，最坏 7 分钟一次**。`runtime-check` CronJob 每 7 分钟一跑，`quarantine` 检查
   **第一次**看到租约就报 `problem`（不是「连续 N 次」才报），所以 `X = 7 min`、`N = 1`。这里不需要
   抖动保护：被检查的是一条持久行，不是瞬时探针，重复多轮只会重复同一条事实。`X` 与 `N` 由 CronJob 的
   `schedule` 与这条判据共同决定，改任何一个都要同时改本段。

释放需要运维自己给出「实例从未执行过这次提交」的证据，`--check` 先看形态、`--confirm` 才归还槽位；
释放只归还槽位，不改容量策略。

### 发布记录：2026-12-02（Web 面 `speechnexus-{workbench,admin}-web:0a25a9ae`）

只换应用面的两个前端镜像：`#1367`（提交后自动跟进到终态）改的是 Web 代码，而 `web`/`admin` 还停在
`4e8bb0d0`，自动跟进此前只在本地 `vite preview` 里成立。源提交 `0a25a9ae`（`#1371` 合并点）；
`backend/`、`packages/` 自 `4e0fb74c` 起未变，所以 Python 面镜像与 `PYTHON_IMAGE`/`CONTROLLER_IMAGE`
本次不动——「同 tag」管的是 Python 面，前端按自己的提交发布。

| 项 | 值 |
| --- | --- |
| 镜像 | `speechnexus-workbench-web:0a25a9ae`、`speechnexus-admin-web:0a25a9ae`（arm64 上用 `deploy/images/web.Dockerfile` + `--build-arg APP_NAME=…` 构建，`--label org.speechnexus.source.commit=0a25a9ae51f2…`、`dirty=0`；`docker save` → `scp` → 宿主 `k3s ctr images import` + `docker load`） |
| containerd 摘要 | workbench `sha256:1afcf761…`、admin `sha256:fd7917d9…`（Pod `imageID`） |
| docker 摘要 | workbench `sha256:49b022c0…`、admin `sha256:536a0a6d…`（`docker image inspect {{.Id}}`） |
| `versions.env` 变化 | 只有两行：`WORKBENCH_WEB_IMAGE`、`ADMIN_WEB_IMAGE`；`image-inventory.json` 四行摘要同批（两份镜像 × containerd/docker） |
| 未动的面 | `PYTHON_IMAGE=speechnexus-python:4e0fb74c-r1`、`CONTROLLER_IMAGE`、算力面容器、引擎 Pod（`engine-instance-asr-1-11` `restartCount=0`、`startTime=2026-11-26T15:27:30Z`） |
| 应用方式 | `render-manifests.py` → `kubectl diff`（差异只有两个 `image:` 行）→ `apply web.yaml` → 两个 Deployment `successfully rolled out` |

界面验收（真实部署，不是 preview；Playwright 驱动 7.327 s 真实语音样例；临时 `ssh -L` 到
`workbench` Service `10.43.34.254:8080`，验收后隧道即关闭）：

```text
URL http://127.0.0.1:8081/workbench
clicks: ["上传并转写"]                               ← 之后零手动动作
POST /v1/nexus/assets -> 201
POST /v1/nexus/jobs -> 202
GET  /v1/nexus/jobs/job-426aa687…/events -> 200      ← 页面自己打开的订阅，不是人点的
GET  /v1/nexus/jobs/job-426aa687… -> 200 ×3          ← 流不可用时的有界轮询兜底
GET  /v1/nexus/artifacts/artifact-98b8974e… -> 200
GET  /v1/nexus/artifacts/artifact-98b8974e…/content -> 200
artifact-button-visible-without-manual-read: true
text: The first paragraph describes how the system admits a job, and the second paragraph …
      (137 字符，非空)
ACCEPTANCE: PASS
```

同一入口的 `/`（工作台首页）与 `/admin/` 都是 `200`；两个 Pod 的 nginx 日志没有 4xx/5xx。

判据（同一天）：

- 宿主侧 `image_parity` `ok`：7 个声明镜像、23 个应用面 Pod、2 个算力容器；`live_inventory` `ok`
  （10 个摘要，含两个前端）；`--only image_parity,live_inventory` 退出码 0。
- 注入「前端 tag 少改一处」（把 `versions.env` 的 `ADMIN_WEB_IMAGE` 改回 `4e8bb0d0` 后重新采样）
  → 退 1，点名 `app-plane Pod admin-68f959f754-blzds runs admin on speechnexus-admin-web:0a25a9ae,
  but versions.env declares speechnexus-admin-web:4e8bb0d0`；改回后恢复绿。
- 集群内 `runtime-check` 手动触发一次（`create job --from=cronjob/runtime-check`）：五项 `ok`
  （含 `engine_reachability` `status_code=200`）、两项 `host_only`，`problems: []`；
  `lastSuccessfulTime` 从 `2026-12-02T00:42:04Z` 更新为 `2026-12-02T00:47:19Z`。

回退只需把 `versions.env` 两行改回 `4e8bb0d0`、`render-manifests.py`、重新 `apply web.yaml`；
两个旧镜像仍在宿主上（`k3s ctr images ls`、`docker images` 都能看到），不需要重建。

### 发布记录：2026-12-01（`speechnexus-python:4e0fb74c-r1`）

第五次整面发布，把三件「用户看得见但解释不清」的缺口送上集群并**在界面与边界上验收**。源提交
`4e0fb74c`（`#1362` 合并点）。

| 项 | 值 |
| --- | --- |
| 镜像 | `speechnexus-python:4e0fb74c-r1`（megacube 构建，`docker save` → `k3s ctr images import`） |
| containerd 摘要 | `sha256:ee3f3f5b…`（Pod `imageID`） |
| docker 摘要 | `sha256:1bfcaa8b…`（`docker image inspect {{.Id}}`） |
| 两面同 tag | `versions.env`、`compute.env`、算力面 3 容器、应用面 `api`/`job-dispatch`/`workbench-api`/`admission-watch`/`artifact-retention` 与 CronJob 全为 `4e0fb74c-r1` |
| `compute.env` 变化 | 仅 `PYTHON_IMAGE` 一行；`ENGINE_ALLOWED_ADDRESSES` 从手写追加位置回到生成器 canonical 位置（顺序归一，值不变） |

**工作台文件转写从「入口在、用不了」到可用**（`#1354`），三处都要同时成立，缺一条就 4xx：

1. **能力接线**：`workbench-api-env` 由 `render-config.py` 生成整组五键
   （`SPEECHNEXUS_WORKBENCH_SPEECH_BASE_URL=http://api:8000` + 复用 speech API 的 MinIO 端点/桶/凭据），
   `GET /v2/workbench/status` 的 `transcription` 由 `disabled` 变 `available`；
2. **前端体积上限**：nginx 默认 `client_max_body_size 1m`，比契约允许的 4 MiB 更严，
   一个一分钟录音会被代理直接 `413 Request Entity Too Large`（无 JSON 错误）。模板已抬到 `4112k`
   （= 4 MiB + 16 KiB 组包余量），由 `tests/unit/backend/test_web_upload_ceiling.py` 钉住与 API cap 的关系；
3. **跨源放行**：文件任务是「界面 → 工作台代理 → speech API」的同源调用，浏览器带来的 `Origin` 是
   工作台来源，而资产入口白名单只有 `:8000` 两个来源 → `403 asset_origin_rejected`。现在
   `WORKBENCH_ORIGINS` 是唯一出处，同时供工作台 CORS 与资产入口白名单使用。

界面验收（Playwright 驱动真实部署，7.327 s 真实语音样例，临时隧道验收后立即关闭）：

```text
★ 从界面导航进入「文件转写」
★ 上传并转写 → 界面提示「任务已接收，请读取原状态核对」→ 点「读取原状态」
★ 出现「下载原始制品 artifact-b03a324fcb0c48ecb97004b3…」
★ 下载得到 {"text":"The first paragraph describes how the system admits a job, and the
   second paragraph explains what happens when the engine is unreachable.","duration_ms":7327}
```

注入验收（同一发布镜像，摘掉五个键 → `rollout restart`）：`transcription` 回到 `disabled`、Pod 不崩，
日志点名五个键：`workbench: transcription reported disabled because the saved-asset zone is
unconfigured; set all five or none: SPEECHNEXUS_WORKBENCH_SPEECH_BASE_URL, …`。恢复 Secret 后重新
变回 `available`。

上传边界（`#1346`，`purpose=asr_input`，同一发布上实测）：119 s → `201`、120 s → `201`、
121 s → `422 asset_audio_too_long`、120 s 立体声 48 kHz（23,040,044 B）→ `413 asset_too_large`。
相邻秒数不再给相反建议；两个上限的一致性由 `tests/unit/backend/test_asset_limits_coherence.py`
（字节上限必须容纳时长上限下最长的 16 kHz 单声道 WAV）和边界用例（恰好放行、下 1 ms 拒绝）钉住。

**本次没有 Web 代码改动**：`web`/`admin` 仍是 `4e8bb0d0`。前端 nginx 模板以 ConfigMap 挂载，改了
体积上限这一处并 `rollout restart`，镜像不变——「同 tag」说的是 Python 面镜像，不是配置。

### 发布记录：2026-12-01（`speechnexus-python:5a92a6d8-r1`）

第四次整面发布，把 B 片（引擎路径只经 Service）送上集群并**在一条运行路径上验收**：网关直拨
`engine-asr-1` 的 ClusterIP，`engine-shim` 保留但不在路径上。源提交 `5a92a6d8`（`#1359` 合并点）。

| 项 | 值 |
| --- | --- |
| 镜像 | `speechnexus-python:5a92a6d8-r1`（megacube 构建，`docker save` → `k3s ctr images import`） |
| containerd 摘要 | `sha256:32970594…`（`pod/api` 的 `imageID`） |
| docker 摘要 | `sha256:2c223f38…`（`docker image inspect {{.Id}}`） |
| 两面同 tag | `versions.env`、`compute.env`、算力面 3 容器、应用面 10 个在跑 Python Pod 与全部 CronJob 全为 `5a92a6d8-r1`；`get pods` 里残留的 `e47c1895-r1` 都是历史 `Succeeded` CronJob Pod |
| 镜像清单核对 | `verify-image-inventory.py --live --expect-context default` → `ok: 10 approved digest(s) match` |
| `compute.env` 变化 | 仅两处：`PYTHON_IMAGE` 改行 + 新增 `ENGINE_ALLOWED_ADDRESSES=127.0.0.1,10.43.25.107`（旧文件备份 `compute.env.bak-e47c1895-r1`） |

发布中修掉的一处**部署目录漂移**：算力面目录里的 `compose.yaml` / `engine-port-shim.py` 还停在
更早的版本，缺少 `SPEECHNEXUS_ENGINE_ALLOWED_ADDRESSES`、`SPEECHNEXUS_CONTROLLER_ENGINE_GPU_*`
三键与 shim 的 `parse_target`。第一轮发布因此让网关以
`ValueError: invalid gateway file ASR configuration` 起不来——**新代码拒绝一个它没被声明允许的
地址，而声明根本没进容器**。三份部署文件已从 release tree 同步（备份 `.bak-<stamp>`），此后
网关正常。结论写进流程：算力面发布要同步的是**整个 `deploy/cluster/compute/` 目录**，不只是
`compute.env`。

发布后现场判据（全部实测）：

```console
# ① 网关自报的地址已是 ClusterIP（新代码 + 新允许集合）
$ curl -s http://127.0.0.1:8010/engine-reachability
{"status":"observed","reachable":true,"address":"10.43.25.107","port":18190,
 "instance_generation":11,"consecutive_failures":0,"last_error":null}

# ② 停掉 shim 后同一条事实仍绿（路径不经 shim）
engine-shim 运行个数: 0 ；shim-18190=000
{"status":"observed","reachable":true,"address":"10.43.25.107",...}

# ③ 直拨形态的三段演练（注入用 Service selector 指向不存在实例）
1. hop up: reachable=True at 10.43.25.107:18190
2. hop down: reachable=False after 4.1s (consecutive_failures=1)；/readyz=200
3. hop back: reachable=True after 10.1s (address=10.43.25.107:18190)
engine-path regression: ok

# ④ 真实转写（公开入口，API Service ClusterIP；shim 仍停着）
http=200 耗时 0.94s（音频 7.327 s）
{"text":"The first paragraph describes how the system admits a job, and the second paragraph explains
 what happens when the engine is unreachable."}

# ⑤ 体检器自跑（CronJob 同镜像同 env）
{"check":"engine_reachability","facts":{"elapsed_ms":44.9,"status_code":200,
 "url":"http://engine-asr-1:18190/health"},"status":"ok"} …problems=[] 全部 ok
```

引擎 Pod 全程未重启：`engine-instance-asr-1-11` `restartCount=0`、`startTime=2026-11-26T15:27:30Z`、
`instance_generation=11`。

两处如实记录：

- `/v1/models` 的 `readiness` 是**静态投影，不随运行态变化**：`engine_ready=false` 表示「本部署
  没有为这个目录建立引擎就绪事实」，`admission_state=unavailable` 表示「没有按 workspace 的准入
  事实」，两者都**不是**引擎故障、也不是准入被拒；同一次转写在同一个部署上返回 `200` 与非空文本。
  原因在 `model_catalog_runtime.py`：目录的 READABLE 授权只读已发布的表，准入事实所在的表不在其中，
  扩权会在启动时被 `_verify_role` 拒绝（`#863` 不做扩权）。判实时状态看这三处，不要看这里：

  | 想问什么 | 看哪里 |
  | --- | --- |
  | 这个 workspace 现在能不能准入 | `GET /v1/nexus/jobs/admission-readiness?workspace_id=…` |
  | 引擎可不可达 | 网关 `GET /engine-reachability`（`address`/`reachable`/`instance_generation`） |
  | 刚才那次提交到底怎么着了 | `POST /v1/nexus/jobs` 的实际应答码 |

  契约里 `admission_state` 已按此措辞冻结（`#941`）；`engine_ready`/`quality_qualified` 的字段说明
  暂未扩写，因为契约正文改动会改变契约摘要，而摘要被 Web bundle 固化并在启动时比对——为一句说明
  触发一次 Web 同版重建不成比例，理由记在 `#863`。
- 应用面 `web`/`admin` 仍是 `4e8bb0d0`：本次没有 Web 侧改动，按「两面同 tag」只覆盖 Python 面。

回滚只撤体检器，不碰业务状态：

```bash
kubectl -n speechnexus delete cronjob runtime-check
kubectl -n speechnexus delete job -l job-name=runtime-check
```

镜像要回退时按第 2–5 步用旧 `<sha>-r1` 反向走一遍：`versions.env` 是唯一取值点，两面一起退；
`cancellation` 账本列（`0073`/`0074`）是加列与数据回填，旧镜像不认识它们也不受影响（旧代码不读
`judged_at_us`）。

### 发布记录：2026-12-01（`speechnexus-python:e47c1895-r1`）

第三次整面发布，把两笔「代码里对、现场没生效」的修复送上集群：`#1345` 池层淘汰失效连接、`#1351`
引擎可达性事实（网关周期探针 + `/engine-reachability` + 体检器 `engine_reachability` 条目）。

| 项 | 值 |
| --- | --- |
| 源提交 | `e47c1895`（主干 `#1351` 合并点，`versions.env` 的 `REPO_SHA` 同批改为 `e47c1895`） |
| 镜像 | `speechnexus-python:e47c1895-r1`（在 megacube 构建，`docker build -f deploy/images/python.Dockerfile`，uv 缓存命中约 2 分钟） |
| containerd 摘要 | `sha256:921eec90…`（`pod/api` 的 `imageID`，`image-inventory.json` 的 containerd 行） |
| docker 摘要 | `sha256:6dd3d8d1…`（`docker image inspect {{.Id}}`，同一份字节的另一个口径，#1244） |
| 两面同 tag | `deploy/cluster/versions.env` 与 `.runtime/cluster/compute.env`、算力面 3 个容器、应用面 18 个 Python Pod 全为 `e47c1895-r1` |
| 镜像清单核对 | `python3 deploy/images/verify-image-inventory.py --live --expect-context default` → `ok: 10 approved digest(s) match` |

发布动作：`init-env.py` 重算 `.runtime/cluster/compute.env`（仅 `PYTHON_IMAGE` 一行变化，其余 15 个键逐键比对相同）
→ `render-config.py --topology in-cluster` → `render-manifests.py` → 应用面 apply
`runtime-check-env`/`api`/`workers`/`workbench` → 算力面 `docker compose up -d gateway engine-shim
binding-disable-worker`（当时跳板还在；2026-12-02 已删除，现在的命令见 §发布步骤）（`compute.env` 先备份为 `compute.env.bak-4e8bb0d0`，回退即换回并重跑一次 compose）。

发布后现场判据（全部实测）：

```console
# ① 网关自己报的引擎事实（新代码第一次在集群里说话）
$ curl -s http://127.0.0.1:8010/engine-reachability
{"status":"observed","reachable":true,"address":"127.0.0.1","port":18190,"observed_at_us":1796123343766135,
 "consecutive_failures":0,"instance_id":"instance-asr-1","instance_generation":11,
 "gateway_id":"gateway-megacube-1","host_node_id":"node-megacube-1","last_error":null}

# ② 体检器（新镜像、runtime-check-env）自跑：五项全 ok，engine_reachability 带延迟
$ kubectl -n speechnexus create job --from=cronjob/runtime-check …   # 记录为 runtime-check-proof-1314
{"check":"engine_reachability","facts":{"elapsed_ms":18.0,"status_code":200,
 "url":"http://engine-asr-1:18190/health"},"problems":[],"status":"ok"}
# 注入：把 SPEECHNEXUS_ENGINE_HEALTH_URL 改成死端口 → status problem、Job Failed(1)
"problems":["the engine at http://127.0.0.1:59999/health did not answer within 5s (URLError, 17ms)"]

# ③ #1345 的池层修复：删 postgres-0 → 新 Pod 8 s 就绪 → 恢复后的第一笔写返回 202（不是 503）
old_uid=1f17b45d… deleted_at=2026-12-01T11:14:53Z
new_uid=2bbac4a5… ready=true postgres_ready_at=2026-12-01T11:15:02Z waited=8s
first_write status=202 job-56baac525c154b228278620f976620a7 ms=2183

# ④ 真实转写：同一作业 succeeded，制品文本非空（与合成语音源句逐字一致）
artifact transcript 200 167 {"text":"The first paragraph describes how the system admits a job, and the
second paragraph explains what happens when the engine is unreachable.","duration_ms":7327}

# ⑤ 四投影归零、工作台 schema 与代码一致、授权面在新镜像上可跑
unreleased_leases|0  held_slots|0  quarantined_slots|0  held_attempts|0
workbench_revision|12   # == workbench SCHEMA_REVISION
job_cancellation_pass {"blocked":0,"claimed":0,"exhausted":0,"retried":0,"settled":0,"unavailable":0}
runtime-check CronJob lastSuccessfulTime=2026-12-01T11:14:03Z（镜像已是 e47c1895-r1）
```

两点如实记录：

- **删 `postgres-0` 期间的写请求仍然会 503**（实测一次 `job_outcome_unknown`，3 s 超时）：数据库真的不在时，
  「结果未知」是诚实答案，不是池层缺陷。`#1345` 的判据是**恢复后的第一笔写**不再吃池里的死连接——③ 证明成立。
  同一窗口的 `429 job_capacity_exhausted` 是探针连打把工作区配额用尽，随后 `held_attempts` 回到 0。
- **体检器的 `host_facts` 模式没法在这个部署里跑**：它需要宿主侧 `kubectl` 与 `docker`，而镜像内没有 `kubectl`
  （`cannot run the check: No such file or directory: 'kubectl'`），宿主也没有装 `speechnexus-runtime-check` 的
  Python 环境。宿主侧两项本轮改用 `verify-image-inventory.py --live`（10 行摘要全对）与显式 tag 对照判定，
  这个缺口记在这里而不是假装跑过。

回退：镜像按第 2–5 步用 `4e8bb0d0-r1` 反向走一遍（`versions.env` 是唯一取值点，两面一起退）；
`workbench-migrate`/`migrate` 都是幂等重放（本次输出 `already at revision 12`）。前端两个镜像仍是
`4e8bb0d0`（未被本次发布改动，`image_parity` 按声明面核对通过）。

### 发布记录：2026-11-30（`speechnexus-python:4e8bb0d0-r1`）

两面同 tag 的实测（发布后）：

```console
$ grep '^PYTHON_IMAGE=' deploy/cluster/versions.env .runtime/cluster/compute.env
deploy/cluster/versions.env:14:PYTHON_IMAGE=speechnexus-python:4e8bb0d0-r1
.runtime/cluster/compute.env:3:PYTHON_IMAGE=speechnexus-python:4e8bb0d0-r1
$ docker ps --format '{{.Names}} {{.Image}}' | grep speechnexus-cluster-compute
speechnexus-cluster-compute-binding-disable-worker-1 speechnexus-python:4e8bb0d0-r1
speechnexus-cluster-compute-engine-shim-1 speechnexus-python:4e8bb0d0-r1
speechnexus-cluster-compute-gateway-1 speechnexus-python:4e8bb0d0-r1
$ curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:18190/health
200
```

批准摘要（`deploy/cluster/image-inventory.json` 的两行）由运行时自己报告：

- containerd（k3s Pod 的 `imageID`）：`sha256:d6942251caafff9b40b83b2fa03fb12ecfc7eb3518cdefb3db1d29daeeba0f03`
- docker（算力面 `docker image inspect .Id`）：`sha256:f9e327a4e43a8d04bb6f0002db06e0f830eaf89d58af1c8832f2a08085cce780`

**CronJob 自己跑出的第一次绿**（不是手工 `kubectl create job`）：

```console
$ kubectl -n speechnexus get cronjob runtime-check -o jsonpath='last={.status.lastScheduleTime} ok={.status.lastSuccessfulTime}'
last=2026-11-30T03:07:00Z ok=2026-11-30T03:07:04Z
$ kubectl -n speechnexus logs runtime-check-29933467-zx7zg
{"checks":[{"check":"quarantine","facts":{"quarantined_attempts":0,"quarantined_leases":0,"quarantined_slots":0},"problems":[],"status":"ok"},
{"check":"unsettled_leases","facts":{"eligible":0,"limit":256,"reserved_slots":0,"truncated":false},"problems":[],"status":"ok"},
{"check":"abandoned_judgments","facts":{"reason":"this deployment does not set SPEECHNEXUS_READINESS_CANCELLATION_DSN"},"problems":[],"status":"not_configured"},
{"check":"generation_agreement","facts":{"disagreements":0,"ready_instances":1},"problems":[],"status":"ok"},
{"check":"image_parity","facts":{"reason":"needs facts that exist only on the operator host …"},"problems":[],"status":"host_only"},
{"check":"live_inventory","facts":{"reason":"needs facts that exist only on the operator host …"},"problems":[],"status":"host_only"}],
"event":"runtime_check","problems":[],"schema":1}
$ kubectl -n speechnexus get pod runtime-check-29933467-zx7zg -o jsonpath='{.status.containerStatuses[0].state.terminated.exitCode}'
0
```

### 2026-11-30 补记：前端两个镜像的 26 小时 `ImagePullBackOff`

`admin` / `workbench` 两个前端从 k3s 迁移起就是 `ImagePullBackOff`，持续 26 小时没人发现，
因为 `image_parity` 当时只看 Python 镜像：**tag 与 `versions.env` 一致，镜像却根本不存在**。

- 根因：`versions.env` 的 `ADMIN_WEB_IMAGE` / `WORKBENCH_WEB_IMAGE` 指向 `:203d412b`，而本机
  （以及任何运行时）从未构建/导入这两个镜像；kubelet 于是去 registry 拉
  `docker.io/library/speechnexus-admin-web:203d412b`，被镜像加速器回 `403 Forbidden`。
  不是清单里占位符没替换，也不是凭证问题——`web.yaml` 渲染正确，值也对，只是**镜像没产出**。
- 处置：按 `versions.env` 的 tag 构建 `deploy/images/web.Dockerfile`（`APP_NAME=workbench` /
  `admin`）→ `sudo k3s ctr images import -` → 把两个 tag 一起推到 `4e8bb0d0`（与 Python 镜像同一
  提交）→ render + apply → `render-web-upstreams.py` 重建 `web-upstreams`（ClusterIP 只在集群里）。
- 判据：两个 Deployment `Available`；集群内真实请求 `http://workbench:8080/workbench`、
  `http://admin:8080/admin`、`http://workbench:8080/v1/workbench/status` 全部 200。
- 防复发：`image_parity` 现在按 `versions.env` 里**每个 `*_IMAGE` 声明**核对在跑的容器（双向：
  声明了没人跑也要红，见下条），并报
  `ImagePullBackOff`/`ErrImagePull`/`CrashLoopBackOff` 这类「tag 对了、镜像没了」的形态；
  `image-inventory.json` 也补了这两个前端在 containerd 与 docker 两个运行时的批准摘要
  （`live_inventory` 的批准面从 6 行扩到 10 行）。
- 注入实测（同一集群，注入后立刻判）：把 `admin` 改回 `speechnexus-admin-web:203d412b` →
  `image_parity` 退 1，点名 `app-plane Pod admin-… runs admin on speechnexus-admin-web:203d412b,
  but versions.env declares speechnexus-admin-web:4e8bb0d0` 并附 `ErrImagePull … 403 Forbidden`；
  改回后 `image_parity ok`、`live_inventory ok`、退出码 0。

### 双向判据：声明与运行面互为证据

`image_parity` 的对账是双向的，两个方向各有一次注入实测：

- **运行 → 声明**：Pod 跑的仓库必须在 `versions.env` 里被声明，且 tag 一致。注入（把 admin 的
  tag 改回 `:203d412b`）→ 红，点名 Pod、两个 tag 与 `ErrImagePull`。
- **声明 → 运行**：`versions.env` 里每个 `*_IMAGE` 都必须有 Pod 或算力容器在跑。注入（往
  `deploy/cluster/versions.env` 加一行假声明 `GATEWAY_WEB_IMAGE=speechnexus-gateway-web:4e8bb0d0`，
  集群里没有任何单元跑它）→ 红：
  `versions.env declares GATEWAY_WEB_IMAGE=speechnexus-gateway-web:4e8bb0d0 but no Pod or compute
  container runs it; either the unit is missing from the manifests or the key is dead`。

第二个方向防的是「键名打错却看着像已固定」：`GATEWAY_WEB_IMAGE` 拼错成 `GATEWAY_IMAGE` 时，
声明面以为自己钉住了某个镜像，其实那个单元跑的是清单里硬写的值。两个方向都红，才叫「单一取值点
与运行面一致」。

### 覆盖与不覆盖（诚实清单）

| 检查 | 集群内是否真的判过 | 说明 |
| --- | --- | --- |
| `quarantine` | 判过（`ok`，0 个隔离） | 真实库、真实身份 |
| `unsettled_leases` | 判过（`ok`，0 条超期 `reserved`） | 真实库、真实身份 |
| `abandoned_judgments` | 判过（`ok`：`exhausted: 8`、`latest_judged_at_us` 可读、`missing_judged_at_us: 0`） | 真实库、真实只读身份 `sn_cancellation_debt_reader`（逐列 `SELECT`，无 `UPDATE`）；四种注入见下节 |
| `generation_agreement` | 判过（`ok`，1 个 ready 实例、0 分歧） | 真实库 + 节点代次 |
| `image_parity` | 集群内 `host_only`；**宿主侧判过**（`ok`） | 事实在宿主：`versions.env`/`compute.env`/Pod/容器 |
| `live_inventory` | 集群内 `host_only`；**宿主侧判过**（`ok`，10 个摘要，含两个前端） | 事实在宿主：kubeconfig + docker + 批准摘要 |

### 接线对了、路径还是断的（验收证据的边界）

「能力自报 available + 绑定/契约/单测全绿」证明的是**覆盖范围**，不是**路径通**。2026-12-01 用界面
验收 #1354 时，一次点击抓出两个代码级验收永远看不见的缺陷：

| 缺陷 | 谁挡住了 | 为什么不体现在代码级验收里 |
| --- | --- | --- |
| `client_max_body_size` 默认 `1m` | 前端 nginx：一分钟录音直接 `413 Request Entity Too Large`，**连 JSON 错误体都没有** | 后端集成测试直接打 API，不经过前端代理；nginx 配置不在 Python 的测范围内 |
| 资产入口白名单缺工作台来源 | speech API：`403 asset_origin_rejected` | 单元/集成测试自己构造 `Origin`，构造者当然知道该填什么；浏览器带来的是**工作台**来源，不是测试填的那个 |

两处的共同形状：每一层各自都对（env 给了、能力 `available`、`/v1/audio/transcriptions` 200、契约摘要
一致、体检器全绿），**层与层之间**的那一段没人验。这正是本仓既有纪律里那条——

> schema、fake、历史 fixture、生成包、健康检查或浏览器冒烟各自只证明覆盖范围；不能替代生产装配、
> 真实引擎、物理拓扑或完整业务验收。

——最好的实例，而且它具体到两条可复述的判据：

- **能力自报是覆盖范围，不是路径。** `capabilities[].status = available` 只说明「客户端对象被造出来
  了」；要证明路径，得有一次从真实入口进来、真实返回内容非空的验收（本次是从工作台界面拿到
  非空 `text`）。
- **跨层缺陷只能被端到端验收抓住。** 代理的体积上限、跨源白名单这类「中间那一段」，只有让真实
  浏览器带着真实 `Origin`、真实文件走一遍才会露出来。写测试的人知道自己要构造什么，用户不知道。

代价对比：两个缺陷的所有代码级门禁全程绿，而真实用户的第一分钟录音就失败。所以「能用了」这句话
的判据不是「接线完成」，而是**一次从用户入口出发的成功路径 + 一次注入后回到不可用的现场**。

### 三件运行态工具各自的边界

| 工具 | 位置与频率 | 覆盖 | 不覆盖 |
| --- | --- | --- | --- |
| 运行态体检器 `speechnexus-runtime-check` | 宿主手工跑；`--host-facts` 采样本机 kubeconfig/docker/`.runtime` | 六项检查；宿主侧能拿到 `image_parity`/`live_inventory` 的事实 | 不在集群内跑时 `image_parity`/`live_inventory` 只报 `host_only`；不含真集群演练 |
| `runtime-check` CronJob | 集群内 `*/7`，用发布镜像，`envFrom: runtime-check-env` | 四项库面检查（`quarantine`/`unsettled_leases`/`abandoned_judgments`/`generation_agreement`）加 `engine_reachability`（集群内到引擎 `/health` 一跳）；任一项 `unavailable` 或 `problem` 即退 3/1，Job 变 `Error` | 无 kubeconfig 与 docker，`image_parity`/`live_inventory` 恒 `host_only`；`engine_reachability` 只证明「集群 → 引擎 Service」这一跳，不证明网关 → 引擎的那一跳（后者由网关自报的 `/engine-reachability` 证明）；Service 实际选中的代次与网关地址的一致性由宿主侧 `check-engine-service.py` 判；不测浏览器与端口转发 |
| `deploy/cluster/image-inventory.json` + `verify-image-inventory.py --live` | 宿主手工跑；每行 = 一个（引用 × 运行时） | 批准摘要与运行态一致（containerd 取 Pod `imageID`，docker 取 `.Id`） | 不判断镜像是否**该**存在（该问题归 `image_parity`）；新增镜像要人工加行 |

### 取消对账读身份：四条注入

`abandoned_judgments` 的读身份（`sn_cancellation_debt_reader`）按「没配 / 配了读不到 / 配好 /
被降权」四种形态各自注入过一次，判据是退出码与状态一起看——「不可用」是诚实，「假装干净」不是：

| 注入 | 状态 | 退出码 |
| --- | --- | --- |
| `SPEECHNEXUS_READINESS_CANCELLATION_DSN` 没配 | `not_configured` | 0 |
| 配了但身份不存在（`password authentication failed`） | `unavailable` | 3 |
| 身份 + 声明面（`cancellation_debt_reader_grants`）就位 | `ok`，`exhausted` 计数与 `latest_judged_at_us` 可读 | 0 |
| `REVOKE SELECT` 账本列 | `unavailable`（`permission denied for table …`） | 3 |

只读身份要能证明自己只读：同一份 `cancellation_debt_reader_grants` 既给出读面，也要能在被降权时
如实退 3；恢复走声明面重放（`provision-roles.py --grants-only`），不是手写 `GRANT`。

另外两件事不在这些工具覆盖内，别指望它们替你发现：① 隔离释放的真集群演练（见四.①，只在真实隔离发生
时按手册处置）；② 授权面是否与本次迁移同批补齐（见下节「升级必做」）。

### 升级必做：新列/新表的授权要重放

本批镜像包含 `0073`（给取消账本加 `judged_at_us`）。只换镜像不重放授权时，取消对账 worker 每分钟失败：

```console
$ kubectl -n speechnexus logs job-cancellation-29933464-…
Job cancellation reconciliation unavailable.      # exit 1
$ # 根因：sn_job_dispatch 对 judged_at_us 只有 SELECT，没有 UPDATE
```

修法是重放声明面（`GRANT` 幂等，且 SQL 由仓库脚本渲染，不手写）：

```bash
# 集群内三 Job 角色（约 289 条 GRANT，含 judged_at_us 的 UPDATE）
uv run --all-packages python scripts/dev-env/provision-job-roles.py --print-statements |   kubectl -n speechnexus exec -i postgres-0 -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -q'
# 集群角色（隔离释放、网关、工作台等）
python3 deploy/cluster/provision-roles.py --grants-only     # SN_ADMIN_DSN 从 secret 注入
```

重放后同一分钟即恢复：`job-cancellation` 下一跑 `Completed`，`lastSuccessfulTime` 有值。
这就是「两面同 tag 还不够」的原因：**授权面也是发布面**。

### 发布当天修掉的三处

这三处都是「照文档做会失败」的真缺陷，发布当天在真实集群/宿主上暴露，同批修在这里：

1. **`--capture-host-facts` 读错版本文件**：它去 `.runtime/cluster/versions.env` 找 tag，而仓库里
   唯一取值点是 `deploy/cluster/versions.env`。于是每次真实采样都记 `versions_env: null`，
   `image_parity` 永远停在 `host_only`/`unavailable`——文档里那条宿主命令等于装饰。现在读唯一取值点，
   并有单测钉住「只放在 `.runtime/cluster` 下的文件不算采样」。
2. **把已结束的 Job Pod 当成在跑的实例**：`image_parity` 原来扫全部 Pod，发布后旧 tag 的
   `Succeeded` Pod 还在历史里，判据会红到历史过期为止。现在跳过 `Succeeded`/`Failed`：判据问的是
   「现在在跑什么」。
3. **算力面从来没被真正比对过**：采样只记了算力面**声明**（`compute.env`），没记**运行**的容器，
   `compute_containers_checked` 恒为 0。现在采样 `docker ps` 里跑着两个平台镜像族的容器，
   算力面停在旧 tag 会点名。

同名的一处语义修正：`not_configured` 与 `unavailable` 分开（见一）。集群没有接取消债务读身份，
这两个状态混用会让 CronJob 每 7 分钟红一次、永远红。
