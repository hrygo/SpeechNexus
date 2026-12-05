# 原 runtime 意图持久投递

本单元消费 [runtime create 事务](../components/production-runtime-intents.md)已提交的完整原意图，
属于 A01 #20 / A03 #22；不新增公开 API 或另一套 wire DTO。PostgreSQL 是唯一产品数据库，
InnoDB 仅验证相同协调 SQL、约束和最小权限。固定 HTTPS 规则见[客户端](../components/runtime-controller-client.md)。

## 持久状态与恢复

`0008_runtime_delivery` 在冻结的0001–0007迁移后新增 A 私有表
`runtime_intent_deliveries`，与 outbox 事件一一对应。新的 create 在同一事务写入完整请求、
原摘要、outbox 和 unsent 账本；任何一步失败全部回滚。升级只把旧的未确认 runtime 事件
收纳为 unknown，不改写旧事件/Job/原请求；没有账本不能证明从未发送。迁移不访问控制器，
重复升级为 no-op，破坏性 downgrade 拒绝执行。

| 阶段 | worker 行为 | 能证明的事实 |
| --- | --- | --- |
| unsent | 认领后重新检查当前 head/generation、原 deadline、意图状态和预算形态 | 只有新建同事务记录证明尚未开始投递 |
| unknown | 只 GET 原 node/intent；首次允许 POST 前必须先提交该标记 | 可能发送，不能推断物理占用或不存在 |
| acknowledged | 原响应身份/绑定/内存等经既有 codec 验证后，同事务写账本与 outbox ACK | 控制器识别原身份；不证明 ready、资格、停止或释放 |
| blocked | 原记录损坏或身份/摘要不符时保留原数据供受控诊断；[操作员登记](register-engine.md)也将无需控制器投递的未发送记录标为 `operator_attested` | worker 不外发；该状态本身不证明物理释放或预算归还 |

fresh 请求的 before-wire 标记必须提交成功才获得一次 POST 许可；失去提交回执就没有许可。
任何已开始请求，即使本次调用报告尚未发送，也不能自动变回 unsent。unknown 可在原 deadline
之后查询；404、认证失败、HTTP取消、超时和 worker 退出都不是未外发或物理释放证明。
字节上限内仍可能有过深嵌套的损坏原记录；结构解码的 `RecursionError` 归一为
既有 invalid_record/blocked，保留原命令与预算，使后续健康事件可继续处理。
首次请求已过期或被当前 head 替代时也只查询，不再次启动旧实例。B 的持久 fence/generation
与 STOP tombstone 防止 stop 后迟到的 unseen prepare 复活；A 不修改 B 的实现。

认领只锁私有账本，按配置的目标节点过滤，使用 bounded lease、holder/version CAS 与
`SKIP LOCKED`。HTTP 完全在数据库事务之外。ACK 取得账本和 outbox 必要锁后再次核对
数据库时钟/租约，旧 holder 不能在实际锁等待后收尾；两份 ACK 同事务。存储只有数据库
保证已回滚的 deadlock/serialization 错误可有界重试，结果未知的连接/提交错误不重执行。
延迟查询保留 unknown 并设置有界 backoff；崩溃后租约到期允许其他 worker 查原身份。

发送前标记已经提交、但进程未真正发送的窗口会保守停在 unknown。GET 404 不能自动解除该
状态；需要后续可信节点/协调证据，不能为获得进展而补发新身份或释放预算。

升级编排须先停止旧版本 runtime create 写入，确认所有旧创建事务结束，再由独立迁移身份升级、
由部署身份核对并补齐 core create 与专用 delivery 角色授权，然后启用同版 writer/worker。
不能让不写新账本的旧 writer 在 adoption 后继续创建事件；本单元没有声明跨版本滚动写兼容。
若发现无账本的未确认事件，暂停相关写入并由 owner 核对原身份后保守补记 unknown，不能
在 worker 中自动补成 unsent。上述是发布顺序约束，本轮未执行部署或修改实际部署权限。

## 独立 worker 与显式配置

