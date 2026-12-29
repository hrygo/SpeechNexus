---
title: "分册 04（WS-4）：网关动态代次投影、两级 HMAC 子密钥、K8s 有界回执与 reconciler_leases 守护"
status: active
version: "3.0.0"
date: 2026-12-28
updated: 2026-12-29
parent: "../2026-12-28-architecture-optimization-blueprint.md"
slices: "S2.1, S2.2, S2.3, S2.4"
---

# 分册 04（WS-4）：网关动态代次投影、两级 `HMAC` 目标子密钥、K8s 有界回执与 `reconciler_leases` 协调守护

所属总纲：[全局架构收敛与工程优化总纲](../2026-12-28-architecture-optimization-blueprint.md) · 配套决策：[ADR 0017](../../decisions/0017-architecture-convergence-and-runtime-simplification.md) · 关联实施切片：[S2.1](07-execution-playbook-and-rollback.md#s21)、[S2.2](07-execution-playbook-and-rollback.md#s22)、[S2.3](07-execution-playbook-and-rollback.md#s23)、[S2.4](07-execution-playbook-and-rollback.md#s24)

## 1. 现状诊断与根因

实例代次 `(instance_id, instance_generation)` 当前分存协调库 `runtime_instance_heads`（及外键关联的 `engine_instances`）、`node-controller/src/speechnexus_node_controller/infrastructure/sqlite_intent_store.py` 与宿主机静态 `gateway-*-endpoint.json`（由 `deploy/cluster/render-endpoint.py` 与 `deploy/cluster/render-gateway-endpoint.py` 渲染且均硬校验 `protocol == "vllm_api_key_v1"`）三处，换代须人工执行渲染 → `config-init` → 重启网关（漏跑曾致 `#1282` 漂移 31 小时）。同时 K8s 模式下本地 SQLite 重建丢失会导致 `stop_evidence_unverified` 隔离，SQLite `+00:00` 与 HTTP `Z` 时间格式差异曾致预算修订摘要拒签；`deploy/cluster/app-plane/workers.yaml` 中共有 **6 个 CronJob**（5 个分钟级高频冷启动容器 + 1 个每小时巡检），且 `engine-readiness-renew` 硬编码了单实例名。

## 2. 目标架构与契约设计

### 2.1 执行网关 `LedgerGenerationProjector`（`runtime_instance_heads JOIN engine_instances`）与两级 `HMAC-SHA256` 目标子密钥

- **遵守既有最小密钥边界的两级 `HMAC-SHA256` 派生**：严格维持 `node-controller/src/speechnexus_node_controller/infrastructure/engine_credentials.py` 既有安全边界——**仅控制器/置备侧持有节点根密钥 `SPEECHNEXUS_CONTROLLER_ENGINE_AUTH_ROOT_KEY`（32 字节小写十六进制），执行网关绝不持有节点根密钥或节点宽域密钥**：
  ```python
  # 第 1 级（置备期 / Controller 侧）：绑定完整目标四元组派生单实例目标子密钥，仅将该子密钥注入对应网关
  target_scope = json.dumps(
      ["speechnexus.target-key.v1", host_node_id, gateway_id, pool_id, instance_id],
      ensure_ascii=True,
      separators=(",", ":"),
  ).encode("ascii")
  target_key_hex = hmac.new(bytes.fromhex(root_key_hex), target_scope, hashlib.sha256).hexdigest()

  # 第 2 级（运行期 / Controller 与持有 target_key_hex 的 Gateway 同源计算）：绑定代次与绑定修订
  gen_scope = json.dumps(
      ["speechnexus.vllm-api-key.v2", instance_generation, binding_revision_id],
      ensure_ascii=True,
      separators=(",", ":"),
  ).encode("ascii")
  vllm_api_key = hmac.new(bytes.fromhex(target_key_hex), gen_scope, hashlib.sha256).hexdigest()
  ```
- **跨端对拍确定性测试向量**（冻结于 `test_gateway_generation_projector.py`）：当 `root_key_hex = "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"`、`(host_node_id, gateway_id, pool_id, instance_id) = ("node-megacube-gb10", "gw-compute-1", "realtime_asr_pool", "instance-asr-1")` 时，`target_key_hex == "cb2e792091e9c38d62cfc6c6d771f4a3d3da1e7871e04fdf6de566ff8fd0512b"`；进一步给定 `(instance_generation, binding_revision_id) = (14, "brev-asr-06b-r1")` 时，`vllm_api_key == "91d37a1f6bfc4121fe2553e73ae7afb675119d25e9aaff09ba3837bae43c00ee"`。
- **多实例映射、根密钥轮换双槽兼容与 `pinned_generation_override` 边界**：网关支持通过 `SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEYS_FILE`（JSON `dict[instance_id, str | {"current": str, "previous": str}]`，兼容根密钥轮换窗口内现役代次与 `generation + 1` 的新旧目标子密钥平滑切换，单实例部署亦兼容 `SPEECHNEXUS_GATEWAY_INSTANCE_TARGET_KEY`）加载本网关纳管实例的子密钥映射，并提供 `pinned_generation_override`（支持按 `instance_id` 钉死 `(generation, binding_revision_id)` 及可选静态 `v1` 令牌供现役 `v1` 代次平滑排空；**该覆盖项仅作用于 `LedgerGenerationProjector` 只读代次预筛与出站引擎鉴权头，绝不绕过 `sn_gateway` 在 `submit_intent` 写事务内对 `gateway_binding_barrier`、`runtime_readiness_voids` 与实例头的权威屏障校验**）；同步更新 `deploy/cluster/render-endpoint.py` 与 `deploy/cluster/render-gateway-endpoint.py` 同时接受 `"vllm_api_key_v2"` 与过渡期 `"vllm_api_key_v1"`。
- **基于 `sn_gateway_query` 的 `JOIN` 代次预筛与 `sn_gateway` 提交屏障写事务边界**：在 `gateway_query_grants.py` 与 `role_grants.json` 中为只读角色 `sn_gateway_query` 增加 `SELECT (instance_id, current_generation) ON speech.runtime_instance_heads`（复用其既有的 `speech.engine_instances` `LEASE_INSTANCE_BINDING_COLUMNS` `SELECT` 授权，即 `packages/portable-sql/src/speechnexus_portable_sql/lease_binding.py` 定义的 `("instance_id", "instance_generation", "binding_revision_id")` 三元组）。`LedgerGenerationProjector` 经绑定 `sn_gateway_query` 的网关只读控制查询池 `control_query` 执行 `SELECT h.instance_id, h.current_generation, e.binding_revision_id FROM speech.runtime_instance_heads h JOIN speech.engine_instances e ON e.instance_id = h.instance_id AND e.instance_generation = h.current_generation WHERE h.instance_id = ?` 并缓存 `(current_generation, binding_revision_id)`（TTL `5.0s`）：收到 `requested_generation > cached.current_generation` 触发单飞查库（最小间隔 `200ms`）推进缓存；一旦缓存或单飞刷新观测到 `requested_generation < current_generation`，入口预筛立即拒绝并返回 `stale_instance_generation`。在 `5.0s` 缓存窗口尚未过期前若发生同代作废或跨代推进，网关以写角色 **`sn_gateway`** 执行的持久化 `submit_intent` 屏障写事务仍实时核验 `gateway_binding_barrier`、`runtime_readiness_voids` 与实例头权威状态并同步拒绝；读库不可达时对未知新代次 fail-closed 返回 `503` 且不写任何作废行。`workers.yaml` 中的 `endpoint-generation-check` CronJob 随本机制上线退役。

### 2.2 `node-controller` K8s 模式有界 RFC 1123 已结算回执去 SQLite 化与复用锁定 `rfc8785` 规范摘要

- **直接复用 `uv.lock` 已锁定的纯 Python `rfc8785` 轮子**：`uv.lock` 已包含零编译纯 Python 通用轮子 `rfc8785-0.1.4-py3-none-any.whl`，且 `deploy/images/verify-node-controller-image.py` 禁用包黑名单仅限 `{'av', 'speechnexus-backend', 'speechnexus-execution-gateway', 'speechnexus-contracts', 'speechnexus-media'}`。因此不在 `node-controller` 内手写 UTF-16 JCS 排序器，直接在 `node-controller/pyproject.toml` 声明 `"rfc8785>=0.1.4,<0.2"`（保持 `packages/portable-sql` `dependencies = []` 与 `node-controller.Dockerfile` `--frozen --no-build` 离线构建完全不变），在 `node-controller/src/speechnexus_node_controller/domain/canonical_json.py` 提供薄封装将所有时间戳统一归一化为 UTC 微秒 `YYYY-MM-DDTHH:MM:SS.ffffffZ` 后调用 `rfc8785.dumps` 计算 SHA-256。
- **遵守 [AGENTS.md](../../../AGENTS.md) 边界与 K8s RFC 1123 `<= 63` 字符规范的有界状态锚定**：在 `node-controller/src/speechnexus_node_controller/settings.py` 中通过 `@model_validator` 保持 `runtime == "docker"` 时 `intent_store_path` 必填非空，而在 `runtime == "k8s"` 时允许 `intent_store_path: Path | None = None`（控制器仍不直连 PG）：
  1. `prepare` 意图摘要写入引擎 Pod 不可变 Annotations（`speechnexus.io/intent-id`、`instance-generation`、`prepare-jcs-sha256`、`warmup-deadline-us`）；
  2. 首次就绪观测与停止回执写入带受管标签 `app.kubernetes.io/managed-by: speechnexus-node-controller` 的 `immutable: true` ConfigMap，名称按 RFC 1123 小写子域名规则构造为 **`sn-{ready-obs|stop-receipt}-<slug12>-<sha12>-g<gen>[-r<obs_seq>]`**（其中 `<slug12>` 为 `instance_id` 转小写、将非 `[a-z0-9]` 折叠为 `-` 并去除首尾 `-` 后截断至 `<= 12` 字符，`<sha12>` 为原始 `instance_id` UTF-8 的 SHA-256 前 12 位十六进制，固定前缀 `<= 43` 字符、为多位数 `<gen>` 与灾备 RPO 大于 0 切换后重观测 `-r<obs_seq>` 预留 `>= 20` 字符，确保总长严格 **`<= 63` 字符**且防大小写/下划线碰撞）；账本确认消费后通过 `PATCH` 在 ConfigMap `metadata.annotations` 写入 `speechnexus.io/settled-at-us`（K8s `immutable: true` 仅冻结 `data`/`binaryData`，允许更新 `metadata.annotations`），**控制器在 `speechnexus` 命名空间内执行任何 ConfigMap `patch` 或 `delete` 前必须先核验目标对象带有 `app.kubernetes.io/managed-by=speechnexus-node-controller` 标签，且仅对带有 `settled-at-us` 注解并超出每实例最近 `N=4` 代保留窗口（`< g - 3`）的历史回执执行淘汰删除**（同步在 `deploy/cluster/compute/controller-rbac.yaml` 固定 `speechnexus` 命名空间内授予 `resources: ["configmaps"]` 的 `verbs: ["get", "list", "create", "patch", "delete"]`）；
  3. **`PodNotFound` Fail-Closed 规则**：若目标引擎 Pod 在调用 `stop` 前已被驱逐或 GC 清理且无已落盘 `sn-stop-receipt-*`，控制器返回 `stop_evidence_unverified` 使账本保持 `quarantine`。
- **在线收养 CLI 契约与 PVC 过渡策略**：在 `node-controller/src/speechnexus_node_controller/main.py` 新增一次性维护模式 `speechnexus-node-controller --adopt-live-pods --ledger-snapshot <json_path>`（输入 JSON 固定包含 `schema_version: 1` 与 `instances: [{"instance_id", "current_generation", "pod_uid", "image_digest", "binding_revision_id"}]`）——核对现役引擎 Pod UID、镜像摘要与代次全部匹配后幂等补写注解与观测 ConfigMap 并以退出码 `0` 退出；任一项失配则**零 K8s 写入并以退出码 `2` 中止输出差异清单**。`controller-deployment.yaml` 在首发切换版本保留 `controller-state` PVC 为 `readOnly: true` 供镜像回退，下一稳定版本移除 PVC。

### 2.3 复用既有 `(runtime, digest_kind, digest)` 模型的 `speechnexus-python` 双运行时镜像清单成对校验

应用面控制/Worker Pod 运行于 k3s（`containerd`），而算力面宿主机 `execution-gateway` 运行于 `docker` Compose，二者同源消费 `python.Dockerfile` 镜像族。因此直接复用 `deploy/cluster/image-inventory.json` 与 `deploy/images/verify-image-inventory.py` 既有的 schema v1（`runtime: "containerd" | "docker"`、`digest_kind: "containerd_manifest" | "docker_config"`、`digest: "sha256:..."` 及 `approved-templates.json` 交叉核验），在 `verify-image-inventory.py`、`tests/ci/test_image_inventory.py` 与覆盖 `deploy/cluster/app-plane/render-config.py` 的 `tests/ci/test_render_config_topologies.py` 中补齐跨应用面（k3s `containerd`）与算力面（`docker`）共享镜像（含 `speechnexus-python` 各裁剪 tag）的双运行时成对登记完整性断言。

### 2.4 基于 `speech.reconciler_leases` 遵循 ADR 0016 §7.1 锁后时间探针围栏的双副本 `speechnexus-reconciler`

新增单行选主表 `speech.reconciler_leases(lease_key VARCHAR(64) COLLATE "C" PRIMARY KEY, owner_id VARCHAR(128) COLLATE "C" NOT NULL, lease_until TIMESTAMPTZ NOT NULL, fencing_token BIGINT NOT NULL CHECK (fencing_token >= 1), version BIGINT NOT NULL DEFAULT 1 CHECK (version >= 1))` 及专属窄角色 `sn_reconciler_lease`（授予 `SELECT, INSERT, UPDATE (owner_id, lease_until, fencing_token, version)` 并纳入 `sn_reconciler_mux`）。部署 `Deployment/speechnexus-reconciler`（生产 `replicas=2`、开发 `replicas=1`，租约 TTL `30s`、续租间隔 `10s`、单轮协调事务 `statement_timeout = 10000ms`，无需创建对外 `Service`，在 Pod 本地端口 `8081` 分离暴露 `/livez` 事件循环活性探针与 `/readyz` 就绪探针——仅 `/readyz` 在任一启用循环完成水位落后 `> 3 × interval` 时返回 `503`，避免数据库短时锁争用触发双副本 Liveness 连环重启）：

- **全局三级锁序与锁后完整 [ADR 0016](../../decisions/0016-database-portability-core.md) §7.1 权威探针协议**：为严格遵守 [可移植数据契约](../../architecture/database-portability.md) §7.1 并与 `keyed_lock.py` 兼容，固定全局锁序为 **`Level 0: speech.reconciler_leases`（仅 `reconciler` 进程访问，API/网关从不加锁） → `Level 1: speech.coordination_keyed_locks`（按 `bucket_no` 升序） → `Level 2: 业务租约/就绪/取消行`**。主副本每笔协调写事务按以下 4 步执行：
  1. 开启写事务前先从独立 `time-probe-pool`（`max_size=1`，与 `write-mux=1` 1:1 配平）预取专用探针连接；
  2. 开启写事务后**第一把锁**执行 `SELECT owner_id, lease_until, fencing_token FROM speech.reconciler_leases WHERE lease_key = 'reconciler_leader' FOR UPDATE` 并断言 `owner_id == self_id` 且 `fencing_token == held_token`；
  3. 按固定锁序执行本轮 Level 1 / Level 2 协调写入；
  4. **在全部可能发生锁等待的 DML 完成后、`COMMIT` 之前，在预取的专用探针连接上执行完整 §7.1 权威探针读取 `(CURRENT_TIMESTAMP, schema_rev, schema_fingerprint, authority_epoch)`，断言 `lease_until > t_probe` 且 `schema_fingerprint` / `authority_epoch` 与启动持租基线一致**（任一失配或探针异常立即 `ROLLBACK` 整笔事务并退回备态；若 `COMMIT` 抛 `CommitUnknownError` 同样禁止盲目重试写入，立即退回备态重新观测账本与选主行；对 `node-controller` 的外部 HTTP 控制调用继续由 `resource_pools.fencing_token` 单调围栏保护）。
- **`deploy/cluster/app-plane/workers.yaml` 全部 6 个 CronJob 的收敛映射**（原有单次 CLI 入口全部保留）：

| `deploy/cluster/app-plane/workers.yaml` 现存 CronJob | 现行调度频率 | 收敛后归属、固定周期与处置动作 |
| --- | --- | --- |
| `CronJob/engine-readiness-renew`（及 `render-managed-readiness-renewal.py` 产物） | `*/5 * * * *`（高频） | 并入 `reconciler.readiness_renew_loop`（`60s`），从账本动态扫描全部 `ready` 池实例，消除硬编码 `--instance instance-asr-1` |
| `CronJob/lease-reconciler` | `*/5 * * * *`（高频） | 并入 `reconciler.lease_reconcile_loop`（`15s`）后下线 CronJob |
| `CronJob/job-cancellation` | `* * * * *`（高频） | 并入 `reconciler.cancellation_reconcile_loop`（`15s`）后下线 CronJob |
| `CronJob/runtime-check` | `*/7 * * * *`（高频） | 并入 `reconciler.runtime_audit_loop`（`120s`，指标 `sn_runtime_invariant_violations`）后下线 CronJob |
| `CronJob/endpoint-generation-check` | `*/5 * * * *`（高频） | 随 S2.1 网关 `LedgerGenerationProjector` 移除静态端点代次依赖后直接退役删除 |
| `CronJob/engine-readiness` | `17 * * * *`（每小时） | 并入 `reconciler` Prometheus 指标 `sn_readiness_ttl_remaining_seconds` 与告警日志后下线 CronJob |

## 3. WS-4 验收判据与「注入即失败」反例

- **反例 1（`JOIN` 代次投影、确定性测试向量对拍、免重启换代与屏障写拦截）**：校验两级 `HMAC-SHA256` 输出与 §2.1 冻结测试向量逐字节一致；网关仅持 `target_key`（无根密钥）且进程不重启，推进账本 `13 -> 14` 后第 `14` 代请求经单飞 `JOIN` 刷新放行，紧接注入第 `13` 代请求立即拒绝并返回 `stale_instance_generation`；在 `5.0s` 缓存窗口内（或启用 `pinned_generation_override` 时）向 `runtime_readiness_voids` 写入第 `14` 代作废记录后，`sn_gateway` `submit_intent` 屏障写事务仍实时拒绝提交。
- **反例 2（RFC 1123 `<=63` 字符 ConfigMap 命名、标签校验、已结算 `N=4` 清理与 `PodNotFound` fail-closed）**：注入含大写、下划线与超长后缀的 `instance_id="ASR_Qwen3_GPU0_Long_Instance_Identifier"` 及多位数代次 `g=10000, r=12`，生成的 ConfigMap 名符合 RFC 1123 且严格 `<= 63` 字符；控制器拒绝对不带 `app.kubernetes.io/managed-by=speechnexus-node-controller` 标签的 ConfigMap 执行 `patch`/`delete`；删重建 Controller Pod 后原实例观测与 `stop` 正常结算；推进并通过 `settled-at-us` 注解确认结算至第 `6` 代后该实例已结算 ConfigMap 数量 `<= 4`（未带 `settled-at-us` 的回执不被提前淘汰）；模拟 Pod 被外部强删且无停止回执时，`stop` 返回 `stop_evidence_unverified`。
- **反例 3（Reconciler 锁等待越期或 `authority_epoch` 变更后提交前拦截）**：模拟旧 Leader 在取得业务锁或执行 DML 期间阻塞越过 `30s` `lease_until`（或主库切换推进 `authority_epoch`）：一侧验证备副本阻塞在 `reconciler_leases` `FOR UPDATE` 上直至旧事务结束；另一侧验证旧 Leader 在 `COMMIT` 前执行专用连接完整探针检测到 `t_probe >= lease_until` 或 `authority_epoch` 变化时立即主动 `ROLLBACK` 并退回备态（`/livez` 保持 `200` 不触发误杀），备副本随后推进 `fencing_token` 接管，全程零越期提交与零双写。

[← 上一分册：WS-3 Schema 授权同源与迁移屏障](03-ws3-schema-grants-and-migrations.md) · [返回总纲](../2026-12-28-architecture-optimization-blueprint.md) · [查看 S2.1–S2.4 实施规格](07-execution-playbook-and-rollback.md#s21) · [下一分册：WS-5 唤醒总线与版本化媒体管线 →](05-ws5-wakeup-admission-and-media.md)
