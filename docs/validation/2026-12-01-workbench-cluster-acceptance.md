# 工作台进集群后的首个端到端验收（2026-12-01）

对象：[#1314](https://github.com/hrygo/SpeechNexus/issues/1314)。目的不是「跑通一次」，而是把
「迁移 → 就绪 → 一次真实文件转写落库」的每一步做成可复现、可判红的事实。

环境：MegaCube k3s，命名空间 `speechnexus`，应用面镜像 `speechnexus-python:4e8bb0d0-r1`，
引擎 `engine-instance-asr-1-11`（`local/qwen3-asr-vllm:0.28.0-arm64`，bare Pod，实验全程未重启）。
时间：2026-12-01 10:05–10:19 UTC（本机 18:05–18:19 CST）。转写作业创建于 `1796120222339777` µs = `2026-12-01T10:17:02Z`。

## 一、迁移：Job `Complete`，`runtime_schema_revision` 等于代码期望值

集群上的 `workbench-migrate` Job 因 `ttlSecondsAfterFinished: 3600` 已被回收，故按同一镜像、
同一 `workbench-migrate-env` Secret、同一条命令重放一次（清单元数据与
`deploy/cluster/app-plane/workbench.yaml` 一致，仅换 Job 名）：

```console
$ kubectl -n speechnexus apply -f /tmp/migrate-job.yaml
job.batch/workbench-migrate-1314 created
$ kubectl -n speechnexus get job workbench-migrate-1314
NAME                     STATUS     COMPLETIONS   DURATION   AGE
workbench-migrate-1314   Complete   1/1           3s         6s
$ kubectl -n speechnexus logs job/workbench-migrate-1314
OK: workbench schema workbench already at revision 12
OK: granted the runtime surface to sn_workbench_runtime and the cleanup surface to sn_workbench_cleanup
OK: workbench migration verified (namespace, revision, runtime and cleanup surface)
```

期望值来自唯一实现点 `backend/src/speechnexus_backend/workbench/infrastructure/runtime_schema.py`
的 `SCHEMA_REVISION = 12`；集群里的行：

```console
$ psql -At -c "select revision from workbench.runtime_schema_revision"
12
```

结论：`12 == SCHEMA_REVISION`，**通过**。

## 二、服务：`workbench-api` 1/1 且探针路径 200

`workbench-api` Deployment 的 readiness/liveness 探针路径是 `/v1/workbench/status`（不是
`/readyz`；该进程没有 `/readyz` 路由，实测返回 404，此处以清单声明的探针路径为准）：

```console
$ kubectl -n speechnexus get deploy workbench-api -o jsonpath='{.status.readyReplicas}/{.spec.replicas}'
1/1
$ kubectl -n speechnexus exec <workbench-api pod> -- python -c "…GET /v1/workbench/status…"
/v1/workbench/status 200 {"object":"nexus.workbench_status","workbench_enabled":true,"llm_enabled":false,…}
```

同一响应里的能力表是本轮最重要的发现之一：

```json
[{"name": "transcription", "status": "disabled"},
 {"name": "meeting_minutes", "status": "disabled"},
 {"name": "assistant", "status": "disabled"},
 {"name": "teleprompter", "status": "available"},
 {"name": "audiobook_export", "status": "disabled"}]
```

结论：**进程就绪通过**；但工作台自己声明 `transcription` 是 `disabled`——它今天没有转写入口
（详见第四节）。

## 三、一次真实文件转写：文本非空且落库

音频：`scripts/dev-env/acceptance-audio/speech-sample-en.wav`（macOS `say` 合成语音，16 kHz
单声道 16-bit，7.33 s，238 540 B；生成脚本与来源许可见同目录 `make-speech-sample.sh`）。

入口：语音底座的公开协议（`POST /v1/nexus/assets` 上传 → `POST /v1/nexus/jobs` 创建 → 轮询 →
取制品），全程不直连引擎、不碰私有表。

```console
$ python /tmp/client.py model-asr-minimal /tmp/speech-ref.wav
upload 201 {"id":"asset-82b0fefd90fa45c48553bd016f25e551",…,"purpose":"asr_input","status":"ready","media_type":"audio/wav","bytes":238540,…}
create 202 {"id":"job-21a8f41b2ee14abe8b591237668fe2a9","kind":"asr","status":"queued",…}
state succeeded after 3 s
job {"id": "job-21a8f41b2ee14abe8b591237668fe2a9", "status": "succeeded",
     "artifacts": [{"artifact_id": "artifact-d0d66155d46ab3d65f96e7d09a5957fd709e57f55108e489",
                    "kind": "transcript", "media_type": "application/json", "bytes": 167,
                    "sha256": "sha256:558e6cdd…"}]}
artifact transcript 200 167 {"text":"The first paragraph describes how the system admits a job, and the second paragraph explains what happens when the engine is unreachable.","duration_ms":7327}
```

落库与四投影（同一时刻读取）：

```console
$ psql -At
job-21a8f41b2ee14abe8b591237668fe2a9|succeeded|1796120222339777
unreleased_leases|0
held_slots|0
quarantined_slots|0
held_attempts|0
```

`duration_ms = 7327` 与输入时长 7.33 s 对齐；文本与 `say` 的原句**逐字一致**。

### 判据注入：换成静音，这条必须红

同样是公开入口，只把音频换成 3 s 静音：

```console
$ python /tmp/client.py model-asr-minimal /tmp/silence.wav
state succeeded after 2 s
artifact transcript 200 30 {"text":"","duration_ms":3000}
```

文本为空——说明「文本非空」这条判据**能红**，不是写死的绿灯。它同时解释了 2026-11-30 那批
「引擎故障演练」为什么打空：合成正弦音被 VAD 判成无语音，执行从不发出引擎调用（见
[五类故障演练](2026-12-01-cluster-fault-drills.md) §2.2 的更正）。

## 四、这一轮改变了 #1314 的第三条

Issue 里写的是「一次真实文件转写经**工作台入口**到语音底座」。实测结果是：工作台今天**没有**
转写入口，它自己在 `/v1/workbench/status` 里就写着 `transcription: disabled`；工作台对语音底座
的唯一消费路径是渲染单元（`workbench/infrastructure/public_speech_render_jobs.py` 向
`/v1/nexus/jobs` 发 TTS/渲染类作业），没有音频转写。

所以本轮按两种口径都记账：

| 口径 | 结论 |
| --- | --- |
| 语音底座公开入口的真实文件转写 | **通过**：200、文本非空且逐字一致、`speech_jobs` 终态 `succeeded`、四投影全零 |
| 「经工作台入口」 | **不成立**（而且不是缺陷）：工作台的能力表明确声明 `transcription: disabled`，没有可走的路由 |

下一步的选择（需要产品口径决定，不在本轮夹带）：① 把 #1314 的第三条改成「经语音底座公开入口」，
工作台只验就绪；或 ② 等工作台的转写入口（会议/稿件）实现后再补一条真正的工作台端到端。本轮按
①记录事实，不把底座入口冒充成工作台入口。

## 五、未验证与下一步

- 迁移 Job 的**注入**（把 Job 指向旧镜像 tag → 必须失败）本轮没重做；它依赖镜像仓库里有一个
  旧 tag 可用，属发布面动作（#1290 已修好占位符，历史红已记录）。
- `/v1/workbench/status` 的**注入**（停协调库连通 → 非 200）：本轮未做，未验证。
- 需求矩阵 U-* 行的事实补充：按[计划索引](../../plans/README.md)的刷新流程与快照同批提交，本轮
  未改矩阵，只落这份过程记录。
- 三个「四投影」判据来自 `speech.engine_instances` / `speech.admission_leases` /
  `speech.workspace_quotas`；验收后 `runtime-check` 的库面四项同时为 `ok`（见
  [运行态体检](../operations/runtime-health.md)）。