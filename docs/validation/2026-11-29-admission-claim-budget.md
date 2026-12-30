# 派发验收实测：准入到运行的时延、停摆恢复与认领预算（2026-11-29）

对象：`main@2c0d28cf` 上运行中的 MegaCube k3s 装配（应用面与数据面都在集群内）。本文件是过程记录，
保留 2026-11-29 02:09–02:20 UTC 的现场输出与口径（§2.1 补记同日 03:57 UTC 在 PR #1318 合入后的同口径复测）；
代码与配置的当前事实以仓库为准。

## 1. 口径与方法

- 全部时间取自数据库时钟（`speech_jobs.created_at_us`、`speech_job_events.occurred_at_us`、
  `submit_intents.dispatched_at_us`、`clock_timestamp()`），客户端时间只用于交叉核对，不参与判定。
- 「排队到运行」定义为 `第一条 state='running' 的事件时间 − speech_jobs.created_at_us`；
  「排队到派出」定义为 `submit_intents.dispatched_at_us − created_at_us`。两者都包含最多一个
  派发轮询周期，是**用户可见**的时延，不是数据库内部耗时。
- 环境：`speechnexus-python:675a5821-r1`（= `versions.env` 的 `PYTHON_IMAGE`），
  `engine_instances.instance-asr-1` 第 11 代 `ready`、`max_slots=1`，`workspace-default`
  `max_attempts=8`、`held_attempts=0`；派发参数取渲染出的默认值：
  `POLL_SECONDS=1`、`INTERVAL_SECONDS=5`、`LEASE_MS=30000`、`STORAGE_TIMEOUT_SECONDS=3`
  （`deploy/cluster/app-plane/render-config.py:422`–428）。
- 实验都走产品面：`POST /v1/nexus/jobs`（`kind=asr`、`model=model-asr-minimal`、既有
  `asr_input` 资产），没有手写 SQL 写路径；采样与核对用只读 SQL。

复现入口：

```bash
export KUBECONFIG=<指向 MegaCube k3s 的 kubeconfig>
# 产品面建 Job（在集群内 api Pod 里打 127.0.0.1:8000）
kubectl -n speechnexus exec api-<pod> -- python /tmp/create_only.py
# 只读核对（postgres Pod 上的 owner 角色）
kubectl -n speechnexus exec -i postgres-0 -- psql -U <owner> -d speechnexus -At -f - < query.sql
```

## 2. 判据一：空闲时排队到运行

18 个样本，逐个 Job 顺序提交（同一 workspace、同一引擎实例，单槽位），单位 ms：

```text
859  951  3284  5042  5087  5108  5134  5148  5152  5186  5216  5250
5256  5275  5283  5297  5344  5566
```

| 指标 | 值 |
| --- | --- |
| 样本数 | 18 |
| 最小 | 859 ms |
| 中位（p50） | 5169 ms |
| p90 | 5311 ms |
| p95 | 5377 ms |
| 最大 | 5566 ms |
| ≥ 5000 ms 的样本 | 15 / 18 |
| 排队到派出（同批样本） | 比「到运行」大 20–850 ms（派出即一次网关提交） |

**结论：按 #1250 原文的「空闲时 queued → running < 5 s」，本装配不达标。** 这不是执行慢：样本 1
（859 ms）与样本 13（951 ms）证明认领本身可以在 1 s 内完成，而 15 个样本落在 5.04–5.57 s 之间，
分布上界正好是「派发轮询间隔 5 s + 一个周期的认领/提交」。

根因是配置而不是代码：`run_dispatch_worker` 每轮之间 `wait_for(timeout=interval_seconds)`
（`backend/src/speechnexus_backend/job_dispatch_worker.py:72`），该值由
`SPEECHNEXUS_JOB_DISPATCH_INTERVAL_SECONDS=5` 提供（`deploy/cluster/app-plane/render-config.py:427`）；
`POLL_SECONDS=1` 只约束同一轮里对已认领执行的等待，不缩短排队时间。

两条可选处置，代价不同：

