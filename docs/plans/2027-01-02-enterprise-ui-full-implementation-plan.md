# SpeechNexus · 声枢 — 100% 按设计稿实现系统的全栈实施方案

> **方案基线与工程边界声明**
> 1. **视觉 Token 与设计规范基线已合入主干（PR #1396）**：[tokens.json](../../web/shared/src/tokens/tokens.json)、[styles.css](../../web/shared/src/ui/styles.css)、[speechnexus-ui-detailed-design.md](../design/speechnexus-ui-detailed-design.md) 与 [ui-ux-design-framework-and-tokens.md](../design/ui-ux-design-framework-and-tokens.md) 已完成明亮企业浅色（`#f5f8fc` / `#ffffff`）+ 双强调色（结构蓝 `#003584` + 温润声学琥珀 `#d97706`）+ Slate 深色伴随主题与 27 项通用 `--nexus-*` Token 基线；完整双端视觉画布托管于 [Stitch Design Canvas (`11376010570401154176`)](https://stitch.google.com/projects/11376010570401154176)。
> 2. **架构收敛 Phase 1–3 已合入主干（`S1.1`–`S3.3b`）**：单事务角色多路复用池 `RoleScopedPool`、[role_grants.json](../../backend/src/speechnexus_backend/speech/infrastructure/role_grants.json) 批量权限预检、动态代次投影、双副本 `speechnexus-reconciler`、物理拆分的 `realtime-gateway` 与后端四平面目录已就位。本方案与 [全局架构收敛总纲](2026-12-28-architecture-optimization-blueprint.md) 的 Phase 4（`S4.1`–`S4.4`，特别是 [WS-6 前端 Query 与契约按需分包](2026-12-28-architecture-optimization/06-ws6-frontend-query-and-contracts.md)）无缝衔接、零返工。
> 3. **「100% 按设计稿实现」的工程定义**：不仅在视觉布局、配色、字阶、跨平台键帽、高密度 SVG 声学/遥测原语与响应式断点（`1440×1024` 基准 / `< 1280px` 抽屉检查器 / `< 1024px` 折叠图标轨）上 100% 还原全部 **15 屏（管理端 6 屏 + 工作台 9 屏）与 12 项公共组件**，而且每一块图表、电平、波形、声学预检指标、SLO 热力带与版本回滚操作均由**真实机器契约、PostgreSQL 权威读模型或确定性媒体/WebAudio 算子**驱动——严守零伪造随机数遥测、零外网 CDN 资源、首屏仅 `GET /v1/nexus/version`、未启用可选依赖诚实退化为 `ready | contract | planned` 或 `missing` 的架构铁律。

---

## 1. 现状差距全景审计（Current Baseline vs. 100% Target Design）

对照当前 `main` 代码与目标 15 屏设计稿，差距集中在以下 5 个正交维度：

| 维度 | 当前 `main` 现状 | 100% 设计稿目标形态 | 必须补齐的工程底座 |
| --- | --- | --- | --- |
| **应用外壳与导航范式** | [app-shell.tsx](../../web/shared/src/ui/app-shell.tsx) 为单列 Hero + 3 张静态卡片占位外壳；[web/admin/src/App.tsx](../../web/admin/src/App.tsx) 将 4 个面板纵向平铺单页；[web/workbench/src/App.tsx](../../web/workbench/src/App.tsx) 用 11 个平面按钮切换并残留 `books/`、`teleprompter/` 与独立 `deletions/` 一级页 | **`56px` 顶栏 + `224px` 分色侧栏（含底部常驻状态卡）+ 自适应自然流主舞台 + `304px–356px` 可收放右侧检查器 + 工作台 `48px` 常驻试听传输坞 + `Ctrl K` 全局命令面板**；移除非企业级独立入口 | `web/shared` 三栏 `WorkstationShell`、`CommandPalette`、`ThemeController`、双端 URL 路由与 `<DeletionPreflightDrawer />` 收敛 |
| **高可视化原语库** | 以原生表单与文字段落为主，缺少图表与声学交互控件 | **12 项内联 SVG / AudioWorklet 可视化原语**（KPI 趋势微图、显存三段环形仪表、对称拖拽声波、14 柱实时 VU 电平、几何声波头像、三档模型卡、多说话人重叠 DAW 轨、切句对比条、四候选三维特征卡、深曜石 >14:1 悬浮字幕带、30 天 SLO 热力带、侧栏状态卡） | 按 [web/AGENTS.md](../../web/AGENTS.md) 边界分层沉淀至 `web/shared`、`web/admin`、`web/workbench` |
| **管理端可观测性与运维编排读源** | [admin-openapi.yaml](../../contracts/admin-openapi.yaml) 已有工作区、预设修订、模型绑定、实例、资源池、隔离租约释放与基础诊断探针 | `03` 屏四区域集群拓扑与节点显存/温度快照、`04` 屏 6 项黄金信号 + 5 流水线 P50/P95/P99 分位延迟 + 月度 SLO 错误预算热力带、`05` 屏三档模型组合与平滑排水、`06` 屏近 7 日分类用量与满额削峰、`08` 屏四态漏斗与 4 步对账检查器 | PG 低基数聚合桶表（`telemetry_minute_rollups` / `slo_daily_windows` / `usage_daily_rollups`）与探活过滤中间件 + 契约读接口 |
| **声学健康预检与音色生命周期** | [audio-inspection.schema.json](../../contracts/internal/audio-inspection.schema.json) 仅返回基础解码参数；[voice-resource.schema.json](../../contracts/voice-resource.schema.json) 尚不支持 4 候选批次三维特征与音色默认版本回滚 | `13` 屏 **4 宫格声学健康预检（SNR / 真峰值 dBTP / RT60 / 有效人声占比）**与静音裁剪区间；`12` 屏 **单批次 4 候选（含温暖度/明亮度/节奏感与 `seed`）**；`14` 屏 **不可变版本时间轴与 `v2 → v1` 指针无损回滚** | `packages/media` 确定性声学分析算子（`acoustic_health.py`、`acoustic_profile.py`）与 `speech` 音色家族指针激活事务 |
| **工作台创作与会议协作闭环** | 已有基础文件转写/配音/实时流/会议封存/助手草稿，但缺精修与联动能力 | `10` 屏词级低置信过滤/口语词隐藏/交叉发言警示/声纹相似度合并/词级入词典；`11` 屏段落积木式配音台（多音字/停顿/重音 + 单段 Take + WAV/MP3/M4A + SRT 导出）；`15`/`16` 屏会中速记夹入纪要、说话人占比、议题章节与原声摘录；`17` 屏双源溯源引用 + VAD 共振球打断 + 一键送配音台 | 扩展 `speech-openapi.yaml` `nexus` 命名空间与 `workbench-openapi.yaml`，复用既有 `render_units`/`export_worker` 恢复内核并退役旧 UI |

---

## 2. 总体全栈架构与四条设计落地铁律

