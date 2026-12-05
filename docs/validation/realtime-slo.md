# 实时路径 SLO 表(冻结)

本表固定 #1097 实时路径的指标口径。`状态`列只有三种取值:`已实测`(有 commit、窗口与样本数)、
`未验证`(没有可复现实测,不得当成通过)、`未覆盖`(该路径未实现或不在首发范围)。首发数据库是
PostgreSQL;本表不声明任何非 PostgreSQL 目标的容量结论。

## 指标口径

| 指标 | 定义 | P50 | P95 | P99 | P99.9 | 窗口 | 样本数 | 失败率 | 状态 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 会话准入 | 从准入请求到 `admission_budget_grants` 提交 | — | — | — | — | 未定 | 0 | 未测 | 未验证 |
| 首轮 grant | 从准入到网关持有首个可用 credit | — | — | — | — | 未定 | 0 | 未测 | 未验证 |
| 低水位续租 | 续租 CAS 提交耗时 | — | — | — | — | 未定 | 0 | 未测 | 未验证 |
| TTS 首个完整非空 PCM 帧 | 首个可合成文本单元被 `commit` 或 `finish` 接受并冻结，至交付 transport 写出首帧。P95≤800 ms | — | — | — | — | 未定 | 0 | 未测 | 未验证 |
| ASR 首个有效预览 | 服务端接受构成最低识别窗的最后一个 PCM 样本，至实时网关写出首个有效预览。P95≤1000 ms | — | — | — | — | 未定 | 0 | 未测 | 未验证 |
| credit 饥饿 | 本地 credit 耗尽到背压生效的间隔 | — | — | — | — | 未定 | 0 | 未测 | 未验证 |
| 终态结算 | 从会话结束到 consumed 落库 | — | — | — | — | 未定 | 0 | 未测 | 未验证 |
| 双工竞争 | 双向同时会话下 realtime 与 batch 的等待分布 | — | — | — | — | 未定 | 0 | 未测 | 未验证 |