| 方案 | 效果 | 代价 |
| --- | --- | --- |
| 把 `INTERVAL_SECONDS` 改成 1–2 s | 上界降到约 1.2–2.6 s，< 5 s 判据有真实余量 | 认领轮次从 12 次/分升到 30–60 次/分；实测单轮约 0.26 s（claimed=0 时扫完整圈），CPU 与扫描量线性上升，仍在个位数百分比 |
| 保留 5 s，把判据改成「≤ 轮询间隔 + 1 s」（即当前 ≤ 6 s） | 零改动 | 用户可感知的最坏排队从「约 1 s」变成「约 5.5 s」，判据不再承诺 5 s |

### 2.1 PR #1318 调优后同口径复测（`INTERVAL_SECONDS=1`，2026-11-29 03:57 UTC）

处置落地：PR #1318 采用方案一，将 `SPEECHNEXUS_JOB_DISPATCH_INTERVAL_SECONDS` 默认值由 `5` 调为 `1`
（`deploy/cluster/app-plane/render-config.py:825`），不放宽 5 s 用户可感排队上限。镜像更新至
`speechnexus-python:45b808ae-r1` 后，在同一 MegaCube k3s 单槽位装配上以同一顺序提交脚本重跑 18 个样本
（数据库时钟，`queued → running`，单位 ms）：

```text
683  762  772  788  815  827  840  874  895  904  917  920
926  935  937  1000  1011  1038
```

| 指标 | 改后（`INTERVAL_SECONDS=1`） | 改前对照（`INTERVAL_SECONDS=5`） |
| --- | --- | --- |
| 样本数 | 18 | 18 |
| 最小 | 683 ms | 859 ms |
| 中位（p50） | 899.5 ms | 5169 ms |
| p90 | 1003 ms | 5311 ms |
| p95 | 1015 ms | 5377 ms |
| 最大 | 1038 ms | 5566 ms |
| ≥ 5000 ms 的样本 | **0 / 18** | 15 / 18 |
| 空闲单轮认领耗时 | mean 0.277 s / median 0.272 s | 约 0.24–0.29 s |
| 轮次间隔与频率 | mean 1.277 s（**47.0 轮/分**） | 5.24–5.29 s（12 轮/分） |

**复测结论：18 / 18 达标通过（最大 1038 ms，距 5000 ms 上限留有 4.8× 余量），单轮认领耗时无回退。**
同批复测观察到的两条独立容量现象已分别跟进与闭环：未知执行结果转入 `quarantined_slots` 的容量可观测性归
#1244 / #1273；认领后、网关提交前取消曾占住槽位的问题已由 #1235 / #1248 收口。

## 3. 判据二：停摆 60 s 后的恢复（注入即红）

注入：`kubectl -n speechnexus scale deploy/job-dispatch --replicas=0`，确认无派发 Pod，然后建 Job。

红侧（派发器不存在时同一条判据必须失败）：新建 Job 返回 `202`，`state=queued`；**64.2 s 后**
仍是 `pending`，`running` 事件 0 条、`submit_intents` 0 条。即判据测的是「派发器真的领了」，
而不是某个缓存或写入时打的时间戳。

绿侧（干净地扩回 1 副本）：Pod `creationTimestamp=02:12:48Z`、容器 `startedAt=02:12:49Z`，
该 Job 的判 `running` 事件发生在 `02:12:50.111Z`，同一轮的 batch 日志 `02:12:51.237Z`。
即从扩回副本到领走积压约 **2.1 s**（含冷启动），远小于 10 s；窗口内
`error_code='execution_deadline_expired'` 计数为 **0**，Job 最终 `succeeded`。

但同一条判据在**崩溃型恢复**上不成立：下文第 4 节的锁注入让派发进程以 `exit 1` 退出，
Kubernetes 用 CrashLoopBackOff 拉起，实测一个排队 Job 从创建到完成用了 **59 826 ms**
（其中约 40 s 花在退避重启窗口）。所以「停 60 s 后 10 s 内消化」只对**主动伸缩**成立；
对「进程异常退出」不成立，恢复时间由 kubelet 退避决定。

## 4. 判据三：认领事务预算与 `idle in transaction`

认领事务由调用方设置 `statement_timeout`（`backend/src/speechnexus_backend/speech/infrastructure/job_dispatch_postgres.py:464`，
取 `SPEECHNEXUS_JOB_DISPATCH_STORAGE_TIMEOUT_SECONDS=3`），因此单轮认领的硬上界是 3 s，
小于 #1234 要求的 `deadline/4 = 30 s`；正常路径的实测量级也远低于它：一次「认领 → 提交」的
batch 日志与判 running 事件相差 **1.1 s**（02:12:50.111Z → 02:12:51.237Z），空闲轮次间隔
5.24–5.29 s（含 5 s 固定等待，单轮约 0.24–0.29 s）。