```mermaid
flowchart TD
  subgraph UI["前端双端工作站（15 屏 + 12 项可视化原语）"]
    Admin["平台管理中心 /admin（03–08 共 6 屏）"]
    WB["智能语音工作台 /workbench（09–17 共 9 屏）"]
  end

  subgraph Shared["web/shared 共享底座（严格同语义复用）"]
    Shell["WorkstationShell（56px 顶栏 + 224px 侧栏 + 抽屉检查器 + Ctrl K）"]
    Query["TanStack Query + useDurableEventStream 单调水位 SSE + useCasMutation"]
    Primitives["共享视觉原语（01–05 / 08 / 11 / 12）与 --nexus-* 亮暗 Token"]
  end

  subgraph Contracts["权威机器契约层（packages/contracts）"]
    CSub["34 子路径导出 + 独立动态分块 Ajv 校验器（零根入口同步解析）"]
  end

  subgraph Services["独立业务平面与网关（ADR 0017 四平面架构）"]
    SpeechAPI["speech-api（公开语音 + 管理读模型 + 可观测聚合）"]
    RTGW["realtime-gateway（实时双工 WebSocket + 文本流控）"]
    WBAPI["workbench-api（创作总览 / 分段配音 / 会议纪要 / 内网助手）"]
    Reconciler["speechnexus-reconciler（双副本选主 + 遥测日桶归并 + 租约对账）"]
  end

  subgraph Data["唯一权威与确定性媒体层"]
    PG["PostgreSQL（业务表 + telemetry_minute_rollups + slo_daily_windows + role_grants.json）"]
    Wakeup["WakeupBus（pg_notify 可丢失唤醒 + 2.5s 保底轮询）"]
    MinIO["受控版本化对象存储（输入干声 / 峰值概览 / 成品音频与 SRT）"]
    Media["packages/media（CPU Silero VAD / acoustic_health / acoustic_profile / speaker_continuity）"]
  end

  Admin --> Shell
  WB --> Shell
  Admin --> Query
  WB --> Query
  Admin --> Primitives
  WB --> Primitives
  Shell --> CSub
  Query --> CSub
  CSub --> SpeechAPI
  CSub --> RTGW
  CSub --> WBAPI
  SpeechAPI --> PG
  SpeechAPI --> Wakeup
  SpeechAPI --> MinIO
  SpeechAPI --> Media
  RTGW --> PG
  WBAPI --> PG
  WBAPI --> SpeechAPI
  Reconciler --> PG
```

### 四条不可妥协的工程落地铁律

1. **契约先行，单源派生（Contract-First & Single Source of Truth）**：任何新增字段、错误码或路由必须先按 [contracts/AGENTS.md](../../contracts/AGENTS.md) 冻结 OpenAPI / JSON Schema，生成 Python 模型、TypeScript 子路径绑定与按需分块校验器，并同批更新 [role_grants.json](../../backend/src/speechnexus_backend/speech/infrastructure/role_grants.json) 与路由错误码双向一致检查（`check-route-conformance.py`）。
2. **PostgreSQL 唯一权威下的低基数可观测性（Zero Second State Authority）**：不引入 Prometheus 或 ClickHouse 作为前端运行前置依赖。在 `speech` 平面以有界分钟桶表 `speech.telemetry_minute_rollups`（保留 7 天）和日级 SLO 窗口表 `speech.slo_daily_windows`（保留 90 天）汇总网关真实结算延迟（`ttft_ms`、`engine_exec_ms`、`audio_duration_ms`）与业务终态；采集入口硬过滤 `/healthz`、`/readyz`、`/v1/nexus/version` 探活流量；无采样窗口显式返回 `"missing"`，严禁补 `100%` 或 `Math.random()`。
3. **跨包职责严明与实时音频热路径物理隔离（[web/AGENTS.md](../../web/AGENTS.md) + `WS-6`）**：
   - `web/shared` **仅**放双端同语义稳定组件与设计 Token；管理端专有拓扑/三档模型卡留在 `web/admin`，工作台专有多轨 DAW、音色候选卡、悬浮字幕带与分段配音编排留在 `web/workbench`；工作台仅经公开语音协议消费底座，绝不共写 `speech` 表。
   - `24 kHz` 麦克风采集、PCM 环形缓冲、`LiveVUMeter14` 实时峰值与声学共振球 VAD 包络保留在 `AudioWorklet` + `RealtimeSessionController` 中，通过 `requestAnimationFrame` 直接驱动 DOM/CSS 变量，**顶层 React 树零音频帧重渲染**。
4. **首屏零多余业务请求与三态诚实退化**：任意路由首屏仅允许 `ContractIdentityAlert` 发起一次 `GET /v1/nexus/version`；业务读源随用户进入具体视图或显式操作按需触发；当可选依赖（硬件 GPU 传感器或默认关闭的内网 LLM）未启用时，面板诚实展示 `contract` / `planned` / `unavailable` 状态与配置说明，绝不以假数据填充。

---

## 3. 机器契约与后端 / 媒体管线补齐方案（Layer 1 & Layer 2）

### 3.1 管理端契约与后端读模型扩展（[admin-openapi.yaml](../../contracts/admin-openapi.yaml) → `backend/.../speech/`）

| 支撑屏幕 | 新增 / 扩展契约端点 | 核心 Schema 与语义 | 后端存储 / 角色 / 算子落点 |
| --- | --- | --- | --- |
| `03` 运行总览与拓扑 | `GET /v1/nexus/admin/topology` | `ClusterTopologySnapshot`：4 区域（接入网关、控制面 `speech-api`/`realtime-gateway`/`workbench`、受管计算节点与实例池、PG 与对象存储见证 `storage_witness`），含活跃并发槽位、显存预算/声明值及可选控制器上报的 `observed_vram_mb` / `gpu_temp_celsius`（无硬件探针返回 `null` + `telemetry_source: "unobserved"`） | 只读角色 `sn_admin_reader` 聚合 `runtime_instance_heads`、`engine_instances`、`resource_pools`、`storage_witness` 与控制器最近有界观测回执；公共投影不含内部 DSN 或凭据 |
| `04` 运行监控与可观测性 | `GET /v1/nexus/admin/observability/summary`<br>`GET /v1/nexus/admin/observability/timeseries` | `ObservabilitySummary`（`window=1h\|24h\|7d\|30d`）：6 项黄金信号（当前活跃租约并发、真实业务 QPM、ASR RTF P50/P95、TTS TTFT P50/P95、真实业务成功率、自动重试/自愈计数）、5 条流水线（Sync ASR / Async File ASR / Sync TTS / Voice Design-Clone / Realtime）P50/P95/P99 分位延迟矩阵、月度 SLO 错误预算剩余百分比、30 天可用性与请求量日桶数组（状态 `ok\|degraded\|breach\|missing`）；`ObservabilityTimeseries` 返回对齐时间轴的双轴并发与延迟序列 | 新增迁移创建 `speech.telemetry_minute_rollups`（按 `bucket_minute, pipeline_kind` 存计数、音频时长与固定分桶延迟直方图）与 `speech.slo_daily_windows`，由 `speechnexus-reconciler` 周期归并与清理；同批登记 `role_grants.json` |
| `05` 模型组合与节点绑定 | `GET /v1/nexus/admin/model-tier-combos`<br>`POST /v1/nexus/admin/model-tier-combos/{tier}/activations`<br>`POST /v1/nexus/admin/model-instances/{instance_id}/generations/{generation}/drains` | `ModelTierCombo`（`tier: fast\|quality\|reference`）：关联 ASR/TTS/VAD 已批准 `ModelBindingRevision` 及来自 `QualificationReport` / `CapacityManifest` 的实测 RTF、TTFT、自然度与显存预算；档位激活与实例排水均强制携带 `Idempotency-Key` 与期望修订号，排水复用内部网关 `drainEngineInstance` 并在途租约归零前保持 `draining` | `speech/application/model_catalog.py`、`binding_lifecycle.py`、`runtime_intents.py`；拒绝切换至未取得完整资格报告的组合 |
| `06` 工作区与算力预算池 | `GET /v1/nexus/workspaces/{workspace_id}/usage-summary`<br>`PATCH /v1/nexus/workspaces/{workspace_id}/quota-policy` | 返回工作区 `max_concurrent_attempts`、`held_slots`、`quarantined_slots`、`overflow_policy: queue_with_backoff\|reject_immediately` 及近 7 日按 `asr_minutes` / `tts_characters` / `voice_jobs` 聚合的日用量堆叠序列 | `speech.workspace_quotas` + `speech.usage_daily_rollups`（与计量结算同事务累加），受 `sn_workspace_writer` / `sn_admin_reader` 权限边界保护 |
| `08` 任务队列与异常恢复 | `GET /v1/nexus/admin/jobs/funnel` | 返回当前筛选条件下 `queued`、`running`、`reconciling_unknown`（含隔离租约与未决提交意图）、`terminal_24h` 四态精确计数；配合既有 `/v1/nexus/jobs`、`/v1/nexus/operations/{id}` 与 `releaseQuarantinedAdmissionLease` 驱动右侧 4 步对账流程 | `speech/infrastructure/public_jobs_postgres.py` + `leases_postgres.py` 只读聚合；结果未知态严禁直接触发新执行，仅开放对账、核验停止证据与隔离预算释放 |

