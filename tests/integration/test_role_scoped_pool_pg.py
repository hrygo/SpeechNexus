"""真实 PostgreSQL 上的 `PsycopgRoleScopedPool` 集成验证.

覆盖 WS-1 / S1.1 全部核心判据:
1. `LOGIN NOINHERIT` 零权限载体连接在 `autocommit=True` 下直查业务表被 `42501` 拒绝;
   通过 `transaction_as_role` 以 1-RTT pipeline 切换窄角色并设置 `statement_timeout`,
   `read_only=True` 由数据库强制拦截写语句。
2. 默认元组行(`ContractCursor` / `Row`)与 `SpeechPool` 兼容的 `dict_row` + `PortableCursor`
   两种模式均无缝支持 `insert_if_absent`(内部 `SAVEPOINT` 吸收跨连接唯一冲突且不丢事务)
   以及 `budget.lock_quota` / `hold_quota`。
3. 未调用 `tx.commit()` 退出作用域自动回滚;`tx.commit()` / `tx.rollback()` 后继续执行立即抛
   `RoleScopeClosedError`,绝不退回载体角色执行后续语句。
4. 受控游标阻断 `savepoint()` 内 `SET LOCAL ROLE` / `statement_timeout` 变更以及会话级 `SET` /
   `pg_advisory_lock`;故意触发语法错误进入 `INERROR` 后退出,同一物理连接(`pg_backend_pid()`)
   经分步复位恢复至载体角色并继续服务下一笔事务;
   空闲连接被 `pg_terminate_backend` 杀掉后借出时自动淘汰替换。
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from speechnexus_portable_sql import (
    ContractError,
    RoleScopeClosedError,
    Row,
    UnscopedRoleError,
    create_role_scoped_pool,
    hold_quota,
    lock_quota,
)
from speechnexus_portable_sql.contract import StorageError
from speechnexus_portable_sql.transaction import insert_if_absent

pytestmark = [pytest.mark.integration]

_SYNTHETIC_CARRIER_CREDENTIAL = "sn_role_pool_it_cred_01"


def _require_pg_dsn() -> str:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    return url


@dataclass(frozen=True, slots=True)
class _RoleSandbox:
    admin_dsn: str
    carrier_dsn: str
    schema: str
    carrier_role: str
    writer_role: str
    reader_role: str
    ungranted_role: str


@pytest.fixture
def role_sandbox() -> Iterator[_RoleSandbox]:
    admin_dsn = _require_pg_dsn()
    token = uuid.uuid4().hex[:10]
    schema = f"sn_role_pool_{token}"
    carrier_role = f"sn_mux_carrier_{token}"
    writer_role = f"sn_mux_writer_{token}"
    reader_role = f"sn_mux_reader_{token}"
    ungranted_role = f"sn_mux_ungranted_{token}"

    base_info = conninfo_to_dict(admin_dsn)
    carrier_info = {
        **base_info,
        "user": carrier_role,
        "password": _SYNTHETIC_CARRIER_CREDENTIAL,
    }
    carrier_dsn = make_conninfo("", **carrier_info)

    admin = psycopg.connect(admin_dsn, autocommit=True)
    try:
        dbname_row = admin.execute("SELECT CURRENT_DATABASE()").fetchone()
        assert dbname_row is not None
        dbname = str(dbname_row[0])

        admin.execute(
            psycopg.sql.SQL("CREATE ROLE {} LOGIN NOINHERIT PASSWORD {}").format(
                psycopg.sql.Identifier(carrier_role),
                psycopg.sql.Literal(_SYNTHETIC_CARRIER_CREDENTIAL),
            )
        )
        for narrow in (writer_role, reader_role, ungranted_role):
            admin.execute(
                psycopg.sql.SQL("CREATE ROLE {} NOLOGIN").format(psycopg.sql.Identifier(narrow))
            )
        admin.execute(
            psycopg.sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                psycopg.sql.Identifier(dbname),
                psycopg.sql.Identifier(carrier_role),
            )
        )
        admin.execute(
            psycopg.sql.SQL("GRANT {}, {} TO {}").format(
                psycopg.sql.Identifier(writer_role),
                psycopg.sql.Identifier(reader_role),
                psycopg.sql.Identifier(carrier_role),
            )
        )

        admin.execute(psycopg.sql.SQL("CREATE SCHEMA {}").format(psycopg.sql.Identifier(schema)))
        admin.execute(
            psycopg.sql.SQL(
                "CREATE TABLE {}.items ("
                "item_id VARCHAR(64) PRIMARY KEY, "
                "note VARCHAR(128) NOT NULL"
                ")"
            ).format(psycopg.sql.Identifier(schema))
        )
        admin.execute(
            psycopg.sql.SQL(
                "CREATE TABLE {}.workspace_quotas ("
                "workspace_id VARCHAR(128) NOT NULL, "
                "meter_kind VARCHAR(64) NOT NULL, "
                "limit_units NUMERIC(20, 0) NOT NULL, "
                "held_units NUMERIC(20, 0) NOT NULL, "
                "committed_units NUMERIC(20, 0) NOT NULL, "
                "version NUMERIC(20, 0) NOT NULL, "
                "PRIMARY KEY (workspace_id, meter_kind)"
                ")"
            ).format(psycopg.sql.Identifier(schema))
        )
        admin.execute(
            psycopg.sql.SQL(
                "INSERT INTO {}.workspace_quotas "
                "(workspace_id, meter_kind, limit_units, held_units, committed_units, version) "
                "VALUES ('ws-1', 'audio_seconds', 100, 0, 0, 1)"
            ).format(psycopg.sql.Identifier(schema))
        )

        # 载体自身对 schema 与业务表零直接权限;仅窄角色按读写职责授权。
        admin.execute(
            psycopg.sql.SQL("GRANT USAGE ON SCHEMA {} TO {}, {}").format(
                psycopg.sql.Identifier(schema),
                psycopg.sql.Identifier(writer_role),
                psycopg.sql.Identifier(reader_role),
            )
        )
        admin.execute(
            psycopg.sql.SQL("GRANT SELECT, INSERT, UPDATE ON {}.items TO {}").format(
                psycopg.sql.Identifier(schema),
                psycopg.sql.Identifier(writer_role),
            )
        )
        admin.execute(
            psycopg.sql.SQL(
                "GRANT SELECT, UPDATE (held_units, version) ON {}.workspace_quotas TO {}"
            ).format(
                psycopg.sql.Identifier(schema),
                psycopg.sql.Identifier(writer_role),
            )
        )
        admin.execute(
            psycopg.sql.SQL("GRANT SELECT ON {}.items, {}.workspace_quotas TO {}").format(
                psycopg.sql.Identifier(schema),
                psycopg.sql.Identifier(schema),
                psycopg.sql.Identifier(reader_role),
            )
        )

        yield _RoleSandbox(
            admin_dsn=admin_dsn,
            carrier_dsn=carrier_dsn,
            schema=schema,
            carrier_role=carrier_role,
            writer_role=writer_role,
            reader_role=reader_role,
            ungranted_role=ungranted_role,
        )
    finally:
        admin.execute(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE usename = %s AND pid <> pg_backend_pid()",
            (carrier_role,),
        )
        admin.execute(
            psycopg.sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                psycopg.sql.Identifier(schema)
            )
        )
        dbname_cleanup = admin.execute("SELECT CURRENT_DATABASE()").fetchone()
        if dbname_cleanup is not None:
            admin.execute(
                psycopg.sql.SQL("REVOKE ALL PRIVILEGES ON DATABASE {} FROM {}").format(
                    psycopg.sql.Identifier(str(dbname_cleanup[0])),
                    psycopg.sql.Identifier(carrier_role),
                )
            )
        for role_name in (carrier_role, writer_role, reader_role, ungranted_role):
            admin.execute(
                psycopg.sql.SQL("DROP ROLE IF EXISTS {}").format(psycopg.sql.Identifier(role_name))
            )
        admin.close()


def test_carrier_has_zero_direct_access_while_1rtt_role_switch_and_read_only_enforce_bounds(
    role_sandbox: _RoleSandbox,
) -> None:
    # 1. `NOINHERIT` 载体未经角色切换直查业务表必须返回 `42501`。
    with psycopg.connect(role_sandbox.carrier_dsn, autocommit=True) as raw_carrier:
        with pytest.raises(psycopg.errors.InsufficientPrivilege) as exc_info:
            raw_carrier.execute(
                psycopg.sql.SQL("SELECT count(*) FROM {}.items").format(
                    psycopg.sql.Identifier(role_sandbox.schema)
                )
            )
        assert exc_info.value.sqlstate == "42501"

    pool = create_role_scoped_pool(
        role_sandbox.carrier_dsn,
        schema=role_sandbox.schema,
        allowed_roles=(
            role_sandbox.writer_role,
            role_sandbox.reader_role,
            role_sandbox.ungranted_role,
        ),
        max_size=2,
        name="role-pool-bounds",
    )
    pool.open()
    try:
        # 2. 白名单外角色与数据库未授予载体的角色均抛 UnscopedRoleError。
        with pytest.raises(UnscopedRoleError), pool.transaction_as_role("sn_unknown_role"):
            pass
        with (
            pytest.raises(UnscopedRoleError),
            pool.transaction_as_role(role_sandbox.ungranted_role),
        ):
            pass

        # 3. 写角色事务:生效角色、statement_timeout、insert_if_absent 与 budget 辅助函数全部成立。
        with pool.transaction_as_role(role_sandbox.writer_role, statement_timeout_ms=1750) as tx:
            info_row = tx.execute(
                "SELECT CURRENT_USER AS eff, SESSION_USER AS login, "
                "current_setting('statement_timeout') AS timeout_setting"
            ).fetchone()
            assert isinstance(info_row, Row)
            assert info_row["eff"] == role_sandbox.writer_role
            assert info_row["login"] == role_sandbox.carrier_role
            assert info_row["timeout_setting"] == "1750ms"

            assert (
                insert_if_absent(
                    tx.cursor,
                    "INSERT INTO items (item_id, note) VALUES (?, ?)",
                    ("item-1", "first"),
                )
                is True
            )
            assert (
                insert_if_absent(
                    tx.cursor,
                    "INSERT INTO items (item_id, note) VALUES (?, ?)",
                    ("item-1", "duplicate"),
                )
                is False
            )

            gate = lock_quota(tx.as_connection(), workspace_id="ws-1", meter_kind="audio_seconds")
            assert gate is not None and gate.version == Decimal(1)
            assert hold_quota(
                tx.as_connection(),
                workspace_id="ws-1",
                meter_kind="audio_seconds",
                units=Decimal(15),
                expected_version=gate.version,
            )
            tx.commit()

            with pytest.raises(RoleScopeClosedError):
                tx.execute("SELECT CURRENT_USER")

        # 4. 只读事务(`read_only=True`):即使 writer_role 也由 PG `25006` 拒绝写入。
        with pool.transaction_as_role(role_sandbox.reader_role, read_only=True) as ro_tx:
            rows = ro_tx.execute(
                "SELECT item_id, note FROM items WHERE item_id = ?", ("item-1",)
            ).fetchall()
            assert len(rows) == 1
            assert rows[0]["note"] == "first"
            with pytest.raises(StorageError):
                ro_tx.execute(
                    "INSERT INTO items (item_id, note) VALUES (?, ?)", ("item-ro", "denied")
                )

        with pool.transaction_as_role(role_sandbox.writer_role, read_only=True) as writer_ro_tx:
            ro_flag = writer_ro_tx.execute(
                "SELECT current_setting('transaction_read_only') AS ro"
            ).fetchone()
            assert isinstance(ro_flag, Row)
            assert ro_flag["ro"] == "on"
            with pytest.raises(StorageError) as ro_exc:
                writer_ro_tx.execute(
                    "INSERT INTO items (item_id, note) VALUES (?, ?)",
                    ("item-writer-ro", "denied-by-read-only-tx"),
                )
            assert getattr(ro_exc.value.__cause__, "sqlstate", None) == "25006"
    finally:
        pool.close()


def test_fail_closed_rollback_dict_row_mode_inerror_recovery_and_killed_backend_replacement(
    role_sandbox: _RoleSandbox,
) -> None:
    pool = create_role_scoped_pool(
        role_sandbox.carrier_dsn,
        schema=role_sandbox.schema,
        allowed_roles=(role_sandbox.writer_role, role_sandbox.reader_role),
        max_size=1,
        name="role-pool-dict-single",
        row_factory=dict_row,
    )
    pool.open()
    try:
        # 1. `dict_row` + `PortableCursor` 模式下写入后不调用 `tx.commit()` -> 完整回滚。
        with pool.transaction_as_role(role_sandbox.writer_role) as tx_uncommitted:
            pid_row = tx_uncommitted.execute("SELECT pg_backend_pid() AS pid").fetchone()
            assert isinstance(pid_row, dict)
            first_pid = int(pid_row["pid"])
            assert (
                insert_if_absent(
                    tx_uncommitted.cursor,
                    "INSERT INTO items (item_id, note) VALUES (?, ?)",
                    ("transient-1", "must-rollback"),
                )
                is True
            )
            with tx_uncommitted.savepoint("sp_guard"):
                with pytest.raises(ContractError):
                    tx_uncommitted.execute("SET LOCAL ROLE " + role_sandbox.reader_role)
                with pytest.raises(ContractError):
                    tx_uncommitted.execute("SET LOCAL statement_timeout = '9000ms'")
                with pytest.raises(ContractError):
                    tx_uncommitted.execute("SELECT pg_advisory_lock(7)")

        with pool.transaction_as_role(role_sandbox.reader_role, read_only=True) as tx_check:
            assert (
                tx_check.execute(
                    "SELECT item_id FROM items WHERE item_id = ?", ("transient-1",)
                ).fetchone()
                is None
            )
            tx_check.commit()

        # 2. 故意触发语法错误进入 `INERROR`,退出后验证同一后端 PID 复位可用。
        with (
            pytest.raises(psycopg.errors.SyntaxError),
            pool.transaction_as_role(role_sandbox.writer_role) as tx_broken,
        ):
            tx_broken.execute("SELECT FROM WHERE broken_syntax")

        with pool.transaction_as_role(role_sandbox.writer_role) as tx_recovered:
            rec_row = tx_recovered.execute(
                "SELECT pg_backend_pid() AS pid, CURRENT_USER AS eff, SESSION_USER AS login"
            ).fetchone()
            assert rec_row == {
                "pid": first_pid,
                "eff": role_sandbox.writer_role,
                "login": role_sandbox.carrier_role,
            }
            assert (
                insert_if_absent(
                    tx_recovered.cursor,
                    "INSERT INTO items (item_id, note) VALUES (?, ?)",
                    ("persisted-1", "recovered"),
                )
                is True
            )
            tx_recovered.commit()

        # 3. 模拟数据库重启/空闲连接被 `pg_terminate_backend` 杀掉:下一次借出自动淘汰并换新连接。
        with psycopg.connect(role_sandbox.admin_dsn, autocommit=True) as killer:
            killer.execute("SELECT pg_terminate_backend(%s)", (first_pid,))

        with pool.transaction_as_role(role_sandbox.reader_role, read_only=True) as tx_after_kill:
            after_row = tx_after_kill.execute(
                "SELECT pg_backend_pid() AS pid, note FROM items WHERE item_id = ?",
                ("persisted-1",),
            ).fetchone()
            assert isinstance(after_row, dict)
            assert int(after_row["pid"]) != first_pid
            assert after_row["note"] == "recovered"
            tx_after_kill.commit()
    finally:
        pool.close()