`idle in transaction` 采样：在 6 个 Job 连续运行的窗口里每 0.2 s 一次、共 **300 个样本**，
`pg_stat_activity` 中 `usename LIKE 'sn_job_dispatch%'` 的最大会话数 1、
`state='idle in transaction'` 的最大值 **0**、`xact_start` 非空的最大事务年龄 0.000 s。
即「派发器不把事务挂在网络调用上」这一条成立。

注入（证明采样器能看见被阻塞的认领，也证明预算真的会被执行）：
`BEGIN; LOCK TABLE speech.coordination_jobs IN ACCESS EXCLUSIVE MODE; SELECT pg_sleep(45); COMMIT;`

- 采样器在 48 s 窗口里命中 **15 次** `wait_event_type='Lock'` 的派发会话——采样确实能看见阻塞；
- 每次被阻塞的认领在 3 s 的 `statement_timeout` 到点后中止，进程走
  `except Exception: parser.exit(1, "Job dispatch unavailable; no lease was claimed.\n")`
  （`backend/src/speechnexus_backend/job_dispatch_worker.py:133`）；
- 45 s 的锁窗口内 Pod **重启 4 次**（`kubectl get events` 的 BackOff 记录），锁释放后
  `02:16:45.598Z` 一轮领走并成功；此后保持在稳定轮询。

两个可复现的观察（不是本次注入独有）：

1. **任何一次认领异常都会结束进程**，恢复靠 kubelet 退避，期间积压不被消化；
   48 s 的锁窗口换来约 55 s 的派发空窗与一条 59.8 s 的 Job。
2. **致命路径把异常吞掉了**：`except Exception` 只打印一句固定文案，日志里看不到
   `statement_timeout`/锁等待的真实原因，只能从「有没有 batch 行」反推。

## 5. 判据汇总

| 判据 | 结果 | 证据 |
| --- | --- | --- |
| 空闲 queued → running < 5 s（#1250） | **通过**（PR #1318 `INTERVAL_SECONDS=1`）：18/18 < 5 s，min 683 ms、p50 899.5 ms、p95 1015 ms、max 1038 ms（改前 `5 s` 间隔为 p50 5169 ms、max 5566 ms、15/18 ≥ 5 s） | §2、§2.1 |
| 停派发 60 s 后积压不被消化（红侧） | 通过：64.2 s 后仍 `pending`，0 事件、0 意图 | §3 |
| 扩回副本后 10 s 内消化、无 `execution_deadline_expired`（绿侧） | 通过：约 2.1 s 领走，0 条 deadline 过期 | §3 |
| 认领 < deadline/4（#1234） | 通过：`statement_timeout=3 s` 硬上界，正常路径 1.1 s；注入下按 3 s 中止 | §4 |
| `sn_job_dispatch` 的 `idle in transaction` = 0（#1234） | 通过：300 样本最大 0 | §4 |
| 算力面无派发容器 | 通过：`docker ps` 无 `dispatch`，应用面 Deployment 唯一 | §3 前置核对 |

## 6. 未验证与限制

1. 单引擎实例、`max_slots=1`：样本是「一次一个」的顺序排队，没有覆盖并发认领的形状；
   `batch_size=8` 的批量收益本轮没有可测对象。
2. 冷缓存与引擎加载不在样本内：三条 job 都用已注册的第 11 代引擎，没有覆盖换代后的首个请求。
3. 恢复时间的两个数字口径不同：2.1 s 是「Pod 创建到认领」，59.8 s 是「Job 创建到终态」且跨了
   崩溃退避；不能相互替代。
4. 集群里存在一条 18 h 前遗留的 `running` Job（`job-4e178ad114eb4d55a1bd43a7fb26f635`，
   非本轮产生），`held_slots=0`、无租约，不影响本轮读数，但它是「桥接中断后容量不归还」的
   历史形态，收尾时应单独处理。
5. 采样最大事务年龄为 0 只说明「采样时刻没有长事务」，不是对全部事务的审计；
   §4 的 3 s 上界来自代码里的 `statement_timeout`，不是从样本中量出来的。