安装 backend wheel 后运行 `speechnexus-runtime-delivery-worker`；`--once` 只执行一个有界
批次。一个进程绑定一个控制器节点，可按节点部署多个副本；并发权威在共享 PG 租约，
不依赖进程内全局锁。该入口不随 API 隐式启动，不需要 S3，不执行 migration/grant。
仓库的 [Compose 基线](../../deploy/compose.yaml)没有装配该 worker；需要投递时须由目标部署
显式提供独立进程、配置和授权，不能仅凭启动 Compose 推断它已运行。
双机 Kubernetes 的可选入口见[集群投递装配](../../deploy/cluster/README.md#受管意图的-https-投递与首次观察)。

除标明可选的 CA 文件外，以下变量必须显式设置；凭据由部署的秘密注入渠道提供，不写入仓库或命令日志：

| 环境变量 | 含义 |
| --- | --- |
| `SPEECHNEXUS_PROCESS_ROLE` | `job-worker` |
| `SPEECHNEXUS_NODE_ID` / `SPEECHNEXUS_INSTANCE_ID` | 本进程的节点与实例身份，组合为认领 holder |
| `SPEECHNEXUS_RUNTIME_DELIVERY_DATABASE_URL` | 显式 host/database/user 的专用非 owner PG 连接 |
| `SPEECHNEXUS_RUNTIME_DELIVERY_DATABASE_SCHEMA` | 已由迁移身份升级的明确 schema |
| `SPEECHNEXUS_RUNTIME_DELIVERY_TARGET_NODE_ID` | 原请求所属控制器节点 |
| `SPEECHNEXUS_RUNTIME_DELIVERY_CONTROLLER_ADDRESS` | 固定私有/loopback IP 字面量 |
| `SPEECHNEXUS_RUNTIME_DELIVERY_CONTROLLER_PORT` | HTTPS 端口，无隐式默认 |
| `SPEECHNEXUS_RUNTIME_DELIVERY_CONTROLLER_TOKEN` | 该节点组件 bearer token |
| `SPEECHNEXUS_RUNTIME_DELIVERY_CA_FILE` | 可选 CA 文件；省略时用系统信任，仍验证证书链及 IP SAN |

其余同前缀参数：`LEASE_SECONDS=30`、`CALL_TIMEOUT_SECONDS=3`、
`STORAGE_TIMEOUT_SECONDS=3`、`INTERVAL_SECONDS=1`、`RETRY_SECONDS=1`、`BATCH_SIZE=8`。
lease 必须大于 call + 3×storage + 1 秒；单批 1–32。时间均须为有限数：lease 为 `(0, 300]` 秒、call 为 `(0, 1800]` 秒、storage 为 `(0, 30]` 秒、interval 为 `(0, 300]` 秒、retry 为 `[0.1, 300]` 秒；各项范围和上述组合约束同时生效。
进程不读 dotenv，不从 queued command 选择端点，不使用代理、不跟随重定向或自动重试 POST。
SIGINT/SIGTERM 在原请求之间停止，当前有界调用完成后关闭自己的连接；不向控制器发 STOP。
输出只有批次计数和固定错误分类，不输出原正文、响应、内部地址或凭据。
记录级查询失败可以保留 `unknown` 并按 backoff 再查；若批次调用的异常上抛到入口，进程会以
固定的 unavailable 消息退出，循环不会自行重启。部署需监控并按原持久身份恢复，不能把进程
重启当作允许补发或释放预算的证据。

`runtime_delivery_grants(schema, role)` 为独立部署/迁移身份生成最低授权：读取必要原意图、
head/实例列，更新私有投递状态和 outbox 的 delivered 时间；无 INSERT/DDL/DELETE、
原命令/摘要更新、预算/配额/拓扑修改权。core A create 角色仅增加新账本 INSERT，B 无账本
读取或锁定权。实际权限须用非 owner 连接验证；启动检查分别核对 SESSION_USER 与
CURRENT_USER，拒绝 superuser、schema CREATE 及数据库/表 owner 的角色成员身份，
包括 NOINHERIT 后仍可切换到 owner 的成员。受限启动 role 不能掩盖登录角色的权限；
检查不执行 SET/RESET ROLE 或变更授权。它不宣称审计了所有数据库全局权限，部署仍需
独立核对授权。

<a id="写入受管实时意图"></a>
## 写入受管语音意图

`speechnexus-manage-runtime-intent` 是应用面的一次性部署命令。`prepare` 从 API 同一份经评审的语音配方
选定阶段，固定实例、节点、Gateway、池、模板、绑定、manifest 和六维资源计划。目标池及其 owner、宿主容量和拓扑
由协调库提供。`stop` 按原 prepare 的节点、意图 ID 和请求摘要读取已存受管计划。协调库在同一事务中核对 owner、fencing、代次和 head 版本，并提交 pending 意图、outbox 和投递账本。
首次 prepare 同时预留峰值资源。已存在的 head 使用其确切版本；替换代次须高于 `generation_high_water`，并满足原代次的停止与释放判据。

目标协调库完成迁移后，由部署身份配发 `sn_managed_runtime_intent`。`SN_ADMIN_DSN` 和
`SPEECHNEXUS_MANAGED_INTENT_ROLE_PASSWORD` 由部署密钥来源提供。首次按下列命令安装，授权重放追加 `--grants-only`。

```bash
uv run --all-packages python deploy/cluster/provision-roles.py --managed-runtime-intent-only
```

向命令注入该角色自己的 `SPEECHNEXUS_MANAGED_INTENT_DATABASE_URL`，并将 `SPEECHNEXUS_MANAGED_INTENT_OWNER_ID`
设置为目标池的当前协调 owner。实时 ASR 的 `--lane asr` 使用 `SPEECHNEXUS_REALTIME_ASR_RECIPE_FILE`，
实时 TTS 的 `--lane tts` 使用 `SPEECHNEXUS_REALTIME_TTS_RECIPE_FILE`。文件 ASR 的 `--lane file-asr`
使用 `SPEECHNEXUS_TRANSCRIPTION_RECIPE_FILE`，其阶段固定至 `asr-batch`。文件 TTS 的 `--lane file-tts`
使用 `SPEECHNEXUS_SPEECH_RECIPE_FILE`，其阶段固定至 `tts-batch`。配方文件归运行 UID 所有，采用绝对路径和
`0600` 或更严格的权限。意图提交后由投递 worker 启动目标代次，节点观察与音色资格由各自的受限入口提交。
`recipe_digest` 取审核的配方摘要。`fencing_token` 从当前池账本读回。`deadline_at` 是保留原文的 RFC 3339 截止时间，
其上限取配方的 `admission_expires_at_us`。实时通道还受批准的实时资格窗口约束。下例用于首次 prepare，替换已有 head 时给两次调用追加相同的 `--expected-head-version`。

```bash
prepare=(speechnexus-manage-runtime-intent --database-schema "$schema" prepare
  --lane "$lane" --stage-id "$stage_id" --recipe-digest "$recipe_digest"
  --generation "$generation" --intent-id "$intent_id"
  --fencing-token "$fencing_token" --deadline-at "$deadline_at")
"${prepare[@]}" --preview
"${prepare[@]}" --request-digest "$request_digest"
```

将预览输出的 `target_node_id`、`intent_id`、`request_digest` 保存到部署记录，用其中的摘要提交。`committed` 与
`pending` 表示协调事务已经提交。原请求由独立投递 worker 消费，后续观察另行确认 READY 或停止。结果为 `unknown` 或进程没有返回回执时，
用同一组预览身份查询原记录，等待结果可归属后由协调者处理。

```bash
speechnexus-manage-runtime-intent --database-schema "$schema" query \
  --target-node-id "$target_node_id" --intent-id "$intent_id" --request-digest "$request_digest"
```

关闭原代次时，指定原 prepare 的准确身份和摘要，并为 stop 分配自己的 `stop_intent_id`。`head_version` 取账本当前 head 版本。
文件 ASR（`asr-batch`）使用账本中该受管代次的原 prepare。stop 的预览只读取原 prepare，提交推动实例进入 draining 并保留该代次的基线占用。

```bash
stop=(speechnexus-manage-runtime-intent --database-schema "$schema" stop
  --target-node-id "$target_node_id" --prepare-intent-id "$intent_id"
  --prepare-request-digest "$request_digest" --intent-id "$stop_intent_id"
  --expected-head-version "$head_version" --fencing-token "$fencing_token"
  --deadline-at "$stop_deadline_at")
"${stop[@]}" --preview
"${stop[@]}" --request-digest "$stop_request_digest"
```

该身份仅具有原意图创建事务的 DML。投递回执、就绪收据和可信停止仍由各自的受限身份或生产观察路径写入。

## 结算原停止意图

在 stop 已投递后运行 `speechnexus-manage-runtime-intent settle-stop`。它按节点、stop 意图 ID 和请求摘要读取协调库的原命令，
经私网 TLS 从该节点的 `verified-stop` 查询同一实例和代次的释放检查点。检查点须包含退出状态、原运行容器身份和已释放事实，
且与原 stop 命令一致。证据缺失或不匹配时返回 `reconciliation_required` 并保留占用。观察允许在原 stop 的截止时间之后执行。

目标协调库完成迁移后，由部署身份配发 `sn_managed_runtime_stop`。`SN_ADMIN_DSN` 与
`SPEECHNEXUS_MANAGED_STOP_ROLE_PASSWORD` 由部署密钥来源提供。首次安装使用以下命令，授权重放追加 `--grants-only`。

```bash
uv run --all-packages python deploy/cluster/provision-roles.py --managed-runtime-stop-only
```

向命令注入该角色的 `SPEECHNEXUS_MANAGED_STOP_DATABASE_URL`。使用 `--query-only` 读取 `instance_version`、`intent_version`
和 `base_budget_released`。应用观察时沿用同一身份和摘要，注入当前池的 `SPEECHNEXUS_MANAGED_INTENT_OWNER_ID`、
节点组件的 `SPEECHNEXUS_MANAGED_STOP_CONTROLLER_TOKEN`，并传入已配置的节点 HTTPS 地址、端口和信任 CA。

```bash
settle=(speechnexus-manage-runtime-intent --database-schema "$schema" settle-stop
  --target-node-id "$target_node_id" --intent-id "$stop_intent_id"
  --request-digest "$stop_request_digest")
"${settle[@]}" --query-only
"${settle[@]}" --expected-instance-version "$instance_version" \
  --expected-intent-version "$intent_version" --controller-address "$controller_ip" \
  --controller-port "$controller_port" --controller-ca-file "$controller_ca"
```

协调事务以当前 owner、fencing 和行版本核对停止事实。仍有未释放租约、未清理提交或未终结的同代意图时，
事务记录停止事实并保持 `reconciling` 和基线占用。待清理完成，用 `--query-only` 取最新版本，再观察同一 stop。
命令以原 stop `succeeded` 且 `base_budget_released: true` 为结算完成条件，退出 `0`。
退出 `3` 表示尚无结算完成证据。应答丢失、版本冲突或协调未决时，先查询同一 stop 的已存结果和预算再推进。

## 应用首次就绪收据

`speechnexus-observe-managed-prepare` 支持 `asr-batch`、`tts-batch`、`asr-realtime` 和 `tts-realtime`。输入 `--evidence-file`
是运行 UID 所有、权限为 `0600` 的审核文件。`image_digest`、`template_digest` 和 `controller_artifact_digest` 取自
已评审的发布原件。`observation_digest` 是原控制器响应经 `decode_observation(...).semantic_document` 规范化后的
UTF-8 SHA-256。`readiness` 是受信供应者签发的私有 `VerifiedRuntimeReadiness`，固定原实例、代次、资格和拓扑，
有效期受原生热身观测窗口约束。

文件 ASR 模板使用 `vllm_api_key_v1`，并由控制器向 `/v1/audio/transcriptions` 发送固定摘要的 multipart 预热请求。
审批文件固定包含该预热定义的模板摘要。

实时池同时验证控制器当前仍持有原生进程，以及运行中的 Gateway 用该代次的凭据可读到同一批准模型。Gateway 的匿名目录读取
须遭拒绝。`tts-realtime` 首次就绪与续证还要求同代次的退役查询拒绝匿名请求，并用原关联 ID 为未提交的探针返回 `retired: null`。
该校验使用[私有退役查询契约](../../contracts/internal/realtime-tts-engine.openapi.yaml)。

提交实时池的协调事务前，命令要求控制器和 Gateway 的观测均在 30 秒内。当前 owner、fencing、head、版本与占用由协调事务核对，
原收据落库与峰值预算转为稳态预算在同一事务提交。模型与音色资格来自同代次的批准证据。

协调库迁移完成后，由部署身份配发 `sn_managed_runtime_prepare`。部署密钥来源提供 `SN_ADMIN_DSN` 和
`SPEECHNEXUS_MANAGED_PREPARE_ROLE_PASSWORD`，授权重放追加 `--grants-only`。

```bash
uv run --all-packages python deploy/cluster/provision-roles.py --managed-runtime-prepare-only
```

向命令注入 `SPEECHNEXUS_MANAGED_PREPARE_DATABASE_URL` 和 `SPEECHNEXUS_MANAGED_PREPARE_CONTROLLER_TOKEN`。
实时观察还需要 `SPEECHNEXUS_MANAGED_RENEWAL_GATEWAY_TOKEN`。下例使用两个私网 TLS 源。`gateway_origin`
使用已签发 IP SAN 的字面私网地址与端口。文件 ASR 和文件 TTS 的首次观察使用原生热身证据和审核收据，命令可省略两个 Gateway 选项。

```bash
observe=(speechnexus-observe-managed-prepare --database-schema "$schema"
  --target-node-id "$target_node_id" --intent-id "$intent_id" --request-digest "$request_digest")
"${observe[@]}" --query-only
"${observe[@]}" --owner-id "$owner_id" --expected-instance-version "$instance_version" \
  --expected-intent-version "$intent_version" --evidence-file "$readiness_evidence" \
  --controller-address "$controller_ip" --controller-port "$controller_port" \
  --controller-ca-file "$controller_ca" --gateway-url "$gateway_origin" --gateway-ca-file "$gateway_ca"
```

从 `--query-only` 取两个行版本，未知提交同样按原身份查询。`has_recorded_readiness` 表示历史收据存在，当前准入以代次和时效为准。

## 受管语音续证

`speechnexus-renew-managed-readiness` 使用原 prepare 的节点、意图与请求摘要、池 owner、稳定的
`renewal_id` 和当前收据的 `readiness_receipt_digest`。从 `speechnexus-engine-readiness` 查看
后者。使用实际运行的节点 HTTPS 端点和网关 HTTPS 端点，给私有 CA 显式配置 CA 文件。与网关同宿主
执行时可用字面回环地址和 HTTP。节点和网关组件凭据分别通过
`SPEECHNEXUS_MANAGED_PREPARE_CONTROLLER_TOKEN` 和 `SPEECHNEXUS_MANAGED_RENEWAL_GATEWAY_TOKEN` 注入。

协调库迁移完成后，由部署身份配发 `sn_managed_readiness_renewal`。部署密钥来源提供 `SN_ADMIN_DSN` 和
`SPEECHNEXUS_MANAGED_RENEWAL_ROLE_PASSWORD`，授权重放追加 `--grants-only`。

```bash
uv run --all-packages python deploy/cluster/provision-roles.py --managed-readiness-renewal-only
```

`SPEECHNEXUS_MANAGED_RENEWAL_DATABASE_URL` 使用该专用身份。应用按 `pool → host → head → instance → prepare`
锁定当前权威，仅向 `engine_readiness_renewals` 追加。同步 TTS、公开 Job 和实时配方准入均读取当前有效收据。两处观测
须对应同一代次与同一批准模型，完整命令按[账本契约](../../contracts/internal/managed-tts-readiness-renewal.schema.json)
随收据保存。已确认代次分歧作废该受管代次，恢复从新的 prepare 开始。

实时 ASR 的预览和复核可绑定同池内各自获批的实例。首次观察与续证均用原 prepare 的实例 ID 查询
私有 Gateway 的原生目录观测，再核对原节点、代次、绑定和批准模型。为独立受管的预览实例与复核实例分别安排续证。

首次续证安排在原收据到期前。后续收据有效期为 15 分钟，从两处观测中较早的取证时刻开始。
两处观测都须落在数据库判定前 30 秒内。
提交状态未知时用原参数和 `--query-only` 查询原结果。原 ID 在同代次后续续证或停止后仍返回原收据。
回退到旧应用版本时保留已写历史，旧版本依据首次收据到期时间停止新准入。

### 实时实例定时续证

在应用面为每个受管实时实例渲染一份 CronJob。首次收据写入后即可启用。控制器和网关端点使用
Pod 可达的私网 IP 与端口，证书 SAN 覆盖各自的 IP。凭据 Secret 按键提供 `database-url`、
`controller-token` 和 `gateway-token`。私有 CA 的 ConfigMap 分别提供 `controller-ca.crt`
和 `gateway-ca.crt`。两个端点均由系统信任时可省略 `--ca-config-map`。

```bash
python3 deploy/cluster/app-plane/render-managed-readiness-renewal.py \
  --name <cronjob名> --database-schema speech \
  --target-node-id <目标节点> --instance-id <受管实例> --pool-id <asr-realtime或tts-realtime> \
  --controller-endpoint <控制器私网IP:端口> --gateway-endpoint <网关私网IP:端口> \
  --credentials-secret <续证凭据Secret> --ca-config-map <端点CA配置>
```

使用包含续证命令的 `versions.env` 应用面镜像。将渲染产物纳入[集群发布步骤](../../deploy/cluster/README.md#发布步骤可照抄)。
Job 每 5 分钟检查一次。从同一只读数据库快照固定节点、实例所属池、当前代次的原 prepare、有效
owner 和收据链头。收据剩余超过 12 分钟时返回 `fresh`，其余情况取两处实时观测后复用原续证事务。
同一收据链头派生同一续证 ID。事务在追加前再次检查当前代次、owner、停止状态及前驱摘要。
首次发布时用 `kubectl create job --from=cronjob/<cronjob名> <一次性Job名>` 查验实际退出状态和 JSON。
`committed` 或 `replayed` 给出续证序号与到期时间，`fresh` 给出当前到期时间。`commit_unknown` 输出
原意图参数，可据此使用手动命令的 `--query-only` 查回结果。停止或迁移实例时暂停对应 CronJob。

## 验证与剩余依赖

仓库测试入口包括 [PG/InnoDB 投递事务](../../tests/integration/test_runtime_delivery.py)、[提交回执丢失](../../tests/integration/test_runtime_delivery_commit_loss.py)、[迁移](../../tests/integration/test_runtime_delivery_migration.py) 和 [原生控制器 TLS 与 worker 进程](../../tests/integration/test_runtime_delivery_tls.py)。测试代码覆盖这些场景，不代表当前环境已运行或目标部署通过；执行集成测试须使用隔离环境。

共享 PG/InnoDB 测试覆盖新建原子性、并发认领、接管/旧票据拒绝、实际锁等待过期、
最小角色、真实提交后丢失回执；实际 PG 升级验证 DDL/版本回滚和旧记录/ACL 保留。
原生 B/SQLite 与真实回环 TLS 验证正常 POST ACK、接受后丢失响应只 GET、旧事件404不补发，
以及先接受 STOP 后拒绝迟到 prepare。PG 子进程用实际安装入口验证 ENV 装配、单次运行、
SIGTERM 不发送 STOP 和 owner 连接在访问控制器前被拒绝。真实 PG 启动 role 反例覆盖
superuser/schema owner 登录被受限有效角色掩盖的情况；最小权限登录加 DML 启动 role
仍可装配，拒绝时无控制器访问/账本或预算变更，连接池关闭且日志不含连接参数/凭据。

上述 daemon、批准计划和 readiness 均为合成事实，不加载模型，不证明 GPU、网络资格、
生产 TLS 或多主机故障资格。投递 ACK 不调用 `observe_runtime`，也不推进 peak→steady 或
释放基线；观察/预算投影仍需既有窄事务及真实可信证据。节点内观察循环已有实现，受控同步 TTS 的真实 prepare、资格与停止证据见[窗口记录](../archive/audits/2026-11-03-controlled-tts-prepare.md)；完整调度与其他业务消费者仍须分别验收。本单元不关闭整个 Gate。
