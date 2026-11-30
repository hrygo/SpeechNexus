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

- `exit 0`：被评估的检查都干净（`host_only` 不算问题）。
- `exit 1`：至少一条 `problems`，每条形如 `<检查名>: <点名对象与修复动作>`。
- `exit 3`：依赖读不到（缺身份、连不上库、列不存在）。**没有给结论**，先修依赖，
  不要当成平台故障。
- `exit 4`：用法错误。

## 二、六项结论与各自的判据

| 检查 | 它回答什么 | 判据来自（唯一实现） |
| --- | --- | --- |
| `quarantine` | 有没有槽位被「结果未知」的提交占着 | `quarantined_leases` / `quarantined_attempt_count` |
| `unsettled_leases` | 有没有超期 `reserved` 租约，重试也拿不到 | `lease_reconciliation_sql.candidate_rows` |
| `abandoned_judgments` | 系统停止重试了多少作业、最后一次是什么时候、有没有缺审计时刻 | `abandoned_judgments` + `judged_at_us` 不变量 |
| `image_parity` | 应用面 / 算力面 / `versions.env` 是否同 tag | `init-env.render_compute` |
| `generation_agreement` | 账本代次与节点已准备代次是否一致 | `engine_readiness.generation_agreement_rows` + `controller_head.generation_disagreement` |
| `live_inventory` | 运行态镜像摘要是否等于批准摘要 | `verify-image-inventory.verify` |

修复动作（`problems` 里会点名对象）：

- `quarantine` → `speechnexus-quarantine-release --check` 看形态，确认「这次提交结果未知且不会再有
  writer」后 `--confirm --operation <id>` 释放；释放只归还槽位，不改容量策略。
- `unsettled_leases` → 由 `lease-reconciler` 清收；持续出现查派发为什么到期还没被认领。
- `abandoned_judgments` → `missing_judged_at_us>0` 是账本缺审计时刻：`exhausted` 行必须有时刻
  （`0073` 加列、`0074` 补历史行）。时刻是**排程决定**，不是算力停止的证据，不释放槽位。
- `image_parity` → 重渲染算力面并 apply，或回退 `versions.env`；两面必须同 tag。
- `generation_agreement` → `speechnexus-adopt-generation`（方向永远是账本 → 节点）。
- `live_inventory` → 按 `repair` 换回批准镜像。

`image_parity` 与 `live_inventory` 的事实只在操作宿主上，集群内如实报 `host_only`。在宿主上跑：

```bash
python3 -m speechnexus_backend.runtime_check --capture-host-facts /tmp/host-facts.json \
  --expect-context <部署上下文> --repo-root .
python3 -m speechnexus_backend.runtime_check --host-facts /tmp/host-facts.json --repo-root .
```

`--expect-context` 必填：`kubectl` 的当前上下文决定 `live_inventory` 读哪个集群，不符时拒绝采样
且零写入（见三.③）。

## 三、演练（2026-11-30 在 megacube 集群与宿主上实测）

演练目的是证明本手册在真实拓扑上**可照抄**。三段的输出都是现场原文。

### ③ 错误上下文拒绝

宿主上 `kubectl config current-context` 为 `default`，请它按 `megacube` 采样：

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

### ① 隔离释放

集群当前**没有**可释放对象：readiness 报告 `quarantined_slots = 0`、`quarantined_attempts = 0`，
`admission_leases` 里没有 `quarantined` 行；`speechnexus-quarantine-release --check` 对任意
operation 都回 `refused: no unsettled lease for operation …`。要造出一条隔离租约只能中断一次真实
提交（结果未知），那是对生产做故障注入，**本轮没有做**，也没有直写 SQL 造行。

释放路径由真实 PG 上的集成用例覆盖（同一 CLI、同一 SQL）：

```console
$ SPEECHNEXUS_TEST_DATABASE_URL=… pytest tests/integration/test_quarantine_release.py -q
51 passed in 4.26s
```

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

往返途中还测出一个真实边界：revision id 第一次写成 `0074_cancellation_judged_backfill`
（33 字符），在真实库上撞 `StringDataRightTruncation: value too long for type character varying(32)`
——DDL 已执行、版本戳写不进去，整笔事务回滚（库仍停在 `0072`，列未出现，证明 DDL 是事务性的）。
`alembic_version.version_num` 的宽度是 32，现在由 `tests/ci/test_migration_revision_width.py` 守住。

### 收尾：集群内一次全绿

迁移后用同一份源码在集群内跑体检器（同一镜像 `speechnexus-python:45b808ae-r1`，源码只读挂载）：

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
| `runtime-check-env` Secret、`runtime-check` CronJob | 只做了 server dry-run，未落库 | 集群没有这两个对象 | 无需清理 |
| 宿主机 `/tmp/sn-rc`、`/tmp/sn-rc2`、`/tmp/*.yaml` | 演练用的源码与清单副本 | 待清（`rm -rf`，不含仓库内容） | 操作者随时可删 |

## 四、部署与回滚

CronJob 需要**本提交构建的镜像**：当前集群镜像不含 `speechnexus-runtime-check`，
`kubectl apply` 之前先完成镜像构建与 `k3s ctr images import`，并把 `versions.env` 的
`PYTHON_IMAGE` 一起推进；清单与 Secret 已通过 `kubectl apply --dry-run=server` 校验。

```bash
kubectl -n speechnexus apply -f .runtime/cluster/app-plane/runtime-check-env.yaml
kubectl -n speechnexus apply -f .runtime/cluster/app-plane/workers.yaml
```

回滚只删体检器，不触碰任何业务状态（schema 侧只有 `0073`/`0074` 两列/数据变更，见上表）：

```bash
kubectl -n speechnexus delete cronjob runtime-check
kubectl -n speechnexus delete job -l job-name=runtime-check
```