### 3.2 语音底座与媒体声学契约扩展（[speech-openapi.yaml](../../contracts/speech-openapi.yaml) + [voice-resource.schema.json](../../contracts/voice-resource.schema.json)）

| 支撑屏幕 | 新增 / 扩展契约端点 | 核心 Schema 与语义 | 后端 / 媒体管线落点 |
| --- | --- | --- | --- |
| `07` 场景预设与发音词典 | `GET /v1/nexus/pronunciation-sets/{pronunciation_id}/sync-status`<br>`POST /v1/nexus/profiles/pause-split-preview` | 查询发音词典修订在活跃网关/计算节点的生效水位（含各节点同步耗时 `synced_within_ms`）；对短音频按候选 `vad_pause_threshold_ms` 运行确定性 CPU Silero VAD 切句并返回 `segments[{start_ms, end_ms, pause_after_ms}]` 供处理前后试听对比 | `packages/media` CPU VAD 切段器 + `speech/application/pronunciation_documents.py` |
| `10` 录音转写与多轨校对 | `TranscriptionResult.nexus` 扩展 | 不改变 OpenAI 标准 `text`/`segments`/`words` 语义，在 `nexus` 命名空间补充：`words[].confidence`、`words[].is_filler`（口语词确定性规则标注）、`overlap_warnings[{start_ms, end_ms, speakers}]`（交叉重叠发言区间）、`speaker_merge_suggestions[{from_speaker, to_speaker, cosine_similarity}]` 及多级降采样 `waveform_peaks` 概览 | `execution-gateway` 文件 ASR 结果组装器 + `packages/media/speaker_continuity.py` |
| `12` 音色设计工坊 | `POST /v1/nexus/voice-designs` 扩展 `candidate_count` (`1..4`) 与 `VoiceCandidate` | 单次设计草稿修订支持产出最多 4 个独立 `seed` 候选 `candidates[{candidate_id, seed, preview_artifact_id, acoustic_profile: {warmth, brightness, pace}, tags}]`；支持选中候选微调提示词、用全新业务句做 A/B 泛化复验（`createVoicePreview`）并验证发布为不可变 `v1` | `packages/media/acoustic_profile.py`（从候选 PCM 确定性计算频谱质心→明亮度、低频谐波能量比→温暖度、音节包络率→节奏感）+ `speech/application/voice_drafts.py` |
| `13` 音色克隆工坊 | `POST /v1/nexus/assets/{asset_id}/acoustic-preflight`<br>`POST /v1/nexus/voice-clones` 扩展 `trim_range_ms` 与 `consent_attestation` | 对干声资产执行确定性 4 宫格声学健康预检：`snr_db`（信噪比，`>= 25 dB`）、`peak_dbtp`（4× 过采样真峰值，`<= -1.0 dBTP` 防削波）、`rt60_s`（混响衰减估计，`<= 0.40 s`）、`speech_ratio`（VAD 有效人声占比，`>= 75%`）及建议首尾静音裁剪边界 `[suggested_start_ms, suggested_end_ms]`；克隆提交持久化裁剪边界与本人授权确认记录 | `asset-inspector` / `packages/media/acoustic_health.py` + `speech/application/voice_drafts.py`（削波超标或无授权确认时拒绝准入） |
| `14` 共享音色库 | `GET /v2/nexus/voices`<br>`POST /v1/nexus/voices/{voice_id}/revisions/{revision}/activations` | 音色画像列表补充来源类型（内置/设计/克隆）、适用场景标签、实测首包延迟/自然度摘要与历史不可变 `VoiceRevision` 时间轴；支持将 `active_revision` 指针在已发布版本（如 `v2 → v1`）间原子无损回滚（CAS 校验 `expected_active_revision`） | `speech.voice_families` 活跃版本指针事务 + `role_grants.json` 列级授权 |

### 3.3 工作台业务契约扩展与遗留模块收敛（[workbench-openapi.yaml](../../contracts/workbench-openapi.yaml) → `backend/.../workbench/`）