两项首输出指标按 [R-QUAL](../prd.md#r-qual) 在 1 路实时 ASR 与 1 路实时 TTS 同时运行时采集。
同一方向的起止点使用同一服务端单调时钟，关联原会话和阶段；记录配方与模型版本、最低识别窗、
提交节奏、语料、采样窗口、样本数和失败率。空输出、超时和拒绝按对应失败原因计数。
浏览器接收及 Worklet 消费耗时单列，VoiceDesign 的冷加载、热身、执行和回收影响独立记录。

### ASR 首预览采样

公开实时服务在 `info` 级别输出 `realtime_asr_first_preview`。启用 `asr_preview` 的每个开放段以公开 PCM 缓冲接受跨过
原准入识别窗的帧为起点，以同一进程完成首次非空 `nexus.transcription.hypothesis` 写出为终点。记录原会话、准入尝试、
预览提交、流 epoch 和段序号，以及 `window_samples`、`preview_samples`、`outcome` 和 `latency_ns`。
达到识别窗后因清空、提交或结束未能确认写出时，记录 `no_confirmed_write` 和空延迟。每段最多一条，日志只保存身份、计数和时间。

资格窗口从发起端登记计划进入识别窗的试次。用上述原身份关联成功采样，并将拒绝、超时、未确认写出或进程退出导致的缺测计入
失败率。模拟传输可验证采样锚点，目标 P95 使用受管真实引擎的 1+1 负载窗口。

### TTS 首帧采样

执行网关在 `info` 级别输出 `realtime_tts_first_pcm`，用 `operation_id`、`attempt_id`、`stream_epoch` 和 `submit_intent_id`
关联原调用与 talker 阶段。
起点为首次增加冻结文本水位的 `commit` 或 `finish` 取得 PostgreSQL 提交确认，终点为同一进程的私有 WebSocket
完成首个非空 PCM 帧的发送调用。`outcome=written` 记录 `latency_ns` 和 `frame_samples`，每条流仅记录首帧。
已确认冻结、首帧仍未确认写出即结束的流记录 `outcome=no_confirmed_write`、空延迟和 `frame_samples=0`。
追加文本与重放保持已有采样状态。

资格窗口按发起端样本清单核对网关记录。每次失败调用归入拒绝、超时、未确认写出或进程退出导致的缺测之一，
以全部已发起调用计算失败率。成功首帧用于延迟分位数。
公开 API 转发、客户端接收与播放各自采集，使用原调用身份关联。

### 双工资格窗口汇总

公开 API 在双工连接就绪后记录 `realtime_duplex_ready`。同一条记录关联目标部署、公开会话、两个公开 Operation、原准入
Operation、attempt、epoch 和预览、配音各自的提交身份。启用原配方的 `asr_preview` 才能取得提交前首预览。

每个试次使用新双工会话。发起端登记全部试次，向同一会话发送足以进入首窗的 PCM，并冻结首个可合成文本单元，记录两路在途的证据。
试次清单使用 UTC 窗口 `[window_start, window_end)`，每条记录填写 `trial_id`、`started_at` 和 `session_id`。
创建未取得会话 ID 时填 `null`。观测到拒绝、超时或连接错误时，可用 `failure` 记录 `rejected`、`timeout` 或
`connection_error`。窗口、模型与音色版本、镜像、语料和目标拓扑一同归档。

`window.json` 示例中的 ID 对应实际发起端记录。

```json
{
  "deployment_id": "speech-deployment",
  "window_start": "2026-12-03T02:00:00Z",
  "window_end": "2026-12-03T02:05:00Z",
  "trials": [
    {"trial_id": "1", "started_at": "2026-12-03T02:00:12Z", "session_id": "sess_example"},
    {"trial_id": "2", "started_at": "2026-12-03T02:00:38Z", "session_id": null, "failure": "rejected"}
  ]
}
```

从 API 和 Gateway 保存窗口内三类记录，每行保留 UTC 时间前缀，例如通过 `kubectl logs --timestamps` 采集。
日志汇总按原阶段取证，延迟直接采用各自进程的单调时钟差值。

```bash
python3 scripts/dev-env/summarize-realtime-first-output.py window.json api.log gateway.log
```

输出包含试次总数、同试次双路写出数 `paired_writes`，以及各方向的成功样本数、nearest-rank P95 和失败率。
ASR 使用开放段 0，TTS 使用首次非空 PCM；拒绝、缺测、身份不符及未确认写出均计入对应方向的失败数。
重复的相关观测或无效输入返回 `2`。无双路配对时仍输出统计并返回 `1`。现场资格判定使用 R-QUAL 阈值、实际同时在途的证据及模型版本。

## 故障窗口

| 场景 | 期望行为 | 状态 |
| --- | --- | --- |
| 数据库延迟抬升(< credit 余量) | 消费现有 credit,无输入 gap | 未验证 |
| 短断连 | 本地 credit 内继续,恢复后结算 | 未验证 |
| 主备切换窗口 | 探针代次/Schema 不符即拒绝授予,不超发 | 部分:代次复核有单点实测,切换窗口未验证 |

## 未覆盖项

- 目标实时引擎与目标浏览器设备的端到端联验待验收。本地 Chromium、正式服务与隔离 PostgreSQL 的合成媒体联验见
  [双机交付计划](../plans/2026-12-02-dual-host-voice-delivery.md)。
- 双工 + batch 的公平性只在账本层单点验证,没有并发压测分布。
- 数据库贡献与端到端延迟尚未分开采集;表内全部为 `—` 是「没有实测」,不是「达标」。

## 更新规则

跑出实测后,在同一 commit 内填入口径、窗口、样本数与失败率,把 `状态` 改成 `已实测`,并在
PR 里给出原始数据位置。没有新实测不得改状态,也不得用单次读数代替稳态。
