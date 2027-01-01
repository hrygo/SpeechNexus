# 声音草稿创建、修订生成、预览、校验与元数据

对应 [#494](https://github.com/hrygo/SpeechNexus/issues/494)、
[#514](https://github.com/hrygo/SpeechNexus/issues/514) 与
[#495](https://github.com/hrygo/SpeechNexus/issues/495)。公开源为
`contracts/speech-openapi.yaml` 与 `contracts/voice-resource.schema.json`；当前实现：

| 操作 | 成功响应 | 本版本 |
| --- | --- | --- |
| `POST /v1/nexus/voice-designs` | 202，`VoiceCreationAccepted` | 422，`voice_draft_job_not_dispatchable` |
| `POST /v1/nexus/voice-clones` | 202，`VoiceCreationAccepted` | 422，`voice_draft_job_not_dispatchable` |
| `GET /v1/nexus/voice-drafts/{draft_id}` | 200，`VoiceDraftView` | 同左 |
| `PATCH /v1/nexus/voice-drafts/{draft_id}` | 200，`VoiceDraft` | 同左 |
| `POST /v1/nexus/voice-drafts/{draft_id}/generations` | 202，`VoiceGenerationAccepted` | 422，`voice_draft_job_not_dispatchable` |
| `POST /v1/nexus/voice-drafts/{draft_id}/previews` | 202，`Job` | 422，`voice_draft_job_not_dispatchable` |
| `POST /v1/nexus/voice-drafts/{draft_id}/validations` | 202，`Job` | 202，`Job` |

`voice_design`、`voice_clone` 与 `voice_preview` 三个 Job kind 的声明里没有可冻结的存储
命令，生产 claim 内连接的 admission attempt 与 lease 也就不会存在，因此提交它们在写入
之前即被拒绝：不产生 draft、revision、Job、admission 操作、attempt、lease 或
coordination 行，`422` 为唯一结果且不可重试。拒绝在幂等键查询之前判定，同一键不会回放
旧 Job；既有 Job、draft 与 revision 仍可读取，但重试同样被拒绝（`409
job_retry_not_allowed`，不写替换 Job）。`voice_validation` 有 `validation` lane 与存储命令，
不受影响。

创建请求保留现有 `model`、`input`、可选 workspace/client reference/constraints。
clone 必须明确 `source_use_confirmed: true`，输入素材须是对应 workspace 中 ready 的
`voice_reference`。未知字段、无效请求返回 400。Host/Origin 使用现有部署白名单检查，
拒绝返回 403；未找到草稿返回 404。创建、读取、元数据的响应均由生成 HTTP 校验器检查。

落库的 `input_json` 是修订回显的 UTF-8 JSON 文档：服务端以 `ensure_ascii=False`
序列化并按 UTF-8 字节数校验 65536 上限，与 HTTP 入站上限和数据库 CHECK 使用同一
长度口径。中文与非 BMP 文本按其在 wire 上的 UTF-8 大小计，不因 ASCII 转义膨胀；
写入口在提交前拒绝超出上限的存储文档，避免先写 Job 再回滚。

Python 消费入口为 `speechnexus_contracts.voice_drafts_http`，TypeScript 为
`@speechnexus/contracts/voice-drafts-http`。这两个入口覆盖八条方法，包括发布。Python HTTP
用例消费生成校验器；前端实际页面接入仍需消费者验证。

## 协议升级

speech source 当前为 `0.1.0.dev15`（#519 从 `dev14` 升至 `dev15`）。七条草稿操作由占位
变为实现后，503 从
`OperationNotImplemented` 换成与 `retireVoiceRevision` 同形的内联声明：`error.code` 为
`voice_draft_unavailable` / `voice_draft_outcome_unknown`，保留必需的
`Cache-Control: no-store` 与 `X-Should-Retry: true`，`retryable` 为 `const true`。
`check-openai-contract-compat.py` 允许基线为占位 503 的 response 整体替换，前提是替换物
仍是带必需缓存头与 `ErrorResponse` 信封的可重试 503；七条因此通过兼容门禁，不需要放宽
基线或修改检查器。发布操作同样把占位 503 换成内联可重试 503，并新增声明
`403 Forbidden` 与 `500 voice_draft_contract_violation`。

创建入参的 `language` 按请求契约执行：`type: string`、`maxLength: 35`，不按
`LanguageTag` 正则拒绝大小写或标签形状；`EN-US`、`en-US`、`zh-CN`、`auto`、`english`
均可创建。落库与修订回显使用同一规范化：主语言子标签转小写（`EN-US` → `en-US`），
无法表示为公开 `LanguageTag` 的值回退为 BCP 47 `und`（`english`、`x!`）；原始请求仍保留
在 Job intent 中。这样请求契约不拒绝调用方，响应也不会违反既有 `LanguageTag`。
空白字符串和超过 35 字符的输入在提交前 400 且不落库。七条另声明
`500 voice_draft_contract_violation`（`api_error`、`retryable: false`）：自产响应违反契约，
或存储以确定性 CHECK/约束拒绝写入时，按实现缺陷返回 500，而不是伪装成可重试 503 或
客户端冲突；错误响应本身也过同一生成校验器。新增声明
Host/Origin 403，以及草稿读取的无效输入 400。旧消费者应先升级生成包和 503/500 判定，
再启用服务。

## 修订生成与校验

`generateVoiceDraftRevision` 在草稿行锁内比较 `expected_draft_revision` 与当前 head：
同一事务内追加下一条 `speech_voice_draft_revisions`，同时写入生成 Job、提交行、
admission、协调 Job 与 outbox，并把草稿 head 指向新修订。修订行只追加；`(draft_id,
revision)` 为主键，`generation_job_id` 唯一，输入和 binding 固定保存。草稿已发布、
`preview_only`、kind 不符或 head 不一致分别返回 409，缺失草稿返回 404。输入按草稿 kind
校验，不能把 clone 输入提交到 design 草稿。

带 `Idempotency-Key` 的生成先按 key 查原 Job 与本草稿的修订映射，再进入任何 binding 或
草稿锁。因此即使 head 已推进，同键重放仍返回原 Job 与原修订，不追加第二条修订。该顺序
是恢复语义的一部分，不能把重放移到草稿锁之后。

`validateVoiceDraftRevision` 只接受固定候选修订：目标必须是当前 head，生成 Job 已成功，
且结果的 `receipt_id` 与 ready preview Artifact 全部匹配；否则 409（stale）或 422
（`voice_draft_not_candidate`）。校验 Job 以 `voice_validation` kind 提交，pinned 到该修订
记录的 binding；省略 `model` 时从 binding 的 `logical_model` 推导，显式不一致则 422。
`validation_set_revision` 是调用方固定的不透明修订号，本切片不维护校验集目录。

校验结果读取走 `PublicJobs.artifacts`：Job 必须 succeeded，结果引用
`validation_report_artifact_id` 与 `receipt_id`，并存在同 workspace、ready、
`validation_report` kind 且回执匹配的 Artifact；单读与分页批读共用该规则。失败、取消或
过期 Job 本身仍按 Job 契约返回 named failure，不伪造校验通过。

clone 校验 Job 走与 ASR/TTS 相同的原子准入：同一事务写配额、实例/阶段租约、attempt、
Job 与 outbox，`operation_id` 固定为 Job ID。`design` 修订不是候选：准入读取修订时确定性
返回 422 `voice_draft_not_candidate`，既不返回 202，也不进入未准入路径或 `None` 分支。
准入复用该修订已发布的 binding；提交阶段已校验其 `tasks` 含 `voice_validation`。参考素材
必须是同 workspace ready 的 `voice_reference`，且草稿修订记录必须 `kind=clone`、
`source_use_confirmed=true`；素材缺失、跨 workspace 或未 ready 同样返回 422，不伪装成
503 或 500。

校验执行不新增 wire command：存储的 gateway 请求仍复用既有 `voiceclone` 命令形状，由
`StoredCommandPlanner` 从 `admission_operations.request_document` 重放。命令的
`preview_text` 是服务端按 Job ID 派生的 probe 文本，必须与生成阶段的 `preview_text` 不同；
否则调用只是重放生成文本，不能证明「新文本复用」。`sample_rate_hz` 固定 24 kHz，
`max_output_audio_ms` 固定 60000，`voice_revision_id` 为 `null`，执行结果必须是 24 kHz
单声道 16-bit PCM WAV。

校验 Job 的 deadline 由服务端 `VOICE_VALIDATION_TIMEOUT_SECONDS=600` 决定，只作为内部
测量 Job 的预算，不读取 binding 的 `execution_defaults`，也不改变公开 ASR/TTS 的 600 秒
上限。该预算是派发侧总预算（排队、领取、轮询与结果发布都计入），并受
`SPEECHNEXUS_JOB_DISPATCH_JOB_TIMEOUT_SECONDS` 的部署上限约束；派发器自身到期只返回
`unknown` 并保持 `running`，只有引擎报告的终态失败才转成公开 `failed`。binding 因此可以
完全没有 `execution_defaults`；若未来需要公开可配置的校验预算，应单独走契约评审，而不是
借用 ASR/TTS block。

`createVoicePreview` 只预览当前 head 上的候选声音：draft 必须存在且 kind 为
`design`/`clone`（否则 404/400），`expected_draft_revision` 必须等于 head（否则 409
`voice_draft_conflict`），关联 generation Job 必须 succeeded 且结果的 receipt 与全部
ready preview Artifact 匹配（否则 422 `voice_draft_not_candidate` 或 503
`voice_draft_unavailable`）。`text` 的长度 1..2000 由请求契约在入站处校验，越界返回 400。
预览 Job 以 `voice_preview` kind 提交，输入固定为
`{voice_draft_id, draft_revision, text}`，binding 取目标修订已发布绑定的 pinned 引用；
省略 `model` 时从绑定 `logical_model` 推导，显式不一致返回 422
`voice_draft_input_unavailable`。

`voice_preview` Job 停在 `pending`，本切片不派发、不产音频；它在 `JOB_KIND_PROFILES`
里的 `lane` 为 `None`，因此不在可派发并集内，默认队列仍是 `("asr", "tts")`，
kind 过滤让预览行不占批次也不毒化同批 ASR/TTS。预览执行消费者仍待后续切片。读取按单数
`preview_artifact_id` 权威回读：Job 必须 succeeded，Artifact 必须同 workspace、ready、
`preview` kind 且 receipt 匹配；缺失或非 ready 时 `GET /v1/nexus/jobs/{job_id}` 与列表
返回 503，不把伪造结果投影成成功。生成结果的复数 `preview_artifact_ids` 规则不变，
两条 resolver 不共用字段名。

带 `Idempotency-Key` 的预览先在无锁早查重中按 key 查原 Job，因此 head 推进后同键重放仍返回
原 Job，不新增第二个预览 Job。若早查重与并发提交竞争而落空，`PublicJobs.submit` 会在
`_submit_new` 因 stale/not_candidate 失败后再查一次原键；此时 store 可能已经取过并释放
binding 与草稿行锁，所以回退不保证在“任何行锁之前”，但重放仍优先于返回冲突。新建路径在
草稿行锁内重新比较 head 并要求 generation Job succeeded；只有确实要新建时才进入该判定。

通用 `POST /v1/nexus/jobs` 可提交 `voice_validation`，但重试带 `draft_target` 的生成 Job
会被拒绝，避免把修订追加误当成新草稿生成。

## 插入窗口拒绝

store 在 prepare 完成后、插入事务提交前可能拒绝已准备的写入。拒绝原因分为三类，HTTP
边界按原因返回不同状态，不能统一当成「事实已变」或可重试 outage：

- `facts_changed`（store code `job_rejected`）：固定 binding 不再是选中版本，或候选
  preview 证据不再 ready。事务已回滚，没有任何 Job、修订、草稿或 outbox 写入提交；
  重放同一请求不能成功。voice 的创建、生成、预览与校验四条路径声明了 409，因此映射为
  既有稳定 code `voice_draft_conflict`（`type: invalid_request_error`、
  `retryable: false`、`Cache-Control: no-store`、`X-Should-Retry: false`）。
- `identity_conflict`（store code `job_identity_conflict`）与 `revision_exhausted`：
  保留 409 映射，但 `identity_conflict` 只在键值 UUID 碰撞等极端构造下出现。
  无键提交的 `key_digest` 为 NULL、`job_id` 是 uuid4，唯一约束不会因此冲突，所以它不是
  正常可复现路径；`revision_exhausted` 表示 head 修订号已耗尽。两者同样没有提交写入，
  重放同一请求不能成功，按 409 `voice_draft_conflict` 返回；重新发起会获得新身份，
  不标记可重试。
- `storage_rejected`（确定性数据库拒绝，如 CHECK 违约）与 `contract`（`created` 结果缺少
  Job/修订载荷）：属于确定性实现缺陷，不是客户端冲突，返回 500
  `voice_draft_contract_violation`（`type: api_error`、`retryable: false`、
  `X-Should-Retry: false`）。

提交事务窗口内的连接故障（连接池关闭、获取超时、`TooManyRequests` 等）不是上述拒绝
原因，也不是 `voice_draft_conflict`：它们与 `psycopg.OperationalError` 同类，store 无法
证明事务没有提交，因此统一返回 `unknown`。voice 创建与生成再按是否携带原
`Idempotency-Key` 返回 503 `voice_draft_outcome_unknown`（`retryable: true`）或 409
`voice_draft_outcome_unknown`（`retryable: false`）。`voice_draft_unavailable` 只用于
提交前已确定没有写入的 prepare/read 故障。

`getVoiceDraft` 与 `updateVoiceDraftMetadata` 不提交 Job，不会出现上述拒绝；若该异常
仍到达这两条路径，按实现缺陷返回 500，而不是可重试的 503。

通用 `POST /v1/nexus/jobs` 对同一 store 结果保持 503 `job_unavailable` 且
`retryable: false`。两条路径的差异来自已声明的响应集合：voice 操作声明了 409 冲突语义与
500 契约违约，通用 Job 面没有对应的「事实已变」冲突 code，因此保留现有的不可重试 503；
两者都不承诺重试可以成功。

## 权威状态与恢复

`VoiceDrafts.create` 调用既有 `PublicJobs.submit`。沿用其 workspace 作用域幂等键唯一约束、
完整请求摘要、固定 binding/configuration、Job 提交文档、协调 Job 和 outbox。
草稿与生成输入在该同一事务插入；草稿失败会回滚整笔 Job 提交，没有第二套派发。
草稿 ID 由已接受的 Job 身份固定，因此重启和同键重放能找到原草稿。同键异意图返回 409。
幂等键可选；缺键的新请求是新意图。提交结果未知时保留原请求与键进行协调，不换键重试。

草稿创建时 head revision 为 `"1"`，生成追加后 head 递增；每次修订关联自己的权威
generation Job。读取以 head 关联的 Job 为据：成功且结果的 kind/draft ID/revision 匹配时
投影 `candidate`，
失败、取消或过期投影 `failed`，并在 `revision.failure` 给出稳定 code 与固定文案；Job 没有
`error_code` 时按取消/过期分别给出 `voice_generation_cancelled` / `voice_generation_expired`。
`candidate` 不信任结果 JSON 自述：投影回读 `PublicJobs.artifacts`，要求非空 preview ID、
匹配的 `receipt_id` 与 ready 的 preview Artifact；缺失、错误归属或非 ready 时不产出
候选，而是按存储结果不可用返回 503。`?draft_revision=` 只匹配当前 head；非 head 取值
返回 404，不回退到 head。旧修订通过生成回放或校验响应读取。元数据编辑不会生成新修订或改变
输入、binding、Job。
完整状态枚举继续来自原契约；本切片不提供任意状态修改端口。

PATCH 只接受 `expected_metadata_revision` 和 `display_name`。PG 草稿行锁内先查原键回执，
再检查发布状态和 metadata revision CAS，然后**在事务内**用与 GET 共用的
`resolve_voice_previews` 校验 candidate 的 receipt 与 ready preview；校验失败在 UPDATE
和回执写入之前抛出并回滚，未验证候选不会留下 display_name、metadata revision 或回执。
CAS 冲突、已发布草稿或同键异意图返回 409；原回执重放也先按当前权威行校验 candidate，
再返回记录中的草稿投影，不受后来 metadata 版本影响。回执只保存公开 `VoiceDraft` 投影，
不复制 `revision.input`/binding；最长 36KB 输入带键 PATCH 仍为 200，回执保持在 8192 字节
CHECK 内。尝试通过 PATCH 改状态、输入或生成结果返回 422，且不写入。

`speech_voice_metadata_commands` 是唯一 metadata 回执表，`result_json` 只存上述投影；
`speech_voice_drafts.input_json` 是权威输入本身（DDL 允许 2..65536 字节），不是回执，
`binding_json` 上限 1024，二者都不复制到回执。创建路径没有第二份整输入回执。

`POST /v1/nexus/jobs` 的 `VoiceDesignJobCreate` / `VoiceCloneJobCreate` / `VoicePreviewJobCreate`
同样通过 `PublicJobs.submit` 接入，因此使用同一拒绝：目标形态是 202 返回 Job 并在同一
事务创建一条草稿（草稿 ID 固定为 `draft-` + Job ID），与专用创建入口共享幂等键语义；
本版本在写入前返回 `422 job_kind_not_dispatchable`。

创建提交的失败按“是否已确定未提交”区分：

- `voice_draft_unavailable`（503，`retryable: true`，`X-Should-Retry: true`）表示提交前的
  fact 读取或 prepare 存储失败，此时尚未进入插入事务，可以确定没有写入；客户端可用原请求
  原键重试。
- `voice_draft_outcome_unknown`（503，`retryable: true`，`X-Should-Retry: true`）只在请求
  携带原 `Idempotency-Key` 时返回：提交可能已 commit 但确认丢失，客户端用同一键重放会
  回放原草稿与原 Job，不会新建。不同键仍是新意图。提交成功后的确认回读（草稿、修订）若
  遇存储故障同样按本类返回，而不是可重试的 `voice_draft_unavailable`。
- 无 `Idempotency-Key` 的请求无法安全重放，因此同一未知窗口返回 409
  `voice_draft_outcome_unknown`（`retryable: false`、`X-Should-Retry: false`）：重发会被
  当作新意图，可能再建草稿与生成任务；客户端应先协调原请求，不能把它当普通 503 重试。

这一区分同时约束契约和生成包，不通过放宽 503 重试声明来换取占位门禁通过。

公开响应不含引擎句柄、特征向量、音频 base64、对象键或内部模型路径；错误使用固定文案。
生成、修订、预览、校验与发布已由本组件提供。发布只接受 `clone` 草稿；`design` 仍是
`preview_only`，发布返回 422 `voice_publication_not_eligible`。Job/outbox 接受不等于真实模型已执行；
现有生产 dispatch planner、真实引擎、资源准入和目标拓扑资格仍须各自验收。

草稿的生成 Job 仍写入协调 Job 与 outbox。默认 dispatch lane 仍只领取 ASR/TTS：
`PostgresDispatchQueue` 的 `kinds` 默认 `DISPATCHABLE_JOB_KINDS`（`("asr", "tts")`）。
voice generation lane 是可选消费者，调用方显式传 `kinds=VOICE_GENERATION_JOB_KINDS` 才
领取 `voice_design`/`voice_clone`；`voice_validation` 是独立 lane
`VOICE_VALIDATION_JOB_KINDS`，生产消费者必须同时传 `require_admission=True`，只领取
已有完整 admission attempt/lease 的校验 Job。kind 过滤在同一条 claim SQL 内完成，不占
默认批次上限，也不会在行转换时抛 `DispatchProtocolError` 毒化同批 ASR/TTS。这些 kind
元组都是 `speech/domain/public_jobs.py` 中 `JOB_KIND_PROFILES.lane` 的投影，
`job_dispatch.py` 不再另存 kind 列表；`voice_preview` 没有泳道（`lane=None`），既不
进默认队列也不进 voice 泳道。生产装配
（planner、引擎适配器、资源准入与超时结算）归
[#528](https://github.com/hrygo/SpeechNexus/issues/528)（原生父
[#340](https://github.com/hrygo/SpeechNexus/issues/340)）；当前没有默认启动的 voice 消费者。

## 发布与能力证据

`POST /v1/nexus/voice-drafts/{draft_id}/publications` 由 `VoicePublications` 与
`PostgresVoicePublications` 实现。请求固定 `expected_draft_revision`、`validation_job_id`
和 `manual_confirmation=true`；首次成功写一条不可变发布并返回 `201`，同键重放返回原
发布与 `200`。发布不读取或写入对象存储，素材存在性只由 `speech_asset_objects` 的
asset/bytes/sha256 证明。

发布事务内按固定顺序执行：草稿级 advisory lock → `SELECT ... FOR UPDATE` 草稿 →
同键回执 → 比对 head → 输入校验（clone 必须有参考素材和 `source_use_confirmed`）→ 证据重验
（Job/draft/revision/binding 一致、report Artifact 的 receipt 与 sha256 一致）→ 素材就绪与
对象证明 → 计算 `voice_id` 与 `MAX(revision)+1` → 追加 `speech_publications` 与选中 head →
插入 `speech_voice_revisions` 与 `speech_asset_references` → 草稿置 `published` → 写幂等回执。
任一步失败整笔回滚，不留下半个发布或可继续生成的已发布草稿。

失败语义是稳定的：草稿不存在为 404；head 已被推进或同键异意图为 409
`voice_draft_conflict`；证据缺失、指向别的 revision、报告摘要被改写、素材过期或缺失为
422 `voice_publication_not_eligible`；报告 Artifact 不可读为 503
`voice_draft_unavailable`（可重试）；响应违反契约是 500 `voice_draft_contract_violation`。
`design` 草稿在读取证据之前即被拒绝，不会因缺少证据被误报成 503。

能力账本 `speech_voice_capability_evidence` 只追加。独立执行侧命令
`record_voice_capability_evidence.py` 读取已成功 validation Job 的已提交 report Artifact
字节，校验其摘要和长度，解析内部 report 的 `synthesis_path`/`capabilities`/`coverage`/
`material`，再 INSERT 一行证据；重复同一 Job 且事实相同返回原行，事实不同返回冲突，
没有 UPDATE/DELETE 授权。修正只能通过新的 validation Job 产生新证据。公开
`VoiceValidation` 与 `voice-resource.schema.json` 不增加这些字段，能力只存在于内部账本，
由目录读取时投影。证据重验只重算文本摘要并复算报告记录的时长/帧数/RMS/峰值阈值；账本
不保留原始音频字节，无法从证据独立复算波形或重新测量响度，报告中的 measured 值仍是执行
侧提交的事实。

`voice_validation` 执行现在按该内部记录契约提交 `validation_report` Artifact：
`application/json`，包含 `synthesis_path=reusable_tts`、`capabilities`、`coverage` 与
`material`。`capabilities` 只声明本次运行实测到的四种事实：固定英文 probe 的 `en`、
`[24000]` 采样率、`["wav"]` 格式与 `["complete"]` 模式；不从绑定、草稿语言或默认值推断
其他能力。`coverage` 除校验集 revision 与逐项检查外，还保存本次唯一 probe 的 `text`、
`text_sha256`、`generation_preview_text_sha256`、`language`、`sample_rate_hz`、
`audio_format`、`audio_duration_ms`、`sample_frames`、`output_rms`、`output_peak`、
`output_sha256`、`output_bytes` 与 `mode`，使证据可以按原文和摘要重新计算，而不只是保存
结论。记录器会重算文本摘要、要求 generation preview 摘要与本次 probe 不同，并复算时长、
帧数、RMS/峰值阈值；缺失、非 `reusable_tts`、能力不合法或 probe 不满足质量下限的 report
一律 422。两个 required 检查都由实测推出：probe 文本异于生成文本、音频达到最小时长且
非静音；任一项不满足即 `failed` 且 `publication_eligible=false`，Job 仍可提交报告以便
审计，但发布被 422 拒绝。

证据的自动记录由独立 worker 完成。`speechnexus-voice-evidence-worker` 周期扫描
「state 为 succeeded、且没有证据行」的 `voice_validation` Job，按 Job 引用的 Artifact
行读取对象存储中的同一版报告字节，再走与 `speechnexus-record-voice-evidence` 相同的
记录事务。扫描只依赖持久行，不依赖派发租约或进程内集合，因此能补记「报告已提交、账本
未写」的中断窗口；result 损坏的 Job 以 `validation_result_invalid` 拒绝，缺少报告引用或
回执不符的 Job 以 `validation_report_mismatch` 拒绝，都不会被扫描谓词静默跳过。同一 Job
重复消费由 `evidence_id = vce-<job_id>` 与 `UNIQUE(validation_job_id)` 幂等，返回原行而
不新增。

记录前重新校验同一组事实：Job 非 `succeeded`、对象字节摘要与 Artifact 行不一致、报告未过
质量阈值等，一律拒绝并以稳定的 reason 输出（如 `validation_job_not_succeeded`、
`report_bytes_mismatch`、`coverage_probes_invalid`），不会静默跳过或写入部分证据。

坏报告引用的两个稳定拒绝码边界固定：result 不能解析为 JSON 对象、`kind` 不是
`voice_validation`、或 `validation` 不是对象时，报 `validation_result_invalid`；result
可解析但缺少字符串类型的 `validation_report_artifact_id`/`receipt_id`，或该 id 在
workspace 内找不到 ready 的 `validation_report`、receipt 与结果不一致时，报
`validation_report_mismatch`。两者都是确定性拒绝，不得回退为
`validation_job_not_succeeded`；只有对象读取失败与账本不可用进入有界重试。账本
不可用与报告对象不可读按 Job 计入有上限的重试预算，达到上限后以
`evidence_storage_unavailable` / `report_artifact_unavailable` 报告为 `exhausted`。重试
预算只存在于当前进程：账本或对象存储恢复后，已 exhausted 的 Job 不会在同一进程内自动
重试，必须重启 worker 或等待下一进程重新扫描；重启后会重新检查并再次报告。确定性拒绝
在同一进程内只读取一次，扫描用 `(updated_at_us, job_id)` keyset 游标推进并在末尾回绕，
因此坏报告既不会饿死后面的候选，也不会产生随积压增长的排除参数；游标只前进，回绕前新增
或重试的 Job 会延后一轮才被看到，持续满批次时回绕可能很晚，但不会丢失，重启会从头发起。
进程内备注最多保留 4096 条，按最早写入淘汰；淘汰只会让该 Job 下次重新判定，不改变拒绝
语义。worker 只写证据、不回写 Job，
因此不存在「Job 回滚但证据已写」或反向状态。显式命令与 worker 共用同一记录实现，两条入口不会各自解析报告或各自判断阈值。

`speech_published_voice_revisions` 视图以 `COALESCE(自定义修订文档, 预置资格文档)` 读取，
`listVoices`/`getVoiceRevision` 因此能返回自定义发布，而不会因单个缺失文档让整页 503；
选中发布仍无任何可用文档时保持 503。退休发布在同一事务内把对应
`speech_asset_references.released_at_us` 置为退休时刻，使内容删除不再被已退休 revision
永久钉住。

### 发布后的草稿读投影

发布把草稿置为 `published`，读侧必须能把这个状态投影成已声明的 200：`getVoiceDraft`
的 revision 在 `published` 时携带 `validation_job_id`、`published_voice_id` 与
`published_voice_revision`，并按生成 Job 的结果回填非空 `preview_artifact_ids`。三个
发布事实来自 `speech_voice_draft_publications` 视图（`draft_id`、草稿 revision、
`voice_id`、voice revision、`validation_job_id`），由
`0053_voice_draft_publication` 创建。视图以 `security_invoker = false` 由迁移
owner 执行，与 `speech_published_voice_revisions` 同一机制，因此 Job writer 只读视图，
仍不能读取 `speech_voice_capability_evidence` 或 `speech_voice_revisions`；发布事实只在
此投影一次，不在草稿行上另存第二份真相。视图对未发布的草稿没有行，读投影按 `draft_id`
与 revision 左连接它；`published` 状态下事实缺失、生成 Job 未成功或结果无法解析时按
存储不可用返回 503，不拼出违反自身契约的 500。

发布文档的 `capabilities` 只投影证据行：`build_voice_revision_document` 直接引用证据
对象的 `capabilities`，不重新组装字典。当前 validation lane 只测一组固定 probe
（`en`、`[24000]`、`wav`、`complete`），实测证据的能力集因此相同；投影仍必须逐字段来自
证据行，`tests/unit/backend/test_voice_capability_evidence.py` 用一组同样合法但不同的事实
（`zh`、`[48000]`、`mp3`、`chunked`）证明这一点，硬编码当默认集会失败。

发布事务不复做「生成 Job 已成功、preview receipt 已就绪」的检查。这条推理链是：草稿只有
在生成 Job 成功产出预览后才进入可校验状态；证据要求报告 `publication_eligible`、
`reusable_tts` 检查通过，并要求被发布的素材在 `speech_asset_objects` 中有 ready 的
bytes/sha256 证明。素材就绪且校验报告通过即等价于「存在可交付的参考音频」；发布不重新
生成、不读取对象字节，因此不复做生成侧检查。

## 迁移与生产装配

`0048_voice_evidence_scan_index` 在 `0047` 之后增加部分索引
`speech_jobs_voice_evidence_scan (updated_at_us, job_id) WHERE kind = 'voice_validation' AND
state = 'succeeded'`，使 worker 的轮询只读取候选区间而不是全表扫描并按序排序；强制
generic plan 时会退化为索引前缀过滤（实测约 0.9 ms，仍远低于全表扫描的 3 ms 级），默认
连接配置下不受影响；downgrade 删除该索引。`0043_voice_draft_revisions` 接在 `0042` 之后，增加
`speech_voice_draft_revisions`，把既有草稿的当前 head 回填为 revision 1，并将 Job kind
CHECK 扩展到 `voice_validation`。`0044_voice_preview_jobs` 只把同一 CHECK 再扩展到
`voice_preview`，不改表、索引或授权。`0047_voice_publication_evidence` 接在
`0046_public_job_intents` 之后，增加证据表、不可变修订表、发布回执表与指向两者的
`UNIQUE (draft_id, draft_revision)` 索引，并把 `speech_published_voice_revisions` 换成
`COALESCE` 视图。`0053_voice_draft_publication` 接在 `0052_quarantine_releases`
之后增加发布事实投影视图；它是纯投影，downgrade 只删除视图，事实仍留在修订表与证据表。
`alembic heads` 仍只有一个 head。0047 downgrade 在排他锁内检查证据与
自定义发布，非空时抛出 `RuntimeError` 要求保留，空库才恢复旧视图并删表；重复 upgrade
是幂等的。

`create_app` 在 `JobRuntime` 里用 Job writer pool 装配 `VoiceDrafts` 与
`PostgresVoiceDrafts`，另用独立 publisher pool 装配
`VoicePublications`/`PostgresVoicePublications`；两个 DSN 必须指向同一数据库与服务器，
且各自通过启动权限校验。
部署先应用迁移，再由 owner 审核 `voice_draft_grants`、`public_job_grants` 及原 Job
提交权限。运行角色对修订表只有 SELECT/INSERT；草稿表仅能 UPDATE display name、metadata revision、
更新时间、head revision 和 generation Job；不授予 status/input/binding 更新或历史删除。
启动校验列级权限，并对修订表逐列拒绝 UPDATE，同时拒绝 DELETE；不执行 DDL。
校验事实读取使用独立 worker 角色。除 `job_runtime_grants`、`job_dispatch_grants`、
`public_job_grants`、`cancellation_reconciliation_grants` 与
`coordination_runtime_grants(schema, speech_role=worker_role, gateway_role=gateway_role)`
外，还必须安装 `voice_validation_worker_grants(schema, worker_role)`：它只授予
`speech_voice_draft_revisions` 与 `speech_assets` 的 SELECT，不授予草稿写权、发布表权或
对象存储权。`job-dispatch-worker` 的 kinds 含 `voice_validation` 时，启动角色校验会先探测
这两张表，缺授权即 `InsufficientPrivilege` 并拒绝启动，不会领取任何 Job；运行中失去授权
的进程仍会在派发时得到 `DispatchUnavailableError` 并保持 Job `running`。因此不能把 API
角色的超集授权当作 worker 证据。

自动记录 worker 使用与显式记录器相同的独立身份
`SPEECHNEXUS_VOICE_EVIDENCE_DATABASE_URL`（`voice_evidence_recorder_grants`），并读取
`SPEECHNEXUS_OBJECT_STORAGE_ENDPOINT`、`SPEECHNEXUS_OBJECT_STORAGE_BUCKET` 与
`SPEECHNEXUS_OBJECT_STORAGE_ACCESS_KEY`/`SPEECHNEXUS_OBJECT_STORAGE_SECRET_KEY` 中的报告
Artifact 对象；凭据只需读取对象（GET），worker 不写入、不删除对象存储内容。
`SPEECHNEXUS_DATABASE_SCHEMA` 没有默认值，缺失时进程以 exit 2 拒绝启动。启动在连接池上
校验该身份不是 owner、不能 SET ROLE、没有 schema CREATE，并逐列比对
`voice_evidence_recorder_grants` 的形状：证据表只允许 SELECT 与 INSERT，其他事实表只允许
SELECT；任何表级或列级 `UPDATE`/`REFERENCES`/`INSERT` 越权、证据表
`DELETE`/`TRUNCATE`/`TRIGGER`，以及配置 schema 之外任何非系统 schema 中的表权限（含
`public` 与同级 schema）都会拒绝启动。`public` schema 内对 `PUBLIC` 的表授权同样会触发
拒绝；部署前应清理这类授权，或把扩展对象移到独立 schema。轮询间隔、批量、事务截止与每个
Job 的重试预算分别由
`SPEECHNEXUS_VOICE_EVIDENCE_POLL_SECONDS`、`SPEECHNEXUS_VOICE_EVIDENCE_BATCH_SIZE`、
`SPEECHNEXUS_VOICE_EVIDENCE_TRANSACTION_TIMEOUT_SECONDS` 与
`SPEECHNEXUS_VOICE_EVIDENCE_MAX_ATTEMPTS` 配置。

`SPEECHNEXUS_VOICE_EVIDENCE_DATABASE_URL` 必须指向与 Job/Artifact 同一可写主库：worker
在同一数据库事务里读取 Job/Artifact 并写入证据。若指向 logical replica 或按表拆
publication 的非契约拓扑，replica 上「result 已可见、Artifact 行尚未回放」的瞬时不一致
会被 `validation_report_mismatch` 判成永久拒绝。当前启动校验不检查主库身份，主库同源是
部署契约（后续可加启动断言）。

发布使用**独立的** `SPEECHNEXUS_VOICE_PUBLISHER_DATABASE_URL`，不复用 Job writer。发布角色
只获得证据/Job/Artifact/素材/绑定/发布/head/草稿/修订的读取，发布、修订、回执与素材引用的
INSERT，以及 head、目录版本、草稿 `status` 的窄 UPDATE；无可写证据、无 Job/素材写权、无
DELETE/TRUNCATE。退休角色另获素材引用四个谓词列的 SELECT 与 `released_at_us` 的窄 UPDATE。
记录角色只能 SELECT 事实并 INSERT 证据。启动按 schema 校验 publisher 的完整权限面：白名单为
14 张声明表，白名单之外任何表级或列级权限一律拒绝，schema `CREATE` 同样拒绝；表级与列级
权限分开判定，列级授权不会因表级检查为 false 而漏检。writer 或 publisher 任一不符即拒绝
启动；新增同类校验时必须同时提交真实角色拒绝用例，并用删除检查后必红证明用例有效。未配置
publisher DSN 时发布返回 503 `voice_draft_unavailable`，不会静默回退到 Job writer。旧 Job
writer 与新发布角色都必须在迁移后重新应用各自 grant 才能升级。

部署顺序：

1. 应用 `alembic upgrade head`。
2. owner 用 `voice_evidence_recorder_grants(schema, recorder_role)` 建独立记录角色，用
   `voice_publication_grants(schema, publisher_role)` 建独立发布角色；已配置
   `SPEECHNEXUS_BINDING_LIFECYCLE_DATABASE_URL` 的部署还要重跑
   `binding_lifecycle_grants(schema, lifecycle_role)`（新增素材引用列权限，否则启动校验失败）。
3. 配置 `SPEECHNEXUS_VOICE_PUBLISHER_DATABASE_URL` 指向 publisher 角色；记录进程配置
   `SPEECHNEXUS_VOICE_EVIDENCE_DATABASE_URL` 指向 recorder 角色。
4. 启动 `speechnexus-voice-evidence-worker` 自动消费已提交报告（`--once` 只跑一个批次），
   或按需执行下面的显式命令（`--report` 必须是 Artifact 提交的同一份字节，不是重新序列化的
   JSON）：

```bash
SPEECHNEXUS_VOICE_EVIDENCE_DATABASE_URL='postgresql://…' \
  speechnexus-record-voice-evidence --schema speech \
  --validation-job-id job_voice_validation --report ./validation-report.json \
  --measured-by validation-worker
```

等价入口是 `python -m speechnexus_backend.ops.record_voice_capability_evidence`；常驻入口是
`python -m speechnexus_backend.workers.voice_evidence_worker`。默认 Compose 面不启动该 worker，
需要部署在本机显式装配 recorder DSN、对象存储凭据与轮询参数；未配置或未启动时不会产生
自动证据，发布会保持 422 `evidence_missing`。旧 Job writer 不因迁移自动获得新权限。

`voice_validation` 的 target binding revision 必须在 `definition` 中声明
`logical_model`，且 `tasks` 包含 `voice_validation`；缺失或未发布时提交返回 422
`model_binding_not_published`，任务不支持时返回 422 `model_binding_task_not_supported`。
`POST /v1/nexus/jobs` 的泛化 validation 入口同样从候选修订注入该 binding，调用方无需自行
选择 revision；不存在的修订返回 404，陈旧 head 返回 409，非候选返回 422。

## 验证与接收边界

`tests/integration/test_voice_publications_pg.py` 覆盖发布成功与目录回读、同键/无键重放、
同键异意图、跨 draft 键、缺失/篡改/过期证据、缺失/过期素材、builtin+custom 分页、
并发双发布、唯一索引、跨 revision 证据、发布后禁止生成与 PATCH、退休释放引用、两角色
证据只追加授权和真实 publisher 发布；`tests/integration/test_public_jobs_http.py` 覆盖
独立 publisher DSN 的组合根装配与拒绝复用 Job writer；
`tests/integration/test_voice_publication_migration_pg.py` 覆盖 0047 upgrade/downgrade 守卫与
重复 upgrade；`tests/unit/backend/test_voice_publications_http.py` 覆盖 201/200/400/409/422/503。
`tests/unit/backend/test_voice_creation_jobs.py` 与 `test_voice_drafts_http.py` 覆盖 Job 重放、
生成校验器、严格输入、Host/Origin、状态修改拒绝、错误区分、candidate 回执/Artifact 反例、
精确修订查询、修订提交确认丢失的 503 形状，以及创建确认丢失时带键回放与无键 409 的分支。
`tests/integration/test_voice_evidence_worker_pg.py` 在真实 PG 与 recorder 身份上覆盖
自动消费、重复消费只保留一行、扫描自愈中断窗口、替换报告字节被拒、1 ms 静音或伪造
passed 报告被拒、账本写失败的有界重试与恢复、非终态 Job 拒绝、三类坏 result 分别钉住
`validation_result_invalid`/`validation_report_mismatch` 且不阻断后续 Job、同一
`updated_at_us` 的 keyset 分页，以及 REFERENCES/TRIGGER/只读表列级 INSERT、证据表
DELETE/TRUNCATE、schema CREATE、SET ROLE、对象 owner、同级 schema 与 `public` 内
`PUBLIC` 授权越权一律拒绝启动。`tests/integration/test_voice_evidence_index_migration_pg.py` 验证 0048
索引的创建、谓词、降级删除与重复 upgrade。`test_voice_evidence_recording.py`
覆盖按 Job 的重试预算、确定性拒绝只读一次、批量上限与稳定日志码。
`tests/integration/test_voice_validation_dispatch_pg.py` 在真实 PG 上覆盖 clone 校验的
准入→派发→报告→公开读取→无证据发布 422、最小 worker 授权角色的同链派发、1 ms 数字静音
必须 `failed` 且不可发布，以及候选 design 修订确定性 422；`test_voice_validation_dispatch.py`
覆盖 probe 文本派生、报告/结果封闭性、静音阈值与证据账本拒绝。
`tests/integration/test_voice_drafts_pg.py` 使用调用方隔离 DSN、随机 schema 与 finally DROP，
覆盖迁移、创建/读取/推进、元数据 CAS/重放、并发同键、Job 回滚、候选阈值、中文/非 BMP
字节边界、voice+ASR/TTS 混合派发、修订追加/回放/陈旧 head、校验目标与报告读取、
泛化 Job 的 binding 注入与 404/409/422、损坏校验结果读取为 503，以及正式 lifespan 权限
装配。`test_voice_draft_revisions_migration_pg.py` 单独验证 0043 回填、同一 schema 内 kind
CHECK 过滤，以及有 validation Job 时 downgrade 拒绝且保留 0043。
`test_voice_draft_previews_migration_pg.py` 验证 0044 只扩 kind、upgrade/downgrade/upgrade
往返，以及存在 preview Job 时 downgrade 明确报错且保留 0044。预览用例覆盖同键重放跨 head
推进、stale/unknown draft/unknown revision、候选与 receipt/ready 门槛、HTTP 400/404/409/422
形状，以及 succeeded 预览 Job 在 GET 与列表上的单数 Artifact 投影。
缺 `SPEECHNEXUS_TEST_DATABASE_URL` 时 pytest.fail；不能把缺配置当作通过。

本轮在隔离 PostgreSQL 上实际执行了草稿、混合派发与 HTTP 用例；这是单库实测，不等于
双库或目标部署验收。真实生成、Linux/CUDA、双库和正式页面接入仍未据此验收。路由门禁
未实现基线由 **13 降至 12**（本切片移除 `createVoicePreview`），契约中指向占位组件的 503 由
9 降至 8。
历史审计保留原时点记录，当前结果以门禁输出为准。

验证入口：

```sh
make contracts-route-conformance
make contracts-check contracts-drift
uv run pytest tests/unit/backend/test_voice_creation_jobs.py tests/unit/backend/test_voice_drafts_http.py
SPEECHNEXUS_TEST_DATABASE_URL=... uv run pytest tests/integration/test_voice_drafts_pg.py
SPEECHNEXUS_TEST_DATABASE_URL=... uv run pytest tests/integration/test_voice_draft_previews_migration_pg.py
```