| 支撑屏幕 | 新增 / 演进契约端点 | 核心 Schema 与语义 | 后端落点与遗留收敛策略 |
| --- | --- | --- | --- |
| `09` 创作总览与作品库 | `GET /v1/workbench/overview` | 聚合最近活跃作品卡片（转写校对稿、分段配音作品、归档会议纪要）、近 7 日团队创作趋势统计与常用共享音色快捷索引 | `workbench/application/listings.py` 只读聚合（音色经公开语音协议读取，零 `speech` 表直连） |
| `11` 配音台（分段精修） | `/v1/workbench/projects/{project_id}/dubbing-scripts`<br>`/v1/workbench/dubbing-scripts/{script_id}/segments`<br>`/v1/workbench/dubbing-segments/{segment_id}/takes`<br>`/v1/workbench/dubbing-scripts/{script_id}/exports` | 企业级**两层扁平分段配音模型**：脚本由多张段落积木卡构成，每段支持多音字注音 `phoneme_overrides[{span, pinyin}]`、停顿 `pause_after_ms`、重音 `emphasis_spans` 及独立音色/语速/韵律稳定度；单段重渲染产出不可变 `Take`；导出复用 `S3.2` `workbench.export_jobs` 桶锁 Worker，同步交付 `WAV / MP3 / M4A` 成品与精确时码 `.srt` | 复用既有 `render_units` 与 `export_worker` 的幂等/CAS/恢复核心；**WebUI 彻底移除 `web/workbench/src/books/` 与 `web/workbench/src/teleprompter/`**，后端旧 `/books` 与 `/teleprompter` 路由先标 `deprecated: true` 保持契约平滑过渡 |
| `15` 实时字幕 & `16` 会议助手 | `GET /v1/workbench/projects/{project_id}/meetings`<br>`POST /v1/workbench/meetings/{meeting_id}/bookmarks`<br>扩展 `MeetingMinutesResult` | `15` 屏会中一键「标重点 / 记待办」实时写入 `workbench.meeting_bookmarks`（绑定毫秒时码与定稿句 ID）；封存后纪要输出 `speaker_shares[]`（由转写时间戳精确统计，LLM 关闭时仍 100% 可用）、`chapters[{title, start_ms, end_ms}]`、`decisions[{summary, timestamp_ms}]`、`action_items[{id, text, assignee_label, checked, timestamp_ms}]`（支持勾选状态 PATCH）、`risks[]` 及 `verbatim_quotes[{text, speaker, start_ms, end_ms}]` | `workbench/application/meetings.py` + `minutes.py`；内网 LLM 关闭时完整保留说话人占比、议题章节轴、速记夹与原声摘录，智能摘要区诚实标 `planned`/`disabled` |
| `17` 内网智能语音问答 | 扩展 `POST /v1/workbench/projects/{project_id}/assistant-turns`<br>`POST /v1/workbench/assistant-turns/{turn_id}/dubbing-handoff` | 支持勾选限定内网知识源范围 `knowledge_scopes[]`（项目转写稿、封存纪要、发音词典规范，严禁客户端传任意外部 URL）；响应带双源引用 `citations[]`；`dubbing-handoff` 一键将回复正文与音色转为 `11` 屏配音台草稿 | `workbench/application/assistant.py` + `llm.py`（播报期用户开口 VAD `barge-in` 立即调 `cancelAssistantTurn` 中止在途合成） |
| 内容删除能力收敛 | 复用 `/v1/workbench/deletion-plans`、`/v1/workbench/deletions`、`/v1/nexus/deletion-plans` | **取消 `DeletionHost` 独立一级页**，收敛为 `09` 作品库与 `14` 共享音色库右侧检查器内的 `<DeletionPreflightDrawer />` | 完整保留版本/摘要固定预检、影响确认与删除账本回执，不削弱任何合规语义 |

---

## 4. 三栏工作站外壳与 12 项高可视化公共组件工程规范（Layer 3）

### 4.1 共享查询底座与工作站外壳（`web/shared`）

- **`web/shared/src/query/`（对齐 `WS-6` / `S4.4`）**：
  - `queryKeys.ts`：锁定 `"@tanstack/react-query": 5.66.0`，统一五元组键 `[deploymentScope, workspaceId, resourceDomain, resourceId, pinnedRevision ?? "head"] as const`。
  - `useDurableEventStream.ts`：封装 75 秒字节活性看门狗、2/5/10 秒退避、`Last-Event-ID` 续读、`online`/`visibilitychange` 唤醒及 `(revision, last_applied_event_seq)` 单调水位守卫（阻止慢速 HTTP `GET` 回滚较新的 SSE 增量状态，零自动重发 `POST`）。
  - `useCasMutation.ts`：强制携带 `expected_revision` / `Idempotency-Key`，对准入、发布、切换与取消禁用未确认版本乐观更新。
- **`web/shared/src/ui/shell/`**：
  - `WorkstationShell.tsx`：`56px` 顶栏（`BrandMark`、双端切换胶囊 `/workbench` ↔ `/admin`、内网与共享部署徽章、`<search>` 检索触发器、`Alt I` 右侧检查器开关、`light/dark/system` 主题切换器）+ `224px` 左侧导航栏（3px 结构蓝/声学琥珀激活竖条、`aria-current="page"`、`< 1024px` 折叠为 `56px` 图标轨、底部插槽承载 `SidebarStatusCard`）+ 自适应自然流主舞台 + `304px–356px` 右侧检查器（`< 1280px` 转为带焦点陷阱的无障碍抽屉）+ 底部 `48px` 传输坞插槽。首屏仅挂载 `ContractIdentityAlert` 发一次 `GET /v1/nexus/version`。
  - `CommandPalette.tsx` & `Kbd.tsx`：`Ctrl K` 模糊跳转 15 屏与快捷动作，跨平台纯 ASCII 实体键帽（`Ctrl K`、`Alt I`、`Ctrl Enter`、`Space`、`J / L`、`E`、`Tab`）。
  - `ThemeController.ts`：同步 `document.documentElement.dataset.theme` 与 `<meta name="theme-color">`，100% 兼容 `pages.a11y.spec.mjs` 全部 4 种亮暗主题组合断言。
  - `DeletionPreflightDrawer.tsx`：版本/摘要固定预检与范围确认抽屉，供 `09` 作品库与 `14` 共享音色库复用。

### 4.2 12 项高可视化公共组件实现与包归属矩阵

所有视觉组件 100% 采用内联语义 `<svg>` + `--nexus-*` CSS 变量着色（零重型第三方图表库、零裸 hex 字面量以通过 `validate-design-tokens.mjs`）：

