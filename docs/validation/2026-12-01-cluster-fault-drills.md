# 集群故障演练：五类注入的注入面、系统反应与恢复（2026-12-01）

对象：MegaCube k3s 上的 `speechnexus` namespace（应用面、数据面、算力网关都在集群或同主机上），
镜像 `speechnexus-python:4e8bb0d0-r1`。本文件是过程记录，保留 2026-12-01 08:25–09:00 UTC 的现场
输出；代码与配置的当前事实以仓库为准。

演练的问题清单与要开的 issue：[#1344](https://github.com/hrygo/SpeechNexus/issues/1344)、
[#1345](https://github.com/hrygo/SpeechNexus/issues/1345)、
[#1346](https://github.com/hrygo/SpeechNexus/issues/1346)。

## 1. 口径

- 每类故障**只碰一次注入**，注入点是「为这次演练新建的作业」，即一次 `POST /v1/nexus/assets`
  + `POST /v1/nexus/jobs`（`kind=asr`、`model=model-asr-minimal`、合成音频），不碰既有业务数据。
- 三段证据固定为：注入命令 → 系统反应（用户可见 HTTP 码 / 作业状态 / 数据库事实）→ 恢复
  （注入撤销 + 作业终态 + 容量归零）。
- 时间与状态取自数据库（`speech.speech_jobs.state`、`admission_leases`、
  `engine_instances.held_slots/quarantined_slots`）；用户可见状态取自集群内对
  `GET /v1/nexus/jobs/{id}` 的调用。采样脚本在 api Pod 内运行，命令见每节。
- 演练前基线（08:25:48Z）：`held_slots 0`、`quarantined_slots 0`、`quarantined_leases 0`、
  `reserved_leases 0`。

演练用的一次性对象：

```bash
# 上传 2 s 合成音（16 kHz/mono/16-bit）并建一个作业；打印 job_id
kubectl -n speechnexus exec <api-pod> -c api -- python /tmp/drill-client.py newjob
# 读作业（用户视角）
kubectl -n speechnexus exec <api-pod> -c api -- python /tmp/drill-client.py status <job_id>
```

## 2. 五类故障

### 2.1 网关重启（注入在 `running` 之后 1 s 内）

```text
08:32:43  before   held_slots 0  quarantined_slots 0  quarantined_leases 0
08:32:45  created  job-ac8c00463f90445bbc5d99b3d616b5b1
08:32:46  pre-inject   GET /v1/nexus/jobs/… → 200  status=running
08:32:46  inject       docker restart speechnexus-cluster-compute-gateway-1   rc=0
08:32:46  read-under-fault  GET → 200  status=running（作业没有被改判）
08:33:19  watch      db_state=succeeded
08:33:20  final      attempts 1  lease_states released  held_slots 0  单条 artifact
```

系统反应：执行网关停机 33 s 期间作业保持 `running`，既没有判 `failed`，也没有释放容量。
恢复：网关自身重启完成；同一 `attempt` 收敛到 `succeeded`，只产出一条制品。

### 2.2 执行中引擎被杀 —— **本类没能在集群上造出来**

结论见 [#1344](https://github.com/hrygo/SpeechNexus/issues/1344)。五条注入尝试都没能让引擎调用
失败（作业都以 1 次尝试 `succeeded`、`quarantined_leases` 全程 0）：

| 注入 | 时刻 | 观测 |
| --- | --- | --- |
| `docker stop` 宿主 `engine-shim` 容器 | 08:36:41 | 作业 08:36:46 `succeeded`；`/health` 仍 200 |
| 引擎容器整棵进程树 `SIGSTOP` | 08:40:05 | 作业 08:40:51 `succeeded`；`ps` 可见 `T` 状态但 `/health` 仍 200 |
| 删 `engine-asr-1` Service | 08:53:37 | 作业 08:53:41 `succeeded` |
| `NetworkPolicy` 拒绝引擎入站 | 08:56:09 | pod→pod 探测仍 200，策略未生效 |
| 宿主 `iptables -I OUTPUT -d 10.42.0.117 --dport 18190 -j DROP` | 08:58:09 | 宿主探测 `blocked`，作业 08:58:18 仍 `succeeded` |

**这五条当时被读成「注入点改不到执行路径」，这个读数在 2026-12-01 09:38–09:47 UTC 的追查里被推翻了。**
现场事实是：

- 网关的受控端点文件写着 `address=127.0.0.1, port=18190`，宿主该端口由 `engine-shim` 转发到
  `engine-asr-1` 的 ClusterIP（`ss -ltnp` 与 shim 的 `SPEECHNEXUS_ENGINE_SHIM_TARGET` 互证）。
  也就是说 shim 与 Service **在声明路径上**，没有被旁路。
- 演练用的合成正弦音被 Silero VAD 判成**无语音**：执行产生空转写（`{"text": ""}`），
  **整个过程不发引擎调用**——引擎日志里除了就绪探针与会话里的 `/v1/audio/transcriptions` 探针，
  没有任何 file-ASR 的 `/v1/*` POST。所以这五条注入打的是一条根本没走引擎的路径。
- 换成 110 s 音频（3.52 MB，VAD 能切段）后仍是「提交后 2 s 内 `succeeded`」，执行窗口远短于
  人手注入的反应时间。

结论改成两条：**本类需要一次真正经过引擎的执行（真实语音输入）+ 与执行窗口匹配的注入方式，
今天两者都还没有**；「引擎不可达」的注入点与观测方案见 #1344。本类仍然**保留空口**：
不伪造 `quarantined` 租约、不手改账本。

### 2.3 数据面短暂不可用（`postgres-0` 删除并自动重建）

```text
08:33:25  before   slots 0  quarantined 0
08:33:26  created  job-6657ce8a1a664d7d9c3b878c137fba7c
08:33:28  inject   kubectl -n speechnexus delete pod postgres-0   rc=0
08:33:28  read-under-fault   GET /v1/nexus/jobs/… → 503（数据库不可用，API 直接拒答）
08:33:30  watch    db_state=pending
08:33:48  watch    db_state=running
08:34:52  watch    db_state=succeeded
08:34:53  final    attempts 1  lease_states released  held_slots 0
```

系统反应：读路径在数据库不可用期间返回 503（不是 500，也不是假装成功的旧数据）；作业本身留在
`pending`，没有因为数据面抖动被判失败。恢复：StatefulSet 重建 pod 后作业按原身份继续并完成。

**演练另外暴露**：恢复后的第一笔写请求仍吃了一次 503（连接池把已判 `[BAD]` 的连接交给了业务语句），
同一请求重试即成功 —— [#1345](https://github.com/hrygo/SpeechNexus/issues/1345)。

### 2.4 API 重启（注入在作业已 `queued` 时）

```text
08:32:23  before   slots 0  quarantined 0
08:32:24  created  job-dc9eecb2ddef45c6aaf72e56bd01f9dc
08:32:25  pre-inject   GET → 200  status=queued
08:32:25  inject   kubectl -n speechnexus rollout restart deploy/api   rc=0
08:32:25  read-under-fault   GET → 200  status=succeeded（旧 Pod 仍在服务）
08:32:36  watch    db_state=succeeded（此后读请求由新 Pod 完成）
08:32:37  final    attempts 1  lease_states released  held_slots 0  单条 artifact
```

系统反应：滚动重启期间旧 Pod 继续服务，客户端没有看到连接失败；新 Pod 起来后同一 job id 的
文档、事件与制品仍可读（无需客户端重建作业）。恢复：`rollout restart` 自己完成。

### 2.5 派发 worker 中断（注入在 `running` 之后）

```text
08:35:33  before   slots 0  quarantined 0
08:35:35  created  job-8fc6dab1c0924e54bd173408905a2fcd
08:35:36  pre-inject   GET → 200  status=running
08:35:37  inject   kubectl -n speechnexus delete pod -l app=job-dispatch   rc=0
08:35:37  read-under-fault   GET → 200  status=running
08:36:08  watch    db_state=succeeded
08:36:08  final    attempts 1  lease_states released  held_slots 0  单条 artifact
```

系统反应：派发 worker 被删后作业没有判失败、没有出现第二个 `attempt` 行；恢复后由新 worker
按原 `attempt` 收敛到 `succeeded`。

## 3. 隔离释放：仍然不可造（本类维持原判）

演练里 `quarantined_leases`、`quarantined_slots` 全程为 0 —— 五次引擎侧注入没有一次把提交推进到
「结果未知」，因此没有合法对象可释放。**没有**为了凑一条记录直写 SQL 插隔离行（那会让之后
`--confirm` 的判断建立在伪造事实上）。

释放 CLI 的拒绝路径照旧可验（同一命令、真库、真身份）：

```text
$ speechnexus-quarantine-release --check --operation job-1384eb5bdd114de5a096d84d25aa6566
refused: no unsettled lease for operation job-1384eb5bdd114de5a096d84d25aa6566
$ speechnexus-quarantine-release --check --operation job-0000000000000000000000000000dead
refused: no unsettled lease for operation job-0000000000000000000000000000dead
```

释放路径本身仍由真 PG 上的集成用例覆盖（`tests/integration/test_quarantine_release.py`）；
集群侧等 #1344 提供注入点后再补一次真演练。

## 4. 放弃判定回放（复查）

`0074` 之后账本里 8 条 `last_outcome='exhausted'` 的历史行都有 `judged_at_us`，槽位没有因此被占：

```json
{"check":"abandoned_judgments","status":"ok","problems":[],
 "facts":{"adoption_command":"speechnexus-adopt-generation","exhausted":8,
          "latest_judged_at_us":1795924899804044,"missing_judged_at_us":0}}
```

本次演练新建的作业里没有一个走到 `exhausted`（都是 1 次尝试成功），所以本节是**回放**既有
8 行，不是新造；这与「`exhausted` 与持有容量互斥」（#1033）一致。

## 5. 错误上下文拒绝（重跑留证）

宿主 kubectl 的当前上下文已是 `docker-desktop`（不是本手册旧例里的 `megacube`）：

```console
$ kubectl config current-context
docker-desktop
$ python3 deploy/images/verify-image-inventory.py --live --expect-context megacube
refusing --live: kubectl's current context is 'docker-desktop', not the expected 'megacube';
nothing was observed. Run `kubectl config use-context megacube` first, or pass the context
this kubeconfig really points at.
$ echo $?
2
```

零写入：命令在校验上下文之前就退出，没有调用 `docker`/`kubectl` 的观测分支。

**演练暴露的另一件事**：这个校验器不在操作主机的检出里（megacube 的 `~/SpeechNexus` 停在
旧提交，`deploy/images/verify-image-inventory.py` 不存在），照抄手册命令会得到
`can't open file`。要么把脚本随部署产物一起放上去，要么在手册里写明「校验器在当前检出里跑，
操作主机只跑 `runtime-check`」。

## 6. 演练终态

注入全部撤销（`iptables -D` 已执行、`NetworkPolicy` 已删、Service 由备份清单 `apply` 回来、
引擎进程 `-CONT`、shim 重启、CronJob 化的 checker 作业删除）后：

```json
{"checks":[
 {"check":"quarantine","status":"ok","problems":[],"facts":{"quarantined_attempts":0,"quarantined_leases":0,"quarantined_slots":0}},
 {"check":"unsettled_leases","status":"ok","problems":[],"facts":{"eligible":0,"limit":256,"reserved_slots":0,"truncated":false}},
 {"check":"abandoned_judgments","status":"ok","problems":[],"facts":{"exhausted":8,"latest_judged_at_us":1795924899804044,"missing_judged_at_us":0}},
 {"check":"generation_agreement","status":"ok","problems":[],"facts":{"ready_instances":1,"disagreements":0}},
 {"check":"image_parity","status":"host_only","problems":[]},
 {"check":"live_inventory","status":"host_only","problems":[]}],
 "event":"runtime_check","problems":[],"schema":1}
$ echo $?
0
```

真实转写（同一 api Pod，`POST /v1/audio/transcriptions`，2 s 合成音）：

```text
STATUS 200 {"text": "", "usage": {"type": "duration", "seconds": 2.0}}
```

文本为空是因为输入是合成音，不是静音失败：同一条路径在演练前（08:25）与所有注入撤销后都给
200，`usage.duration` 等于上传时长。

## 7. 演练暴露的问题清单

| # | 事实 | 处置 |
| --- | --- | --- |
| 1 | 引擎不可达这类演练打不到引擎：合成音被 VAD 判成无语音（零引擎调用），执行窗口又只有 1–2 秒；追查后确认 shim 与 Service 都在声明路径上（见 2.2 的更正） | [#1344](https://github.com/hrygo/SpeechNexus/issues/1344) |
| 2 | `postgres` 重启恢复后第一笔写请求 503（连接池把 `[BAD]` 连接交给业务语句） | [#1345](https://github.com/hrygo/SpeechNexus/issues/1345) |
| 3 | 资产上传在 120 s 边界上错误码不一致（120 s 413、121 s 422） | [#1346](https://github.com/hrygo/SpeechNexus/issues/1346) |
| 4 | 手册里 `--expect-context megacube` 与操作主机真实上下文（`docker-desktop`）不符 | 本次更新手册 |
| 5 | 校验器不在操作主机的检出里，照抄命令报 `can't open file` | 本次更新手册，并在 #1344 的恢复入口里一并考虑制品分发 |
| 6 | 在 api Pod 里直接跑 `speechnexus-runtime-check` 会得到 `abandoned_judgments: not_configured`（该 Pod 没有 `SPEECHNEXUS_READINESS_CANCELLATION_DSN`，只有 CronJob 的 secret 有） | 本次更新手册：集群侧体检走 CronJob |
| 7 | 执行窗口约 1–2 s，人手注入无法落进「执行中」；本记录的 D1/D4/D5 注入点都在提交后 0.3–1 s 内 | 本次更新手册：这类注入只能证明「故障期间的提交不丢不假绿」，不能证明「执行中被杀」 |

## 8. 残留与清理

- 演练产生的作业（`job-ac8c…`、`job-6657…`、`job-dc9e…`、`job-8fc6…` 及若干以同一 2 s 合成音
  提交的作业）都正常 `succeeded`、`attempts=1`、`lease released`、单条制品；它们留在开发环境的
  账本里作为本次证据，没有删除（删除会同时删掉证据）。
- 宿主 `/tmp` 下的演练脚本（`drill.py`、`drill-client.py`、`drill-engine*.py`、合成 wav）在演练
  结束后清理；`engine-asr-1` Service 由 `kubectl get service … -o yaml` 的备份清单 `apply` 回来。
