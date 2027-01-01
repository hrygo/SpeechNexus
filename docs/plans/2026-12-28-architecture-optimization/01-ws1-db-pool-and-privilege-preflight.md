---
title: "分册 01（WS-1）：单事务角色多路复用连接池与批量权限预检"
status: active
version: "3.0.0"
date: 2026-12-28
updated: 2026-12-29
parent: "../2026-12-28-architecture-optimization-blueprint.md"
slices: "S1.1, S1.2"
---

# 分册 01（WS-1）：单事务角色多路复用连接池与批量权限预检

所属总纲：[全局架构收敛与工程优化总纲](../2026-12-28-architecture-optimization-blueprint.md) · 配套决策：[ADR 0017](../../decisions/0017-architecture-convergence-and-runtime-simplification.md) · 关联实施切片：[S1.1](07-execution-playbook-and-rollback.md#s11)、[S1.2](07-execution-playbook-and-rollback.md#s12)

## 1. 现状诊断与根因

`backend/src/speechnexus_backend/runtimes/settings.py` 当前声明了 23 个独立 DSN 字段，在全特性单进程装配链（`main.py` → `transcription_runtime.py` → `speech_runtime.py` → `app.py`）下打开 17 个独立 `PsycopgPool`，单副本峰值连接数约 76 条；同时 `startup_privileges.py` 在冷启动阶段逐表逐列调用 `pg_catalog.has_*_privilege`，产生数百次串行数据库往返。在多副本水平扩容或 [双中心主备架构](../2026-11-21-architecture-optimization.md) 下，物理连接数与冷启动耗时直接挤压 PostgreSQL `max_connections=200` 预算。

## 2. 目标架构与契约设计

### 2.1 符合 ADR 0016 边界的驱动层封装与高敏角色硬隔离

- **可移植驱动层边界**：`domain` 与 `application` 层不感知数据库角色切换；复用 `packages/portable-sql/src/speechnexus_portable_sql/pool.py`、`psycopg_pool_driver.py`（含 `CHECK_BORROWED_CONNECTION` 与 `?` 参数转换）与 `transaction.py`，遵循 [ADR 0016](../../decisions/0016-database-portability-core.md) 新增 `role_pool.py`（仅面向首发 PostgreSQL 16/18 实现 `SET LOCAL ROLE`，`dedicated` 模式回退为按角色独立池，并在 `packages/portable-sql/src/speechnexus_portable_sql/__init__.py` 公开重导出 `PsycopgRoleScopedPool`、`RoleScopeClosedError` 与 `UnscopedRoleError`）。同时支持默认元组行 `ContractCursor` 与 `backend/src/speechnexus_backend/speech/infrastructure/postgres_pool.py` 使用的 `dict_row` + `PortableCursor`（`SpeechConnection`）行工厂参数，确保既有 `SpeechPool` 调用方无需改写结果解包逻辑。
- **零权限进程载体登录角色**：新增零直接表/列权限且无 `TEMP` 建临时表权限（`REVOKE TEMP ON DATABASE ...`）的进程载体登录角色 `sn_api_mux`（供 `speech-api`）、`sn_realtime_mux`（供 `realtime-gateway`）与 `sn_reconciler_mux`（供 `speechnexus-reconciler`），均设为 `LOGIN NOINHERIT` 并仅按 `role_grants.json` 的 `carrier_memberships` 授予对应平面所需的 `ALLOWED_MUX_ROLES` 成员关系。
- **高敏隔离约束**：`sn_quarantine_release`、`sn_managed_runtime_budget`、`sn_operator_attestation`、`sn_builtin_source_approver` 及任何 schema owner 角色不得授予任何常驻 `sn_*_mux` 载体；受控运维动作继续通过独立 CLI DSN 注入。

### 2.2 `RoleScopedTransaction` 单事务封锁、`autocommit=True` 流水线与 `savepoint` 兼容契约

```python
# packages/portable-sql/src/speechnexus_portable_sql/role_pool.py 核心接口契约
class RoleScopeClosedError(RuntimeError): ...


class UnscopedRoleError(RuntimeError): ...


class RoleScopedTransaction(Protocol):
    @property
    def cursor(
        self,
    ) -> Cursor: ...  # 暴露受控代理游标（ContractCursor 或 PortableCursor(dict_row)），兼容 insert_if_absent / hold_quota
    def execute(self, sql_text: str, params: Sequence[object] = ()) -> Cursor: ...
    def savepoint(self, name: str = "portable_sql_sp") -> AbstractContextManager[None]: ...
    def commit(self) -> None: ...  # 仅允许显式调用一次；传输异常统一翻为 CommitUnknownError
    def rollback(self) -> None: ...  # 调用后立即封锁当前事务句柄


class PsycopgRoleScopedPool:
    @contextmanager
    def transaction_as_role(
        self, role: str, *, read_only: bool = False, statement_timeout_ms: int = 3000
    ) -> Iterator[RoleScopedTransaction]: ...
```

- **不变量 1（`autocommit=True` 原生连接、1-RTT 合并初始化与受控游标守卫）**：`PsycopgRoleScopedPool` 将底层物理连接配置为 `autocommit=True`（初始化固定 `search_path` 与 `TIME ZONE 'UTC'`），借出时先核验 `role in allowed_roles`（否则抛 `UnscopedRoleError`），再在同一 `psycopg3` pipeline 批次内显式发送 `BEGIN READ ONLY`（或 `BEGIN`）与 `SELECT pg_catalog.set_config('role', ?, true), pg_catalog.set_config('statement_timeout', ?, true)`，以 **1 次网络往返**进入受限角色事务块，并**立即断言返回的生效角色名等于目标 `role` 且 `conn.info.transaction_status == TransactionStatus.INTRANS`**（不符则立即 `ROLLBACK`、销毁连接并抛 `UnscopedRoleError`）。`role_pool.py` 的受控代理游标在不修改 `transaction.py` 的前提下直接拦截语句文本：全程禁止非 `LOCAL` 的会话级 `SET` 与会话级 `pg_advisory_lock`，且在 `savepoint()` 活跃深度 `> 0` 时禁止任何 `SET [LOCAL] ROLE`、`set_config('role',...)` 或 `statement_timeout` 变更，无缝兼容 `transaction.py`（`insert_if_absent`）、`budget.py` 与 `claims.py`。
- **不变量 2（Fail-Closed 默认回滚，禁止退出隐式提交）**：退出 `transaction_as_role` 上下文时，若调用方未显式调用 `tx.commit()`，驱动层一律执行 `ROLLBACK`，避免条件分支提前返回时静默提交未完成写入。
- **不变量 3（单事务生命周期封锁）**：一旦调用 `tx.commit()` 或 `tx.rollback()`，句柄立即置为 `closed`；任何后续 `tx.execute(...)` 或 `tx.cursor` 操作立即抛 `RoleScopeClosedError`，阻止在同一借用期内因 `SET LOCAL ROLE` 随首笔事务结束失效而退回载体角色。
- **不变量 4（`CommitUnknownError` 保真）**：`tx.commit()` 期间若遭遇底层连接重置或网络超时，按 [ADR 0016](../../decisions/0016-database-portability-core.md) §7.1 翻译为 `CommitUnknownError`，上层只按原幂等键查询恢复。
- **不变量 5（干净归还免额外 RTT、脏连接分步净化或直接销毁）**：当事务通过 `COMMIT`/`ROLLBACK` 正常回到 `TransactionStatus.IDLE` 时，`SET LOCAL` 已由 PostgreSQL 事务机制清除且窄角色无 `TEMP` 权限不会残留会话临时表，归还池无需额外执行 `SELECT current_user`；若退出时处于 `INERROR` / `INTRANS` 或发生驱动异常，reset 钩子**分步独立执行** `ROLLBACK` → `SET ROLE NONE` → 校验 `current_user == session_user`（避免 `INERROR` 态拒绝复合语句），任一步异常立即销毁（`discard`）该物理连接。

### 2.3 满足探针池不变量的连接配比与单中心 / 双中心双活连接预算表

遵循 [可移植数据契约](../../architecture/database-portability.md) §7.1「探针池容量至少覆盖允许并发的写事务」约束，`Settings` 新增 `db_pool_mode: Literal["dedicated", "multiplexed"] = "dedicated"`、`read_mux_pool_max_size: int = 4`、`write_mux_pool_max_size: int = 4`、`time_probe_pool_max_size: int = 4`（配载体 DSN `api_mux_database_url` 与 `time_probe_database_url`）并在构造期强制断言所有写单元满足 `time_probe_pool_max_size >= write_mux_pool_max_size`。设每中心部署 `N` 个 `execution-gateway` 实例，单中心与 [双中心生产架构优化方案](../2026-11-21-architecture-optimization.md)（两中心无状态应用双活共享单主库写端点）下的全部常驻与瞬态连接预算如下：

| 部署单元 | 单中心副本数（生产基线） | 单副本 `读 + 写 + 探针` 物理池上限 | 单中心常驻上限 | 载体/角色与 `probe >= write` 说明 |
| --- | --- | --- | --- | --- |
| `speech-api` | 2 | `4 (读) + 4 (写) + 4 (探针) = 12` | `24` | `sn_api_mux`；较全特性单副本约 76 条（双副本约 152 条）下降约 **84%** |
| `realtime-gateway` | 2 | `2 (读) + 2 (写) + 2 (探针) = 6` | `12` | `sn_realtime_mux`（仅含实时会话与流围栏窄角色）；WS 持流期不占连接 |
| `workbench-api` + `workbench-worker` | 2 + 1 | `2 + 2 + 2 = 6` / `2 + 2 + 2 = 6` | `18` | 独立 `workbench` schema 窄角色池，读写与时间探针 1:1 配平 |
| `job-dispatch` + `speechnexus-reconciler` | 1 + 2 | `2 + 2 + 2 = 6` / `2 + 1 + 1 = 4` | `14` | `job-dispatch` 独立池；`speechnexus-reconciler` 使用 `sn_reconciler_mux`（`写=1, 探针=1`） |
| `execution-gateway` | `N`（双机 `N=2`；默认 `max_connections=200` 下单中心 `N<=4`、双中心每中心 `N<=3`） | `2 (sn_gateway_query) + 2 (sn_gateway) + 2 (探针) = 6` | `6N` | 单中心常驻池合计 **`68 + 6N`**（`N<=4` 时 `<= 92` 条）；双中心双活共享单主库常驻合计 **`2 × (68 + 6N) = 136 + 12N`** |
| 可选 `pg_notify` `LISTEN` + 发布期瞬态裕量 | 单中心附加 `18` 条 / 双中心附加 `22` 条 | 单中心 `LISTEN <= 4` 条（双中心 `<= 8` 条）+ `migrate-job` `2` 条 + 单 Deployment `maxSurge=1` `<= 12` 条 | 单中心峰值 `86 + 6N`；双中心峰值 `158 + 12N` | 默认 `max_connections=200` 下：单中心 `N<=4` 时峰值 `<= 110 < 200`（富余 `>= 90` 条）；双中心双活共享单主库限制每中心 **`N<=3`** 时峰值 `158 + 36 = 194 < 200`（保留 `>= 6` 条超级用户/运维裕量）；当双中心 `N>=4`（或单中心 `N>4`）时须先将 PG `max_connections` 调高至 **`>= 158 + 12N + 16`**（如双中心 `N=4` 需 `>= 222`、推荐 `250`；单中心需 `>= 68 + 6N + 34`） |

### 2.4 `BatchPrivilegeVerifier` 与前置 `role_grants.json` 顶层结构及过渡期同源一致性契约

在 Phase 1（`S1.2`）前置引入 `backend/src/speechnexus_backend/speech/infrastructure/role_grants.json`（顶层固定四键：`schema_version: 1`、`carrier_memberships: dict[carrier_role, list[narrow_role]]`、`roles: dict[narrow_role, dict["schema.table", {"SELECT": [...], "INSERT": [...], "UPDATE": [...], "DELETE": bool}]]`、`owner_only_columns: dict["schema.table", list[col]]`），并在 `S1.2` 测试门禁中同步加入 `role_grants.json` 与 10 个既有 `speech/infrastructure/*_grants.py` 模块的自动对拍断言，封堵 `S4.1` 薄投影收敛前的双源漂移窗口（后续编译与对账管线详见 [分册 03：WS-3](03-ws3-schema-grants-and-migrations.md)）。

在 `runtimes/batch_privilege_verifier.py` 中保留 `startup_privileges.py` 的错误格式化与修复指引契约，在启动链（`transcription_runtime.py` / `speech_runtime.py` → `app.py`）执行 **1 次只读批量 SQL**：

1. 校验载体角色 `rolinherit == false` 且自身直接表/列权限数为 `0`；
2. 校验 `pg_auth_members` 可达角色集合 `⊆ ALLOWED_MUX_ROLES`（混入高敏角色立即拒绝启动并输出 `REVOKE <role> FROM <carrier>;`）且全部可达窄角色在当前库上 `has_database_privilege(..., 'TEMP') == false`；
3. 一次性拉取全部启用窄角色的表/列权限布尔矩阵与 `role_grants.json` 求对称差，失败时列出全部缺失或越权表列及修复命令。

## 3. WS-1 验收判据与「注入即失败」反例

- **反例 1（未显式提交自动回滚、二次执行封锁、`dict_row` 与 `savepoint` 兼容）**：在 `transaction_as_role("sn_workspace_writer")`（覆盖元组行与 `SpeechPool` `dict_row` 两种游标模式）内调用 `insert_if_absent`（触发内部 `SAVEPOINT`）并写入后不调用 `tx.commit()` 退出代码块，断言数据完整回滚；在 `savepoint()` 内尝试执行 `SET LOCAL ROLE` 或会话级 `SET` / `pg_advisory_lock` 立即由受控游标抛异常阻断；调用 `tx.commit()` 后再次调用 `tx.execute("SELECT current_user")` 立即抛 `RoleScopeClosedError`；故意触发语法错误使连接进入 `INERROR` 后退出，下次借出同一连接仍正常且 `current_user == 'sn_api_mux'`。
- **反例 2（高敏角色或 `TEMP` 权限混入与载体直查拦截）**：使用 `sn_api_mux` 未经角色切换直接查询业务表返 `42501`；临时执行 `GRANT sn_quarantine_release TO sn_api_mux` 或授予窄角色 `TEMP` 权限后启动应用，预检在 1 次查询后非零退出并输出精确 `REVOKE` 命令。
- **反例 3（探针池容量下限守卫）**：配置 `write_mux_pool_max_size=5, time_probe_pool_max_size=2` 时，`Settings` 构造期校验直接报错拒绝启动。

[← 返回总纲](../2026-12-28-architecture-optimization-blueprint.md) · [查看 S1.1 / S1.2 实施规格](07-execution-playbook-and-rollback.md#s11) · [下一分册：WS-2 组合根四平面与三 Target 镜像 →](02-ws2-composition-lanes-and-images.md)