| 序号 | 组件名 | 归属包路径 | 渲染与性能边界 | 无障碍与 `contract`/`missing` 空态契约 |
| --- | --- | --- | --- | --- |
| `01` | `EnterpriseMetricCard` | `web/shared/src/ui/telemetry/EnterpriseMetricCard.tsx` | `tabular-nums` 大号 KPI + 趋势徽章 + 内联 SVG 面积/柱状微图 + SLO 阈值虚线 | `<figure>` + `<figcaption>` + SVG `<title>`；无读源时渲染确定性灰阶基线与 `contract` 状态说明 |
| `02` | `VRAMBudgetGauge` | `web/shared/src/ui/telemetry/VRAMBudgetGauge.tsx` | SVG 环形仪表 + 实测/声明/预算三段式显存标尺 + 排水动画（遵守 `prefers-reduced-motion`） | `role="meter"` + `aria-valuenow` / `aria-valuetext`；硬件未观测时仅标预算与声明，`observed` 显示「未采集」 |
| `03` | `WaveformScrubber` | `web/shared/src/ui/acoustic/WaveformScrubber.tsx` | 消费服务端/本地峰值概览，单条对称镜像 SVG `<path>` + 拖拽播放头 + 可选首尾琥珀裁剪手柄 | `role="slider"`，支持 `Space` 播停、`J / L` ±3 秒与左右方向键微调，高对比 `:focus-visible` 焦点环 |
| `04` | `LiveVUMeter14` | `web/shared/src/ui/acoustic/LiveVUMeter14.tsx` | 接驳 `AudioWorkletNode.port`，经 `requestAnimationFrame` 直接操作 14 柱 `transform: scaleY()` 与 dBTP 削波红灯，React 顶层零重渲染 | `role="meter"` 低频节流更新 `aria-valuetext`；未拾音时全柱静默归零 |
| `05` | `VoicePersonaAvatar` | `web/shared/src/ui/acoustic/VoicePersonaAvatar.tsx` | 由 `voiceId` 确定性哈希映射至 6 组受控 `--nexus-*` 色系的同心声波纯 SVG 头像，零外网图片 | 装饰态 `aria-hidden="true"`，独立态带 `role="img"` 与音色名称 `aria-label` |
| `06` | `ModelTierComboCard` | `web/admin/src/components/ModelTierComboCard.tsx` | 极速（`--nexus-tier-fast`）/ 品质（`--nexus-primary`）/ 参考（`--nexus-tier-ref`）三档组合指标对比卡与原子切换按钮 | 未获资格报告的档位走两层禁用控件守卫（展示禁用 + handler 早退） |
| `07` | `SpeakerDAWTrack` | `web/workbench/src/components/SpeakerDAWTrack.tsx` | 多说话人分色（`--speaker-1..4`）时间轴轨 + 交叉重叠发言琥珀警示标 + 声纹合并按钮 | 键盘可遍历各分段区间并回车定位播放，重叠警示具显式文字说明 |
| `08` | `PauseSplitVisualizer` | `web/shared/src/ui/acoustic/PauseSplitVisualizer.tsx` | 静音停顿阈值切句可视化预览条，支持「处理前 / 处理后」非破坏性切换试听 | 提供 `aria-pressed` 对比切换与明确切点毫秒读数 |
| `09` | `CandidateAuditionCard` | `web/workbench/src/components/CandidateAuditionCard.tsx` | 音色设计候选听审卡：温暖度/明亮度/节奏感三维微进度条、`seed` 徽章、声波试听、「以此微调 / 加入 A/B 对比」 | 每条维度带 `role="meter"` 与数值标注；生成中显示确定性排队/执行阶段而非伪进度条 |
| `10` | `FloatingCaptionBand` | `web/workbench/src/components/FloatingCaptionBand.tsx` | `.nexus-caption-glass`（`rgba(15, 23, 42, 0.95)` >14:1 对比度），纯白定稿词 + 暖琥珀实时推测流；Chromium 优先弹出 Document Picture-in-Picture 桌面置顶浮窗并注入同源样式，受限环境自动降级为页内置顶浮窗 | `aria-live="polite"` 仅播报定稿增量防读屏刷屏；支持字号缩放与置顶锁定 |
| `11` | `AvailabilityHeatStrip` | `web/shared/src/ui/telemetry/AvailabilityHeatStrip.tsx` | 月度 SLO 错误预算消耗进度条 + 30 天可用性与流量柱状热力带 | 无采样日显式渲染斜纹 `missing` 图例与文本提示，不按 100% 补齐 |
| `12` | `SidebarStatusCard` | `web/shared/src/ui/shell/SidebarStatusCard.tsx` | 侧栏底部 2 行常驻状态卡（管理端：引擎档位与活跃并发；工作台：服务就绪与迷你拾音电平） | 绑定只读状态查询，断连时显式标「状态未知」而非沿用陈旧绿灯 |
| 辅 | `ClusterTopologyDiagram` / `TransportDock` | `web/admin/src/components/ClusterTopologyDiagram.tsx`<br>`web/workbench/src/components/TransportDock.tsx` | 4 区域集群节点拓扑图（HTML/CSS Grid 标签叠加 + SVG 连线，杜绝文本与状态胶囊重叠）；工作台底部 `48px` 常驻试听坞（`-3s / Space / +3s`、声波进度、时码、音量、`0.75x–2.0x` 倍速、延迟胶囊） | 全量图标按钮含 `aria-label`，全视口零横向溢出 |

---

## 5. 双端 15 屏逐屏 100% 还原实施清单（Layer 4）

### 5.1 平台管理中心 `/admin`（6 屏，结构蓝 `#003584` 主导）

| 屏号 | 路由与入口模块 | 消费契约操作 ID | 核心布局与 100% 还原要点 |
| --- | --- | --- | --- |
| **`03`** | `/admin/overview`<br>`web/admin/src/pages/OverviewTopologyPage.tsx` | `getAdminTopology`、`getDiagnostics`、`getWorkbenchStatusV2` | 顶部 4 张 `EnterpriseMetricCard` + 中央 4 区域 `ClusterTopologyDiagram`（接入网关 → 语音底座/工作台 → 计算节点 → PG/对象存储，零文本重叠）+ 节点 `VRAMBudgetGauge` 与温度条 + 右侧检查器展示内网合规自检与存储见证快照 |
| **`04`** | `/admin/observability`<br>`web/admin/src/pages/ObservabilityPage.tsx` | `getObservabilitySummary`、`getObservabilityTimeseries`、`listAuditEvents` | `1h / 24h / 7d / 30d` 时间窗切换 + `2×3` 六项黄金信号卡 + 统一时间轴双轴并发/延迟 SVG 图 + 5 流水线 P50/P95/P99 分位延迟矩阵 + 底部 `AvailabilityHeatStrip`（月度 SLO 错误预算与 30 天热力带）+ 右侧检查器展示自动自愈与隔离审计事件流 |
| **`05`** | `/admin/models`<br>`web/admin/src/pages/ModelBindingsPage.tsx` | `listModelTierCombos`、`activateModelTierCombo`、`listModelBindings`、`listModelInstances`、`drainModelInstance`、`getQualificationReport`、`getCapacityManifest` | 极速/品质/参考三档 `ModelTierComboCard` 同屏对比与原子激活 + 受管常驻/按需推理实例表（`<th scope="col">`）+ 平滑排水保护条（在途租约归零前禁止强退）+ 右侧检查器展示资格报告、容量清单与参数默认快照 |
| **`06`** | `/admin/workspaces`<br>`web/admin/src/pages/WorkspacesBudgetPage.tsx` | `listWorkspaces`、`createWorkspace`、`updateWorkspace`、`getWorkspaceUsageSummary`、`updateWorkspaceQuotaPolicy`、`listResourcePools` | 顶部 3 枚全平台容量 `VRAMBudgetGauge` + 活跃团队工作区配额消耗表 + 右侧检查器展示近 7 日转写/配音堆叠柱图与满额削峰策略 CAS 表单 |
| **`07`** | `/admin/profiles`<br>`web/admin/src/pages/ProfilesLexiconPage.tsx` | `listPublishedProfiles`、`createProfileRevision`、`publishProfileRevision`、`activatePublishedProfileRevision`、`previewPauseSplit`、`listPronunciationSets`、`createPronunciationRevision`、`getPronunciationSyncStatus` | 业务场景预设卡片组 + `PauseSplitVisualizer` 静音切句降噪处理前后对比试听 + 高频多音字/专有名词纠偏试听卡网格 + 右侧检查器展示不可变修订发布/回滚与计算节点热同步水位 |
| **`08`** | `/admin/tasks`<br>`web/admin/src/pages/TaskRecoveryPage.tsx` | `getAdminJobsFunnel`、`listJobs`、`getJob`、`streamJobEvents`、`cancelJob`、`retryJob`、`getOperation`、`releaseQuarantinedAdmissionLease` | 顶部 4 态漏斗卡 + 单调水位 SSE 驱动的任务分片队列表 + 右侧 **4 步安全恢复对账检查器**（① 冻结盲目重跑 → ② 查询原节点执行水位 → ③ 核验停止与释放双证据 → ④ 释放隔离预算或以新幂等键派生重试） |

