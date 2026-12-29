---
title: "分册 05（WS-5）：可丢失唤醒总线、短锁 CAS 退避准入与版本化媒体管线"
status: active
version: "3.0.0"
date: 2026-12-28
updated: 2026-12-29
parent: "../2026-12-28-architecture-optimization-blueprint.md"
slices: "S4.2, S4.3"
---

# 分册 05（WS-5）：可丢失唤醒总线、短锁 CAS 退避准入与版本化媒体管线

所属总纲：[全局架构收敛与工程优化总纲](../2026-12-28-architecture-optimization-blueprint.md) · 配套决策：[ADR 0017](../../decisions/0017-architecture-convergence-and-runtime-simplification.md) · 关联实施切片：[S4.2](07-execution-playbook-and-rollback.md#s42)、[S4.3](07-execution-playbook-and-rollback.md#s43)

## 1. 现状诊断与根因

同步转写、同步 TTS、Job 派发器与公开 Job SSE 当前采用 `0.25s` 固定周期轮询数据库；双机并发测试中同工作区多路请求在 `speech.workspace_quotas` 单行 CAS 上曾发生未退避的 `version_conflict` 假 `503`；内部执行命令（`contracts/internal/execution-command.schema.json` 的 `$defs/ArtifactStorageReference`）尚未携带对象存储 `object_version_id` 且 `execution-gateway/src/speechnexus_gateway/application/execution_inputs.py` 的 `_reference(value)` 硬校验 6 键集合相等（见 [冻结执行输入](../../components/frozen-execution-inputs.md)）；长音频文件 ASR 尚缺跨切分点的采样交叠消重与有界说话人连续性追踪。

## 2. 目标架构与契约设计

### 2.1 两后端可丢失 `WakeupBus`（单进程 `inprocess` + K8s 多 Pod `pg_notify`）

- **非权威提交后通知端口与网关解耦**：在 `backend/src/speechnexus_backend/speech/application/wakeup.py` 定义非权威唤醒端口 `WakeupBus`（通道：`job_queued`、`job_event`、`exec_terminal`、`tts_slot_ready`），仅在 `speech` 平面权威数据库事务（含 `speech-api` 准入/排队、`speech/infrastructure/job_dispatch_postgres.py` 状态推进及 `workers/asr_settlement_worker.py`、`workers/tts_settlement_worker.py` 执行终态结算，保持 `execution-gateway` 与 `pg_notify` 完全解耦）`COMMIT` 成功后以 fire-and-forget 发送紧凑 JSON 水位提示 `{"ch": "<channel>", "id": "<entity_id>", "seq": <int>}`（UTF-8 长度 `<= 256` 字节，远低于 PG `NOTIFY` `8000` 字节上限）。
- **单进程与 K8s 多 Pod 部署装配**：首轮在 `runtimes/settings.py`（`wakeup_backend: Literal["inprocess", "pg_notify", "none"] = "inprocess"`）与 `composition/app.py` / `workers/` 装配两类实现：`inprocess` 用于单进程本地开发与单元测试（进程内有界 `asyncio.Event` 映射）；**K8s 多 Pod 生产部署（`deploy/cluster/app-plane/api.yaml` 与 `workers.yaml`）显式开启 `SPEECHNEXUS_WAKEUP_BACKEND=pg_notify`**（`infrastructure` 边缘适配器使用独立于 `portable-sql` 业务池的 1 条专用 `autocommit=True` 自重连监听连接执行 `LISTEN sn_wakeup`，实现跨 `speech-api`、`job-dispatch-worker` 与结算 Worker Pod 的低延迟唤醒；断连按 `1s -> 2s -> 5s -> 10s` 带抖动指数退避重连，重连成功后立即触发一次持久表扫描补偿断连窗口事件；切换非 PG 目标或排障时设 `SPEECHNEXUS_WAKEUP_BACKEND=none` 即可）。
- **固定 `2.5s` 持久保底轮询**：同步等待、派发与 SSE 的持久保底轮询间隔从 `0.25s` 放宽至固定 `2.5s`（零业务流量 `60s` 稳态采样窗口下空闲轮询 QPS 下降 `>= 85%`；开启 `pg_notify` 的跨 Pod 唤醒路径与单进程 `inprocess` 路径任务发现/事件唤醒间隔目标均为 `5–20 ms`，待目标硬件实测核验；当唤醒通知丢失或监听断开时，任务发现与终态通知轮询间隔回退至 `<= 2.5s`，不改变引擎自身推理执行时长）。

### 2.2 遵循 ADR 0016 的工作区配额高并发优化（禁用 `SUM` 实时推导，零新表碎片）

- **探针池配平与末尾纯算术段短锁**：配合 [分册 01：WS-1](01-ws1-db-pool-and-privilege-preflight.md) 将 `time-probe-pool` 扩容至与 `api-write-mux` 对齐（`max_size=4`），按 [可移植数据契约](../../architecture/database-portability.md) §7.1 在开启写事务前预取探针连接，将 `speech.workspace_quotas`（`max_attempts`、`held_attempts`、`quarantined_attempts`、`policy_revision`、`version`）的 `SELECT ... FOR UPDATE` + `UPDATE ... WHERE version = ?` 收紧至事务末尾纯算术段（设计目标单次持锁 `< 1.5 ms`，待目标硬件压测核验）。
- **四入口统一有界退避与 `CommitUnknownError` 保护**：提炼统一辅助函数 `run_with_cas_backoff(max_attempts=4, base_delay_ms=4, jitter_ms=6)`，覆盖文件同步 ASR、同步 TTS、异步 Job 创建、实时会话创建四个准入入口：仅在确认前次事务已完整 `rollback()`、原幂等键未落库且权威 `version` 前进时执行有界退避重试；若遇 `CommitUnknownError` 禁止重试写入，直接转原幂等身份查询恢复。

### 2.3 `$defs/ArtifactStorageReference.object_version_id` 先网关后生产端兼容演进与确定性交叠合并

- **覆盖全部 5 类引用命令的 `Expand-Gateway -> Expand-Producer -> Contract` 滚动顺序**：`contracts/internal/execution-command.schema.json` 中的 `$defs/ArtifactStorageReference`（当前 `additionalProperties: false`）同时被 `AsrCommand`、`VoiceCloneCommand`、`AlignmentCommand`、`TtsCommand`（`voice_material`）与 `VoiceValidationCommand` 引用，且 `execution-gateway/src/speechnexus_gateway/application/execution_inputs.py` 的 `_reference(value)` 校验精确 6 键集合。为保障滚动期零中断并兼容已落库在途 `v1.0.0` 命令重放，严格按三步推进：
  1. **Step 1（`Expand-Gateway`，先滚动升级 `execution-gateway`）**：在 `ArtifactStorageReference` 新增可选字段 `object_version_id`（`string | null`），运行 `make contracts-generate` 重生成 `packages/contracts` 派生绑定（含 `contract_digest.generated.ts` 与 `contract_digest.py`），并将网关 `execution_inputs.py` 的 `_reference(value)` 更新为**同时接受 6 键（无 `object_version_id` 或值为 `None` 的存量 `v1.0.0` 载荷）与 7 键（非空 `object_version_id` 字符串）**；当 `object_version_id` 非空时经 `GetObject(..., VersionId=object_version_id)` 精确读取并流式核验字节长度与 SHA-256，为空时走既有 HEAD 固定校验；
  2. **Step 2（`Expand-Producer`，网关全量就绪后再滚动升级 `speech-api` 与 `job-dispatch`）**：将生产端配置 `emit_object_version_id: bool = False` 切换为 `SPEECHNEXUS_EMIT_OBJECT_VERSION_ID=true`（紧急回退可置 `false` 而无需回滚网关），所有新签发命令（上传资产、克隆参考音频、自定义音色材料）强制要求桶开启 Versioning 且写入回执含非空 `version_id`，缺失即 fail-closed 拒绝签发；
  3. **Step 3（`Contract`，后续独立版本）**：待升级前遗留的无 `object_version_id` 在途命令排空归零后，再收紧 Schema 为必填非空字符串。
- **`OverlappedVadChunker`、`OverlapTranscriptMerger` 与 8 说话人余弦阈值状态机**：在 `packages/media`（`execution-gateway/pyproject.toml` 已声明 `speechnexus-media[audio]` 工作区依赖）实现带版本化配置对象 `ChunkingPolicy(strategy_version="vad_overlap_v1", max_chunk_seconds=25.0, overlap_seconds=1.5, max_speakers=8, speaker_cosine_threshold=0.72)` 的纯函数组件，经网关文件 ASR 管线（`file_asr_runtime.py` → `interfaces/file_asr_command.py` → `application/file_asr_audio.py` / `file_asr.py` / `file_asr_result.py`）接入并通过 `SPEECHNEXUS_ASR_CHUNKING_STRATEGY`（默认 `"vad_overlap_v1"`，可独立回切 `"vad_sequential_v0"`）控制：长句切分保留 `1.5s`（16 kHz 下精确 `24,000` 个源样本）前缀交叠窗；交叠合并先裁剪落在 `[chunk_b.start_sample, chunk_a.end_sample)` 交叠样本区间内的词/字片段，以归一化文本最长公共子序列（LCS 锚点 `>= 3` 个连续 token 或覆盖 `>= 0.4s` 交叠时长）对齐拼接点并保留距切分边界更远一侧的原始识别样本时间戳（无公共锚点时在交叠中点按静音谷值切分，**严禁按字数线性插值伪造时间戳**）；`SpeakerContinuityTracker` 维护最多 8 位说话人的 L2 归一化声纹质心滑窗，跨块余弦相似度 `>= 0.72` 时延续原匿名说话人标签，当相似度 `< 0.72`、模型状态重置或活跃说话人超出 8 人上限时，在 `packages/media` 合并片段内部返回结构中显式递增 `speaker_continuity_epoch`（不改变对外公开 HTTP/WS 响应契约形状）。

## 3. WS-5 验收判据与「注入即失败」反例

- **反例 1（唤醒全损保底轮询收敛）**：在集成测试中注入丢弃全部信号并随机抛错的测试替身 `BlackholeWakeupBus`，运行同步 ASR、同步 TTS 与异步 Job SSE 集成套件，全部任务在 `<= 2.5s` 保底轮询发现周期内正常推进完结且无租约泄漏。
- **反例 2（分层并发准入阈值与满额零超卖）**：在目标测试环境（单次持锁 `< 1.5 ms` 前提下）对 `speech.workspace_quotas.max_attempts = 16` 的同一工作区先打入 **16 路并发**混合准入请求，断言全部准入成功（`0` 路因 `version_conflict` 误返 `503`）；再打入 **24 路并发**请求，断言严格准入 16 路、其余 8 路返回 `429`，任务结束后 `held_attempts == 0`。
- **反例 3（6/7 键双向兼容、同 Key 覆盖隔离与合成交叠音频确定性验证）**：模拟对象存储返回空 `version_id` 时生产端立即 fail-closed 报错；网关同时通过 6 键 `v1.0.0` 重放载荷与 7 键新载荷解析，且同 `object_key` 覆盖写入 `v2` 后网关仍按冻结 `object_version_id` 精确读回 `v1`；使用跨 `25.0s` 边界的确定性合成测试音频（拼接已知采样偏移词元与 9 段正交合成声纹特征向量）断言交叠区零重字漏字、样本时间戳严格单调无插值且第 9 位说话人出现时内部 `speaker_continuity_epoch` 精确 `+1`。

[← 上一分册：WS-4 跨面代次投影与协调守护](04-ws4-cross-plane-control-and-reconciler.md) · [返回总纲](../2026-12-28-architecture-optimization-blueprint.md) · [查看 S4.2 / S4.3 实施规格](07-execution-playbook-and-rollback.md#s42) · [下一分册：WS-6 前端 Query 与契约按需分包 →](06-ws6-frontend-query-and-contracts.md)