### 5.2 智能语音工作台 `/workbench`（9 屏，结构蓝骨架 + 温润声学琥珀 `#d97706` 创作强调）

| 屏号 | 路由与入口模块 | 消费契约操作 ID | 核心布局与 100% 还原要点 |
| --- | --- | --- | --- |
| **`09`** | `/workbench/overview`<br>`web/workbench/src/pages/OverviewProjectsPage.tsx` | `getWorkbenchOverview`、`listProjects`、`createProject`、`listVoices`、`workbenchCreateDeletionPlan` | 4 个高频创作快捷入口 + 3 项周度效率趋势卡 + **紧凑 `2×3` 六卡活跃作品网格**（自然内容流高度，零底部空白拉伸）+ 常用共享音色即时试听带 + 右侧检查器含作品版本历史与 `<DeletionPreflightDrawer />` |
| **`10`** | `/workbench/asr`<br>`web/workbench/src/pages/FileAsrPage.tsx` | `uploadAsset`、`createJob`、`streamJobEvents`、`createTranscript`、`createTranscriptRevision`、`createPronunciationRevision` | 72 柱 `WaveformScrubber` + 3 轨分色 `SpeakerDAWTrack`（含交叉发言警示标）+ 校对工具栏（`仅看低置信度`、`隐藏口语词`、`顺滑成稿 / 逐字原貌`）+ 词级点击定位、`E` 逐字编辑、`Tab` 跳下一低置信词、选中词一键入发音词典 + 右侧声纹高相似度合并建议与键盘校对速查卡 |
| **`11`** | `/workbench/tts`<br>`web/workbench/src/pages/DubbingStudioPage.tsx` | `listDubbingScripts`、`createDubbingScript`、`updateDubbingSegment`、`createSegmentTake`、`createDubbingExport`、`streamExportEvents`、`downloadDubbingExport` | 左侧历史配音作品与 Take 列表 + 中央 **段落积木式配音卡流**（每段独立试听与局部重渲染，内联插入多音字注音、停顿时长与重音胶囊）+ 底部成品声波与 `TransportDock` + 右侧音色切换、语速/韵律稳定度滑块及 `WAV / MP3 / M4A + SRT` 导出 |
| **`12`** | `/workbench/voice-design`<br>`web/workbench/src/pages/VoiceDesignStudioPage.tsx` | `createVoiceDesign`、`getVoiceDraft`、`generateVoiceDraftRevision`、`createVoicePreview`、`validateVoiceDraftRevision`、`publishVoiceDraftRevision` | 4 步进度引导条 + 提示词编辑器与声学标签芯片 + **`2×2` 四候选 `CandidateAuditionCard` 听审网格**（温暖度/明亮度/节奏感三维进度条、`seed`、「以此微调 / 加入 A/B 对比」）+ 右侧全新业务句 A/B 盲测复验与不可变 `v1` 发布 |
| **`13`** | `/workbench/voice-clone`<br>`web/workbench/src/pages/VoiceCloneStudioPage.tsx` | `uploadAsset`、`runAcousticPreflight`、`createVoiceClone`、`validateVoiceDraftRevision`、`publishVoiceDraftRevision` | 「引导朗读 / 上传干声」切换 + 5 场景四声调朗读提词卡 + **单行紧凑 `whitespace-nowrap` 实时拾音状态栏与 `LiveVUMeter14`** + 带琥珀首尾静音裁剪手柄的 68 柱声波 + **4 宫格声学健康预检**（SNR / 真峰值 dBTP / RT60 / 有效人声占比）+ 多样本补录槽 + 右侧逐字对齐复验与本人授权确认（两层禁用守卫） |
| **`14`** | `/workbench/voices`<br>`web/workbench/src/pages/SharedVoicesPage.tsx` | `listVoicesV2`、`getVoiceRevisionV2`、`activateVoiceRevision`、`retireVoiceRevision`、`createSpeech`、`speechCreateDeletionPlan` | 分类/场景过滤 + **`2×3` 高密度音色画像卡网格**（`VoicePersonaAvatar`、来源、适用场景、延迟/自然度、声波试听）+ 右侧自定义业务台词即时试听、**不可变版本时间轴（支持 `v2 → v1` 当前指针无损回滚）**与安全删除预检抽屉 |
| **`15`** | `/workbench/realtime`<br>`web/workbench/src/pages/RealtimeCaptionPage.tsx` | `createRealtimeSession`、`connectRealtime`、`cancelRealtimeSession`、`createMeeting`、`createMeetingBookmark` | 麦克风选择与 `LiveVUMeter14` + **`.nexus-caption-glass` >14:1 深曜石桌面悬浮字幕带预览与 Document PiP 置顶弹窗** + 实时双态字幕流（一键标重点/记待办）+ 右侧「会中重点速记夹」自动入纪要 |
| **`16`** | `/workbench/meetings`<br>`web/workbench/src/pages/MeetingAssistantPage.tsx` | `listMeetings`、`getMeeting`、`sealMeeting`、`createMeetingMinutes`、`getMeetingMinutes`、`updateActionItem` | 左侧归档会议列表 + 说话人时长占比色块条与可点击议题章节时间轴 + 核心决策（带跳转时码）、可勾选待办清单、风险提醒（LLM 未启用时诚实标 `planned`）+ 右侧带声波与复制按钮的原声关键摘录 |
| **`17`** | `/workbench/assistant`<br>`web/workbench/src/pages/IntranetAssistantPage.tsx` | `createAssistantTurn`、`getAssistantTurn`、`cancelAssistantTurn`、`handoffAssistantToDubbing`、`getWorkbenchStatusV2` | 顶部内网物理隔离声明条 + 多模态溯源问答流（语音波形回复、双源引用卡片、「直达配音台精修」联动卡）+ 底部声学共振球 VAD 拾音坞（`Space` 按住说话 + 播报期 `Barge-in` 打断）+ 右侧自动播报开关与限定内网知识源范围勾选 |

---

## 6. 6 波次 × 16 刀原子 PR 实施路线图与并行拓扑（Layer 5）

每刀 PR 边界清晰、独立通过全量门禁后合入，支持在独立 git worktree 中最多两路零写冲突并行推进：

```mermaid
flowchart LR
  subgraph W0["Wave 0 · 架构收口"]
    PR01["PR-01 · S4.1–S4.3 底座"]
    PR02["PR-02 · S4.4 Query/SSE 底座"]
  end

  subgraph W1["Wave 1 · 契约与真实读源"]
    PR03["PR-03 · 全量机器契约冻结"]
    PR04["PR-04 · 管理端拓扑与可观测后端"]
    PR05["PR-05 · 媒体声学与音色底座后端"]
    PR06["PR-06 · 工作台配音/会议/助手后端"]
  end

  subgraph W2["Wave 2 · 外壳与 12 原语库"]
    PR07["PR-07 · 三栏 WorkstationShell 与 Ctrl K"]
    PR08["PR-08 · 共享遥测与声学可视化原语库"]
  end

  subgraph W3["Wave 3 · 管理端 6 屏"]
    PR09["PR-09 · 管理端 03 总览与 04 监控"]
    PR10["PR-10 · 管理端 05–08 模型/配额/词典/任务"]
  end

  subgraph W4["Wave 4 · 工作台创作 6 屏"]
    PR11["PR-11 · 工作台 09 总览与 10 多轨转写"]
    PR12["PR-12 · 11 配音台与旧入口退役"]
    PR13["PR-13 · 12 设计 / 13 克隆 / 14 音色库"]
  end

  subgraph W5["Wave 5 · 实时协作与终验"]
    PR14["PR-14 · 15 悬浮字幕与 16 会议助手"]
    PR15["PR-15 · 17 内网语音问答助手"]
    PR16["PR-16 · 15 屏像素回归与集群终验"]
  end

  PR01 --> PR03
  PR02 --> PR07
  PR03 --> PR04
  PR03 --> PR05
  PR03 --> PR06
  PR07 --> PR08
  PR04 --> PR09
  PR08 --> PR09
  PR04 --> PR10
  PR05 --> PR10
  PR08 --> PR10
  PR05 --> PR11
  PR06 --> PR11
  PR08 --> PR11
  PR06 --> PR12
  PR11 --> PR12
  PR05 --> PR13
  PR08 --> PR13
  PR06 --> PR14
  PR08 --> PR14
  PR06 --> PR15
  PR12 --> PR15
  PR09 --> PR16
  PR10 --> PR16
  PR13 --> PR16
  PR14 --> PR16
  PR15 --> PR16
```

### 16 刀原子 PR 清单与文件写入归属

| 编号 | 波次 | 归属 Epic | 交付内容 | 唯一写入目录边界 | 前置依赖 |
| --- | --- | --- | --- | --- | --- |
| **PR-01** | Wave 0 | `#337`/`#338`/`#342` | 对齐 `S4.1`–`S4.3`：`role_grants.json` 薄投影收口、`WakeupBus`（`pg_notify` + `2.5s` 保底轮询）、`object_version_id` 与交叠 VAD `speaker_continuity.py` | `packages/portable-sql/`、`packages/media/`、`backend/.../speech/`、`execution-gateway/` | `main` |
| **PR-02** | Wave 0 | `#341` | 对齐 `S4.4` / `WS-6`：`@tanstack/react-query@5.66.0`、`web/shared/src/query/`（单调水位 SSE + CAS 变更）、`packages/contracts` 校验器按路由懒加载 | `pnpm-workspace.yaml`、`packages/contracts/scripts/`、`web/shared/src/query/` | `main` |
| **PR-03** | Wave 1 | `#344` | 冻结 `admin-openapi.yaml`、`speech-openapi.yaml`、`voice-resource.schema.json`、`workbench-openapi.yaml` 全部新增/扩展端点与错误目录，重生成 `packages/contracts` | `contracts/`、`packages/contracts/` | `PR-01` |
| **PR-04** | Wave 1 | `#342`/`#346` | PG 低基数遥测与 SLO 窗口迁移 + `role_grants.json`、探活过滤采集器、`/admin/topology`、`/admin/observability/*`、`/admin/model-tier-combos`、`/workspaces/{id}/usage-summary`、`/admin/jobs/funnel` | `backend/.../speech/`（管理与遥测模块）、`migrations/`、`backend/src/speechnexus_backend/speech/infrastructure/role_grants.json` | `PR-03` |
| **PR-05** | Wave 1 | `#337`/`#340` | `packages/media/acoustic_health.py`（4 项预检 + 裁剪建议）与 `acoustic_profile.py`（三维特征）、4 候选音色设计、音色版本指针回滚、切句预览与转写 `nexus` 扩展输出 | `packages/media/`、`asset-inspector/`、`execution-gateway/`、`backend/.../speech/`（声音/转写模块） | `PR-03` |
| **PR-06** | Wave 1 | `#341`/`#343` | `/workbench/overview`、分段配音 `dubbing-scripts`（含 `.srt` 导出）、会中 `bookmarks`、结构化章节纪要扩展与问答 `citations` / `dubbing-handoff` | `backend/.../workbench/`、`migrations/`（workbench 迁移） | `PR-03` |
| **PR-07** | Wave 2 | `#341` | `web/shared/src/ui/shell/`：`WorkstationShell`、`CommandPalette`（`Ctrl K`/`Alt I`/`Kbd`）、`ThemeController`、`SidebarStatusCard`（`12`）与 `DeletionPreflightDrawer` | `web/shared/src/ui/shell/`、`web/shared/src/ui/styles.css` | `PR-02` |
| **PR-08** | Wave 2 | `#341` | `web/shared/src/ui/{telemetry,acoustic}/`：`EnterpriseMetricCard`（`01`）、`VRAMBudgetGauge`（`02`）、`WaveformScrubber`（`03`）、`LiveVUMeter14`（`04`）、`VoicePersonaAvatar`（`05`）、`PauseSplitVisualizer`（`08`）、`AvailabilityHeatStrip`（`11`） | `web/shared/src/ui/telemetry/`、`web/shared/src/ui/acoustic/` | `PR-07` |
| **PR-09** | Wave 3 | `#341`/`#342` | `web/admin` 接入 `WorkstationShell` + 落地 `ClusterTopologyDiagram`、`03` 平台运行总览与 `04` 运行监控与可观测性中心 | `web/admin/src/App.tsx`、`web/admin/src/components/ClusterTopologyDiagram.tsx`、`web/admin/src/pages/{OverviewTopologyPage,ObservabilityPage}.tsx` | `PR-04`, `PR-08` |
| **PR-10** | Wave 3 | `#341`/`#345`/`#346` | 落地 `ModelTierComboCard`（`06`）与管理端 `05` 模型组合绑定、`06` 工作区预算池、`07` 场景预设与词典、`08` 任务队列与 4 步恢复对账检查器 | `web/admin/src/components/ModelTierComboCard.tsx`、`web/admin/src/pages/{ModelBindingsPage,WorkspacesBudgetPage,ProfilesLexiconPage,TaskRecoveryPage}.tsx` | `PR-04`, `PR-05`, `PR-08` |
| **PR-11** | Wave 4 | `#337`/`#341` | `web/workbench` 接入 `WorkstationShell` + 落地 `TransportDock`、`SpeakerDAWTrack`（`07`）、`09` 创作总览与 `10` 录音文件转写多轨校对 | `web/workbench/src/App.tsx`、`web/workbench/src/components/{TransportDock,SpeakerDAWTrack}.tsx`、`web/workbench/src/pages/{OverviewProjectsPage,FileAsrPage}.tsx` | `PR-05`, `PR-06`, `PR-08` |
| **PR-12** | Wave 4 | `#337`/`#341` | 落地 `11` 配音台（分段积木卡 + 多音字/停顿/重音 + Take + WAV/MP3/M4A/SRT 导出），并正式移除 `web/workbench/src/books/`、`teleprompter/` 与独立 `deletions/` 一级页 | `web/workbench/src/dubbing/`、`web/workbench/src/pages/DubbingStudioPage.tsx`（及删除遗留前端目录） | `PR-06`, `PR-11` |
| **PR-13** | Wave 4 | `#340`/`#341` | 落地 `CandidateAuditionCard`（`09`）与 `12` 音色设计工坊、`13` 音色克隆工坊（四声调提词 + 4 宫格声学健康预检 + 静音裁剪）、`14` 共享音色库（`v2 → v1` 回滚） | `web/workbench/src/components/CandidateAuditionCard.tsx`、`web/workbench/src/pages/{VoiceDesignStudioPage,VoiceCloneStudioPage,SharedVoicesPage}.tsx` | `PR-05`, `PR-08` |
| **PR-14** | Wave 5 | `#339`/`#343` | 落地 `FloatingCaptionBand`（`10`，Document PiP + `.nexus-caption-glass`）、`15` 实时会议字幕（速记夹）与 `16` 会议助手（说话人占比、章节轴、原声摘录） | `web/workbench/src/components/FloatingCaptionBand.tsx`、`web/workbench/src/pages/{RealtimeCaptionPage,MeetingAssistantPage}.tsx` | `PR-06`, `PR-08` |
| **PR-15** | Wave 5 | `#343` | 落地 `17` 内网智能语音问答助手（物理隔离声明、双源溯源引用、VAD 共振球与 `Barge-in` 打断、一键送配音台） | `web/workbench/src/pages/IntranetAssistantPage.tsx`、`web/workbench/src/assistant/` | `PR-06`, `PR-12` |
| **PR-16** | Wave 5 | `#341`/`#342` | 15 屏 × 亮/暗双模 × 3 断点 Playwright 光栅对比度与 SVG 防重叠回归、双机集群真实验收取证、刷新 `delivery-issues.json` 与 `delivery-tracking.md` | `tests/web/`、`docs/plans/delivery-*.{json,md}` | `PR-09`–`PR-15` |

---

## 7. 五维硬核验收门禁与「注入即红」判据纪律

严格遵循 [AGENTS.md](../../AGENTS.md)「判据纪律」与 [web/AGENTS.md](../../web/AGENTS.md)，每刀 PR 交付前必须通过以下 5 维检验：

1. **静态架构、契约与脱敏门禁**：
   - 前端：`pnpm test:tokens && pnpm lint:tokens && pnpm format:check && pnpm lint && pnpm typecheck && pnpm test && pnpm build`（强制守护 6 条 Token/边界规则：零未注册变量、零组件裸色、零假私有文案、严格 `ready|contract|planned`、零 `Math.random()`、零外部 HTTP/CDN）；
   - 后端与契约：`uv run lint-imports && uv run ruff check . && uv run mypy`、`make contracts-check`、`check-portable-sql.py`、`check-statement-manifest.py`、`check-logical-schema.py`、`check-route-conformance.py`、`check-doc-refs.py`；
   - 脱敏与字形扫描：全仓变更零敏感机构词、零竞品词、零受限平台符号方块。
2. **「断言必须会红」反例实测**：
   - 每一条新增守卫（探活流量剔除、声学削波拒绝、未知状态禁盲目重跑、SSE 迟到旧序号回源防回退、未获资格模型档位拒绝激活）均须附一次注入违规输入即失败的实测记录。
3. **两层禁用控件行为守卫（`web/AGENTS.md` 硬门禁）**：
   - 对所有门控危险操作按钮（未知结果重放/放弃、声学预检未过或未勾选授权时的克隆提交、排水未归零时的实例停止、未验证草稿发布），同时验证：
     - **展示层**：`expect(btn).toBeDisabled()`；
     - **行为层①**：`btn.disabled = false` 后真实点击，请求计数器不变；
     - **行为层②**：直调节点 `__reactProps$.onClick()`，应用侧守卫早退、请求计数器不变。
4. **渲染态无障碍与像素级光栅对比度门禁（`pnpm test:a11y` & `pnpm test:deployed`）**：
   - 全部 15 个路由在 `system-light`、`system-dark`、`explicit-light`、`explicit-dark`、`more contrast`、`forced colors` 下通过 axe-core、21 对语义对比度（≥ 4.5:1）、像素级 `rasterContrast`（含 SVG 拓扑图、声波与 `.nexus-caption-glass` >14:1 字幕带）、`:focus-visible` 焦点环（≥ 3.0:1）及 `320px` / `1280px` / `1440px` 零横向溢出（`scrollWidth <= viewportWidth`）；
   - `pnpm test:deployed` 确认 Nginx CSP 头严禁 `unsafe-eval` 与外部连出，且双端首屏仅产生 `GET /v1/nexus/version`。
5. **真实引擎与双机同构集群端到端验收**：
   - 在隔离 PostgreSQL + MinIO + 真实语音引擎集群（MacBook + MegaCube GB10）逐项跑通：多轨文件转写校对入词典、分段配音多 Take 与 WAV/SRT 导出、4 候选音色设计发布、干声 4 宫格声学预检与克隆、实时字幕 PiP 悬浮窗与封存纪要、内网助手问答 `Barge-in` 打断与转配音，以及管理端 `04` 真实黄金信号与 SLO 窗口回显。

---

## 8. 关键工程风险与预置缓解方案

| 风险点 | 触发根因 | 预置工程解法与自动化断言 |
| --- | --- | --- |
| **高密度 SVG 文本与状态胶囊重叠** | 复杂拓扑图（`03`）与紧凑拾音栏（`13`）在不同系统字体与字号下易发生排版挤占 | 节点卡片文案采用 HTML/CSS Grid 叠层 + 纯 SVG 负责连线；拾音状态栏强制 `whitespace-nowrap`；在 `tests/web/` 新增相邻标签 `getBoundingClientRect()` 零交集碰撞检测 |
| **1–2 小时超长音频内存与渲染卡顿** | 浏览器整段解码百兆音频并重绘千级 DOM 节点会拖垮主线程 | 服务端在上传/转写结算时生成多级降采样峰值概览 JSON（256 / 1024 / 4096 桶），`WaveformScrubber` 仅绘制视口可见桶；实时拾音电平由 `AudioWorklet` 直驱 |
| **Document Picture-in-Picture 跨浏览器差异** | 非 Chromium 浏览器或受限 iframe 策略可能不支持原生独立置顶窗口 | `FloatingCaptionBand` 能力探测 `window.documentPictureInPicture`，可用时弹独立置顶窗并复制共享 Token 样式，否则无缝回退为页内可拖拽置顶 `.nexus-caption-glass` 浮窗 |
| **遗留 `books` / `teleprompter` 平滑退役** | 直接删库表或硬拆路由可能破坏历史数据与契约兼容门禁 | 遵守 Expand/Contract：Wave 4（`PR-12`）切换前端至 `11` 配音台并移除旧 UI，后端旧路由先标 `deprecated` 保留只读兼容，待独立退役迁移切片获批后再清理旧表 |
