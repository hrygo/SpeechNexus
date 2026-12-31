"""`RoleScopedPool` 单元测试:1-RTT pipeline、受控游标守卫、单事务封锁与脏连接分步复位."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, cast

import psycopg
import pytest
from psycopg.rows import dict_row
from psycopg_pool import PoolClosed, PoolTimeout, TooManyRequests

import speechnexus_portable_sql as portable_sql
from speechnexus_portable_sql import (
    CommitUnknownError,
    ContractError,
    PortableSqlError,
    PsycopgRoleScopedPool,
    RoleScopeClosedError,
    RoleScopedTransaction,
    Row,
    TransactionError,
    UnscopedRoleError,
    create_role_scoped_pool,
    hold_quota,
    lock_quota,
)
from speechnexus_portable_sql.contract import (
    ConflictError,
    PoolUnavailableError,
    StorageError,
)
from speechnexus_portable_sql.psycopg_driver import ContractCursor, PortableCursor
from speechnexus_portable_sql.psycopg_pool_driver import (
    PsycopgRoleScopedPool as DriverExportedPool,
)
from speechnexus_portable_sql.role_pool import _pool_reset_hook
from speechnexus_portable_sql.transaction import insert_if_absent


@dataclass
class _FakeStatus:
    name: str


@dataclass
class _FakeInfo:
    transaction_status: _FakeStatus = field(default_factory=lambda: _FakeStatus("IDLE"))


@dataclass
class _ColDesc:
    name: str


class _FakeRawCursor:
    """模拟底层 `psycopg.Cursor` 的最小状态机,忠实记录每条语句与 pipeline 批次。"""

    def __init__(self, conn: _FakeConnection, *, as_dict: bool = False) -> None:
        self._conn = conn
        self._as_dict = as_dict
        self.description: tuple[_ColDesc, ...] | None = None
        self.rowcount: int = -1
        self._rows: list[Any] = []
        self.closed = False

    def execute(
        self,
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> _FakeRawCursor:
        sql_text = query if isinstance(query, str) else str(query)
        self._conn.history.append((sql_text, params, self._conn.active_pipeline_id))

        if sql_text in ("BEGIN", "BEGIN READ ONLY"):
            self._conn.info.transaction_status = _FakeStatus(self._conn.begin_target_status)
            self._conn.read_only_tx = sql_text == "BEGIN READ ONLY"
            self.description = None
            self.rowcount = -1
            self._rows = []
            return self

        if "set_config('role'" in sql_text:
            assert isinstance(params, tuple) and len(params) == 2
            role_arg, timeout_arg = params
            if self._conn.fail_set_config is not None:
                self._conn.info.transaction_status = _FakeStatus("INERROR")
                raise self._conn.fail_set_config
            applied = (
                self._conn.override_applied_role
                if self._conn.override_applied_role is not None
                else role_arg
            )
            self._conn.effective_role = str(applied)
            self._conn.statement_timeout = str(timeout_arg)
            self.description = (_ColDesc("set_config"), _ColDesc("set_config"))
            self._rows = [(applied, timeout_arg)]
            self.rowcount = 1
            return self

        if sql_text == "SET ROLE NONE":
            if self._conn.fail_set_role_none:
                raise psycopg.OperationalError("reset failed")
            if not self._conn.keep_stale_role_on_reset:
                self._conn.effective_role = self._conn.session_user
            self.description = None
            self._rows = []
            self.rowcount = -1
            return self

        if sql_text == "SELECT CURRENT_USER, SESSION_USER":
            self.description = (_ColDesc("current_user"), _ColDesc("session_user"))
            self._rows = [(self._conn.effective_role, self._conn.session_user)]
            self.rowcount = 1
            return self

        if sql_text.startswith("SAVEPOINT "):
            self._conn.savepoint_log.append(sql_text)
            return self

        if sql_text.startswith("ROLLBACK TO SAVEPOINT "):
            self._conn.savepoint_log.append(sql_text)
            if self._conn.info.transaction_status.name == "INERROR":
                self._conn.info.transaction_status = _FakeStatus("INTRANS")
            return self

        if sql_text.startswith("RELEASE SAVEPOINT "):
            self._conn.savepoint_log.append(sql_text)
            return self

        if self._conn.next_query_error is not None:
            err = self._conn.next_query_error
            self._conn.next_query_error = None
            self._conn.info.transaction_status = _FakeStatus("INERROR")
            raise err

        if sql_text.startswith("INSERT INTO items"):
            assert params is not None
            item_id = params[0]
            if item_id in self._conn.items:
                self._conn.info.transaction_status = _FakeStatus("INERROR")
                dup = psycopg.errors.UniqueViolation("duplicate key")
                dup.sqlstate = "23505"
                raise dup
            self._conn.staged_items.add(item_id)
            self.rowcount = 1
            self.description = None
            self._rows = []
            return self

        if sql_text.startswith("SELECT limit_units"):
            self.description = (
                _ColDesc("limit_units"),
                _ColDesc("held_units"),
                _ColDesc("committed_units"),
                _ColDesc("version"),
            )
            row_tuple: tuple[Any, ...] = (Decimal(100), Decimal(10), Decimal(0), Decimal(3))
            self._rows = [self._format_row(row_tuple)]
            self.rowcount = 1
            return self

        if sql_text.startswith("UPDATE workspace_quotas"):
            self.rowcount = 1
            self.description = None
            self._rows = []
            return self

        self.description = (_ColDesc("role"), _ColDesc("timeout"))
        row_tuple = (self._conn.effective_role, self._conn.statement_timeout)
        self._rows = [self._format_row(row_tuple)]
        self.rowcount = 1
        return self

    def _format_row(self, values: tuple[Any, ...]) -> Any:
        if not self._as_dict or self.description is None:
            return values
        return {col.name: val for col, val in zip(self.description, values, strict=True)}

    def executemany(self, query: Any, params_seq: Any, *, returning: bool = False) -> None:
        for params in params_seq:
            self.execute(query, params)

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchmany(self, size: int = 0) -> list[Any]:
        return list(self._rows[:size])

    def fetchall(self) -> list[Any]:
        return list(self._rows)

    def close(self) -> None:
        self.closed = True


class _FakeContractCursor(ContractCursor):
    def __init__(self, conn: _FakeConnection) -> None:
        self._cursor = _FakeRawCursor(conn, as_dict=False)  # type: ignore[assignment]


class _FakeDictPortableCursor(PortableCursor):
    def __init__(self, conn: _FakeConnection) -> None:
        self._cursor = _FakeRawCursor(conn, as_dict=True)  # type: ignore[assignment]


class _FakeConnection:
    def __init__(self, *, mode: str = "contract") -> None:
        self.mode = mode
        self.autocommit = True
        self.closed = False
        self.session_user = "sn_api_mux"
        self.effective_role = "sn_api_mux"
        self.statement_timeout = "0"
        self.read_only_tx = False
        self.info = _FakeInfo()
        self.history: list[tuple[str, Any, int | None]] = []
        self.savepoint_log: list[str] = []
        self.pipeline_count = 0
        self.active_pipeline_id: int | None = None
        self.commit_count = 0
        self.rollback_count = 0
        self.begin_target_status = "INTRANS"
        self.override_applied_role: str | None = None
        self.fail_set_config: BaseException | None = None
        self.fail_commit: BaseException | None = None
        self.fail_set_role_none = False
        self.keep_stale_role_on_reset = False
        self.next_query_error: BaseException | None = None
        self.items: set[str] = set()
        self.staged_items: set[str] = set()
        self._role_scope_dirty = False

    def raw_cursor(self) -> _FakeRawCursor:
        return _FakeRawCursor(self, as_dict=False)

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        if self.mode == "dict":
            return _FakeDictPortableCursor(self)
        return _FakeContractCursor(self)

    @contextmanager
    def pipeline(self) -> Iterator[None]:
        self.pipeline_count += 1
        pid = self.pipeline_count
        self.active_pipeline_id = pid
        try:
            yield
        finally:
            self.active_pipeline_id = None

    def commit(self) -> None:
        self.commit_count += 1
        if self.fail_commit is not None:
            raise self.fail_commit
        self.items.update(self.staged_items)
        self.staged_items.clear()
        self.effective_role = self.session_user
        self.info.transaction_status = _FakeStatus("IDLE")

    def rollback(self) -> None:
        self.rollback_count += 1
        self.staged_items.clear()
        if not self.keep_stale_role_on_reset:
            self.effective_role = self.session_user
        self.info.transaction_status = _FakeStatus("IDLE")

    def close(self) -> None:
        self.closed = True
        self.info.transaction_status = _FakeStatus("UNKNOWN")


class _FakePool:
    def __init__(
        self, conn: _FakeConnection | None = None, *, error: BaseException | None = None
    ) -> None:
        self.conn = conn or _FakeConnection()
        self.error = error
        self.borrow_count = 0
        self.opened = False
        self.closed = False

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.closed = True

    @contextmanager
    def connection(self, *, timeout: float | None = None) -> Iterator[_FakeConnection]:
        if self.error is not None:
            raise self.error
        self.borrow_count += 1
        try:
            yield self.conn
        finally:
            if not self.conn.closed:
                _pool_reset_hook(self.conn)


def test_public_exports_and_exception_hierarchy() -> None:
    assert DriverExportedPool is PsycopgRoleScopedPool
    assert "PsycopgRoleScopedPool" in portable_sql.__all__
    assert "RoleScopeClosedError" in portable_sql.__all__
    assert "UnscopedRoleError" in portable_sql.__all__
    assert issubclass(RoleScopeClosedError, RuntimeError)
    assert issubclass(RoleScopeClosedError, PortableSqlError)
    assert issubclass(UnscopedRoleError, RuntimeError)
    assert issubclass(UnscopedRoleError, PortableSqlError)


def test_pool_construction_and_parameter_validation() -> None:
    fake_pool = _FakePool()
    with pytest.raises(ValueError, match="allowed_roles"):
        PsycopgRoleScopedPool(fake_pool, allowed_roles=())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="role identifier"):
        PsycopgRoleScopedPool(fake_pool, allowed_roles=("Invalid-Role",))  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="schema"):
        create_role_scoped_pool("postgresql://localhost/db", allowed_roles=("sn_api",), schema="1x")
    with pytest.raises(ValueError, match="bounded"):
        create_role_scoped_pool("postgresql://localhost/db", allowed_roles=("sn_api",), max_size=0)
    with pytest.raises(ValueError, match="label"):
        create_role_scoped_pool(
            "postgresql://localhost/db", allowed_roles=("sn_api",), name="BAD_NAME"
        )
    with pytest.raises(ValueError, match="timeout"):
        create_role_scoped_pool("postgresql://localhost/db", allowed_roles=("sn_api",), timeout=0)

    scoped = PsycopgRoleScopedPool(fake_pool, allowed_roles=("sn_api",))  # type: ignore[arg-type]
    scoped.open()
    assert fake_pool.opened is True
    assert scoped.allowed_roles == frozenset({"sn_api"})
    with (
        pytest.raises(ContractError, match="statement_timeout_ms"),
        scoped.transaction_as_role("sn_api", statement_timeout_ms=0),
    ):
        pass
    with (
        pytest.raises(ContractError, match="statement_timeout_ms"),
        scoped.transaction_as_role("sn_api", statement_timeout_ms=True),
    ):
        pass
    scoped.close()
    assert fake_pool.closed is True


@pytest.mark.parametrize(
    "pool_err",
    [PoolClosed("closed"), PoolTimeout("timeout"), TooManyRequests("busy")],
)
def test_pool_exhaustion_translates_to_pool_unavailable_error(pool_err: BaseException) -> None:
    scoped = PsycopgRoleScopedPool(
        _FakePool(error=pool_err),  # type: ignore[arg-type]
        allowed_roles=("sn_api",),
    )
    with pytest.raises(PoolUnavailableError), scoped.transaction_as_role("sn_api"):
        pass


def test_unlisted_or_ungranted_role_raises_unscoped_role_error() -> None:
    fake_pool = _FakePool()
    scoped = PsycopgRoleScopedPool(
        fake_pool,  # type: ignore[arg-type]
        allowed_roles=("sn_workspace_writer",),
    )

    with pytest.raises(UnscopedRoleError), scoped.transaction_as_role("sn_quarantine_release"):
        pass
    assert fake_pool.borrow_count == 0

    # 模拟数据库侧载体未获授权(`42501`):立即回滚并销毁连接,抛 UnscopedRoleError。
    denied = psycopg.errors.InsufficientPrivilege("permission denied to set role")
    denied.sqlstate = "42501"
    fake_pool.conn.fail_set_config = denied
    with pytest.raises(UnscopedRoleError), scoped.transaction_as_role("sn_workspace_writer"):
        pass
    assert fake_pool.conn.closed is True

    # 模拟返回的生效角色与请求不符或未进入 INTRANS:同样销毁连接并抛 UnscopedRoleError。
    conn_mismatch = _FakeConnection()
    conn_mismatch.override_applied_role = "sn_api_mux"
    scoped_mismatch = PsycopgRoleScopedPool(
        _FakePool(conn_mismatch),  # type: ignore[arg-type]
        allowed_roles=("sn_workspace_writer",),
    )
    with (
        pytest.raises(UnscopedRoleError),
        scoped_mismatch.transaction_as_role("sn_workspace_writer"),
    ):
        pass
    assert conn_mismatch.closed is True

    conn_idle = _FakeConnection()
    conn_idle.begin_target_status = "IDLE"
    scoped_idle = PsycopgRoleScopedPool(
        _FakePool(conn_idle),  # type: ignore[arg-type]
        allowed_roles=("sn_workspace_writer",),
    )
    with pytest.raises(UnscopedRoleError), scoped_idle.transaction_as_role("sn_workspace_writer"):
        pass
    assert conn_idle.closed is True


def test_1rtt_pipeline_clean_commit_and_zero_extra_reset_queries() -> None:
    conn = _FakeConnection(mode="contract")
    scoped = PsycopgRoleScopedPool(
        cast(Any, _FakePool(conn)),
        allowed_roles=("sn_reader", "sn_writer"),
    )

    with scoped.transaction_as_role("sn_reader", read_only=True, statement_timeout_ms=1500) as tx:
        assert isinstance(tx, RoleScopedTransaction)
        row = tx.execute("SELECT CURRENT_USER AS role, ? AS tag", ("ok",)).fetchone()
        assert isinstance(row, Row)
        assert row["role"] == "sn_reader"
        tx.commit()

    # BEGIN READ ONLY 与 set_config 必须在同一个 pipeline 批次(pid == 1)内发出。
    assert conn.pipeline_count == 1
    assert conn.history[0] == ("BEGIN READ ONLY", None, 1)
    assert conn.history[1][1] == ("sn_reader", "1500ms")
    assert conn.history[1][2] == 1
    # 干净提交回到 IDLE 后免额外 `SET ROLE NONE` / `SELECT CURRENT_USER` 往返。
    executed_sql = [entry[0] for entry in conn.history]
    assert "SET ROLE NONE" not in executed_sql
    assert "SELECT CURRENT_USER, SESSION_USER" not in executed_sql
    assert conn.closed is False


def test_fail_closed_rollback_without_commit_and_post_close_seal() -> None:
    conn = _FakeConnection(mode="contract")
    scoped = PsycopgRoleScopedPool(
        cast(Any, _FakePool(conn)),
        allowed_roles=("sn_workspace_writer",),
    )

    retained_cursor: Any = None
    with scoped.transaction_as_role("sn_workspace_writer") as tx:
        retained_cursor = tx.cursor
        assert insert_if_absent(tx.cursor, "INSERT INTO items (id) VALUES (?)", ("a",)) is True
        assert "a" in conn.staged_items
        # 不调用 tx.commit() 直接退出作用域 -> 必须自动回滚。

    assert conn.rollback_count == 1
    assert conn.commit_count == 0
    assert conn.items == set()
    assert conn.staged_items == set()
    assert "SET ROLE NONE" not in [entry[0] for entry in conn.history]

    # 退出作用域后句柄与先前保存的游标引用均被永久封锁。
    with pytest.raises(RoleScopeClosedError):
        tx.execute("SELECT 1")
    with pytest.raises(RoleScopeClosedError):
        _ = tx.cursor
    with pytest.raises(RoleScopeClosedError):
        retained_cursor.execute("SELECT 1")
    with pytest.raises(RoleScopeClosedError):
        retained_cursor.fetchone()


def test_explicit_commit_and_rollback_immediately_seal_handle() -> None:
    conn = _FakeConnection(mode="contract")
    scoped = PsycopgRoleScopedPool(
        cast(Any, _FakePool(conn)),
        allowed_roles=("sn_workspace_writer",),
    )

    with scoped.transaction_as_role("sn_workspace_writer") as tx:
        cur = tx.cursor
        tx.execute("INSERT INTO items (id) VALUES (?)", ("committed-1",))
        tx.commit()

        with pytest.raises(RoleScopeClosedError):
            tx.execute("SELECT CURRENT_USER")
        with pytest.raises(RoleScopeClosedError):
            cur.execute("SELECT CURRENT_USER")
        with pytest.raises(RoleScopeClosedError):
            tx.commit()
        with pytest.raises(RoleScopeClosedError):
            tx.rollback()
        with pytest.raises(RoleScopeClosedError), tx.savepoint():
            pass

    assert conn.items == {"committed-1"}

    with scoped.transaction_as_role("sn_workspace_writer") as tx2:
        tx2.execute("INSERT INTO items (id) VALUES (?)", ("rolled-back-1",))
        tx2.rollback()
        with pytest.raises(RoleScopeClosedError):
            tx2.execute("SELECT 1")

    assert conn.items == {"committed-1"}


def test_insert_if_absent_and_dict_row_and_budget_helpers_work_without_modifying_transaction() -> (
    None
):
    # 1. 默认元组行 ContractCursor 模式下的 insert_if_absent 唯一冲突恢复 + budget.hold_quota。
    conn_contract = _FakeConnection(mode="contract")
    conn_contract.items.add("existing")
    scoped_contract = PsycopgRoleScopedPool(
        _FakePool(conn_contract),  # type: ignore[arg-type]
        allowed_roles=("sn_workspace_writer",),
    )
    with scoped_contract.transaction_as_role("sn_workspace_writer") as tx:
        assert (
            insert_if_absent(tx.cursor, "INSERT INTO items (id) VALUES (?)", ("existing",)) is False
        )
        assert insert_if_absent(tx.cursor, "INSERT INTO items (id) VALUES (?)", ("fresh",)) is True
        gate = lock_quota(tx.as_connection(), workspace_id="ws-1", meter_kind="audio_seconds")
        assert gate is not None and gate.version == Decimal(3)
        assert hold_quota(
            tx.as_connection(),
            workspace_id="ws-1",
            meter_kind="audio_seconds",
            units=Decimal(5),
            expected_version=gate.version,
        )
        tx.commit()

    assert "SAVEPOINT portable_sql_insert_if_absent" in conn_contract.savepoint_log
    assert "ROLLBACK TO SAVEPOINT portable_sql_insert_if_absent" in conn_contract.savepoint_log
    assert "RELEASE SAVEPOINT portable_sql_insert_if_absent" in conn_contract.savepoint_log
    assert conn_contract.items == {"existing", "fresh"}

    # 非唯一冲突(如外键冲突 23503)不得被误判为已存在行。
    fk_err = psycopg.errors.ForeignKeyViolation("missing parent")
    fk_err.sqlstate = "23503"
    conn_contract.next_query_error = fk_err
    with (
        scoped_contract.transaction_as_role("sn_workspace_writer") as tx_fk,
        pytest.raises(ConflictError),
    ):
        insert_if_absent(tx_fk.cursor, "INSERT INTO items (id) VALUES (?)", ("fk-bad",))

    # 2. SpeechPool 兼容的 dict_row + PortableCursor 模式。
    conn_dict = _FakeConnection(mode="dict")
    conn_dict.items.add("dup")
    scoped_dict = PsycopgRoleScopedPool(
        _FakePool(conn_dict),  # type: ignore[arg-type]
        allowed_roles=("sn_workspace_writer",),
    )
    assert dict_row is not None
    with scoped_dict.transaction_as_role("sn_workspace_writer") as tx_d:
        assert insert_if_absent(tx_d.cursor, "INSERT INTO items (id) VALUES (?)", ("dup",)) is False
        assert insert_if_absent(tx_d.cursor, "INSERT INTO items (id) VALUES (?)", ("ok",)) is True
        row = tx_d.execute(
            psycopg.sql.Composed([psycopg.sql.SQL("SELECT CURRENT_USER AS role")])
        ).fetchone()
        assert row == {"role": "sn_workspace_writer", "timeout": "3000ms"}
        tx_d.commit()
    assert conn_dict.items == {"dup", "ok"}


@pytest.mark.parametrize(
    "forbidden_sql",
    [
        "SET ROLE sn_other",
        "SET LOCAL ROLE sn_other",
        "SET SESSION ROLE sn_other",
        "SET SESSION AUTHORIZATION postgres",
        "SET LOCAL SESSION AUTHORIZATION postgres",
        "SET search_path = public",
        "SET TIME ZONE 'Asia/Shanghai'",
        "SET statement_timeout = '10s'",
        "SET TRANSACTION READ WRITE",
        "SET LOCAL transaction_read_only = 'off'",
        "RESET ROLE",
        "RESET ALL",
        "DISCARD ALL",
        "BEGIN",
        "START TRANSACTION",
        "COMMIT",
        "END",
        "ROLLBACK",
        "ABORT",
        "PREPARE TRANSACTION 'p1'",
        "SELECT 1; SET ROLE postgres",
        "/* comment */ SET search_path = public",
        "SELECT pg_advisory_lock(42)",
        "SELECT pg_try_advisory_lock_shared(1, 2)",
        "SELECT pg_advisory_unlock_all()",
        "SELECT set_config('role', 'postgres', true)",
        "SELECT pg_catalog.set_config('RoLe', 'postgres', 'true')",
        "SELECT set_config('session_authorization', 'postgres', true)",
        "SELECT set_config('lock_timeout', '500ms', false)",
        "SELECT set_config(?, '500ms', true)",
    ],
)
def test_controlled_cursor_rejects_session_role_and_boundary_escapes(forbidden_sql: str) -> None:
    conn = _FakeConnection(mode="contract")
    scoped = PsycopgRoleScopedPool(
        cast(Any, _FakePool(conn)),
        allowed_roles=("sn_reader",),
    )
    with scoped.transaction_as_role("sn_reader") as tx:
        with pytest.raises(ContractError):
            tx.execute(forbidden_sql)
        # Composable 包装同样不能绕过守卫。
        with pytest.raises(ContractError):
            tx.execute(psycopg.sql.Composed([psycopg.sql.SQL(forbidden_sql)]))


def test_string_literals_and_savepoint_scoped_timeout_rules() -> None:
    conn = _FakeConnection(mode="contract")
    scoped = PsycopgRoleScopedPool(
        cast(Any, _FakePool(conn)),
        allowed_roles=("sn_writer",),
    )
    with scoped.transaction_as_role("sn_writer") as tx:
        # 字符串字面量中的敏感词不得误报;顶层允许非角色 `SET LOCAL`。
        tx.execute("SELECT 'SET ROLE postgres; SELECT pg_advisory_lock(1)' AS note")
        tx.execute("SET CONSTRAINTS ALL DEFERRED")
        tx.execute("SET LOCAL lock_timeout = '500ms'")
        tx.execute("SET LOCAL statement_timeout = '1200ms'")
        tx.execute("SELECT pg_catalog.set_config('statement_timeout', '1200ms', true)")

        # 进入 savepoint() 后禁止修改 statement_timeout 或切换角色,但允许普通业务语句与嵌套保存点。
        with tx.savepoint("sp_outer"):
            assert tx.cursor is not None
            with pytest.raises(ContractError, match="statement_timeout"):
                tx.execute("SET LOCAL statement_timeout = '99999ms'")
            with pytest.raises(ContractError, match="statement_timeout"):
                tx.execute("SELECT set_config('statement_timeout', '99999ms', true)")
            with pytest.raises(ContractError, match="ROLE"):
                tx.execute("SET LOCAL ROLE sn_other")
            tx.execute("SET LOCAL lock_timeout = '250ms'")

        # 保存点释放回深度 0 后恢复顶层 `SET LOCAL statement_timeout` 能力。
        tx.execute("SET LOCAL statement_timeout = '800ms'")
        tx.commit()


def test_commit_unknown_error_and_aborted_commit_rejection() -> None:
    # 1. commit 期间遭遇传输异常 -> CommitUnknownError 并销毁连接。
    conn_drop = _FakeConnection(mode="contract")
    conn_drop.fail_commit = psycopg.OperationalError("server closed the connection unexpectedly")
    scoped_drop = PsycopgRoleScopedPool(
        _FakePool(conn_drop),  # type: ignore[arg-type]
        allowed_roles=("sn_writer",),
    )
    with (
        pytest.raises(CommitUnknownError),
        scoped_drop.transaction_as_role("sn_writer") as tx,
    ):
        tx.execute("INSERT INTO items (id) VALUES (?)", ("x",))
        tx.commit()
    assert conn_drop.closed is True

    # 2. 语句报错进入 INERROR 后吞掉异常再 commit() -> 抛 TransactionError。
    conn_aborted = _FakeConnection(mode="contract")
    conn_aborted.next_query_error = psycopg.errors.SyntaxError("bad sql")
    scoped_aborted = PsycopgRoleScopedPool(
        _FakePool(conn_aborted),  # type: ignore[arg-type]
        allowed_roles=("sn_writer",),
    )
    with scoped_aborted.transaction_as_role("sn_writer") as tx2:
        with pytest.raises(StorageError):
            tx2.execute("SELECT broken")
        with pytest.raises(TransactionError, match="aborted transaction"):
            tx2.commit()
    assert conn_aborted.closed is False
    assert conn_aborted.effective_role == "sn_api_mux"


def test_inerror_step_by_step_reset_and_discard_on_reset_failure() -> None:
    # 1. INERROR 退出时分步执行 ROLLBACK -> SET ROLE NONE -> SELECT CURRENT_USER, SESSION_USER。
    conn_err = _FakeConnection(mode="contract")
    conn_err.next_query_error = psycopg.errors.SyntaxError("syntax error")
    scoped = PsycopgRoleScopedPool(
        _FakePool(conn_err),  # type: ignore[arg-type]
        allowed_roles=("sn_writer",),
    )
    with pytest.raises(StorageError), scoped.transaction_as_role("sn_writer") as tx:
        tx.execute("SELECT bad_syntax")

    tail_sql = [entry[0] for entry in conn_err.history[-2:]]
    assert tail_sql == ["SET ROLE NONE", "SELECT CURRENT_USER, SESSION_USER"]
    assert conn_err.rollback_count >= 1
    assert conn_err.closed is False
    assert conn_err.effective_role == "sn_api_mux"

    # 2. 若复位后 CURRENT_USER != SESSION_USER 或任一步抛错 -> 立即关闭销毁物理连接。
    conn_sticky = _FakeConnection(mode="contract")
    conn_sticky.keep_stale_role_on_reset = True
    conn_sticky.next_query_error = psycopg.errors.SyntaxError("syntax error")
    scoped_sticky = PsycopgRoleScopedPool(
        _FakePool(conn_sticky),  # type: ignore[arg-type]
        allowed_roles=("sn_writer",),
    )
    with (
        pytest.raises(StorageError),
        scoped_sticky.transaction_as_role("sn_writer") as tx_s,
    ):
        tx_s.execute("SELECT bad_syntax")
    assert conn_sticky.closed is True


def test_carrier_configuration_and_cursor_surface_and_connection_adapter() -> None:
    from speechnexus_portable_sql.role_pool import _configure_role_carrier_connection

    conn = _FakeConnection(mode="contract")
    conn.autocommit = False
    _configure_role_carrier_connection(conn, schema="speech")
    assert conn.autocommit is True
    assert ("SET TIME ZONE 'UTC'", None, None) in conn.history

    # create_role_scoped_pool construction (without opening network socket)
    created_default = create_role_scoped_pool(
        "postgresql://localhost/db",
        allowed_roles=("sn_reader", "sn_writer"),
        schema="speech",
    )
    assert created_default.allowed_roles == frozenset({"sn_reader", "sn_writer"})
    created_dict = create_role_scoped_pool(
        "postgresql://localhost/db",
        allowed_roles=("sn_reader",),
        schema="speech",
        row_factory=dict_row,
    )
    created_dict.close()
    created_default.close()

    scoped = PsycopgRoleScopedPool(
        cast(Any, _FakePool(conn)),
        allowed_roles=("sn_writer",),
    )
    with scoped.transaction_as_role("sn_writer") as tx:
        assert tx.role == "sn_writer"
        assert tx.read_only is False
        initial_closed = tx.closed
        assert initial_closed is False

        # bytes, E'...', dollar-quoted string, Identifier & Literal
        tx.execute(b"SELECT 1")
        tx.execute("SELECT E'it's SET ROLE safe' AS txt, $$SET ROLE ignored$$ AS dtxt")
        composed = psycopg.sql.SQL("SELECT {col}, {lit}, {num}").format(
            col=psycopg.sql.Identifier("public", "items"),
            lit=psycopg.sql.Literal("hello'world"),
            num=psycopg.sql.Literal(42),
        )
        with tx.cursor as cur_ctx:
            cur_ctx.execute(composed)
            assert cur_ctx.description is not None
            assert len(cur_ctx.fetchmany(1)) == 1
            assert len(cur_ctx.fetchall()) == 1
            assert cur_ctx.rowcount == 1

        # executemany + savepoint guard inside executemany
        tx.cursor.executemany("INSERT INTO items (id) VALUES (?)", [("m1",), ("m2",)])
        with pytest.raises(ContractError, match="SAVEPOINT"):
            tx.cursor.executemany("SAVEPOINT sp_bad", [()])

        # Direct callable child cursor (`tx.cursor()`) and `as_connection()`
        child_cur = tx.cursor()
        child_cur.execute("SELECT 1")
        child_cur.close()

        # Nested savepoint + ROLLBACK TO SAVEPOINT keeps outer savepoint depth > 0
        tx.cursor.execute('SAVEPOINT "sp_one"')
        tx.cursor.execute("SAVEPOINT sp_two")
        tx.cursor.execute("ROLLBACK WORK TO SAVEPOINT sp_one")
        assert tx.savepoint_depth == 1
        with pytest.raises(ContractError, match="statement_timeout"):
            tx.execute("SET LOCAL statement_timeout = '500ms'")
        tx.cursor.execute("RELEASE SAVEPOINT sp_one")
        assert tx.savepoint_depth == 0

        adapter = tx.as_connection()
        adapter_cur = adapter.cursor()
        adapter_cur.execute("SELECT 1")
        adapter_cur.close()
        adapter.commit()
        final_closed = tx.closed
        assert final_closed is True

    assert conn.items == {"m1", "m2"}

    # Adapter close() triggers rollback when tx is still open
    with scoped.transaction_as_role("sn_writer") as tx2:
        tx2.execute("INSERT INTO items (id) VALUES (?)", ("uncommitted-via-adapter",))
        tx2.as_connection().close()
        assert tx2.closed is True
    assert "uncommitted-via-adapter" not in conn.items

    # set_role_none failure during dirty reset closes connection
    conn_fail_reset = _FakeConnection(mode="contract")
    conn_fail_reset.fail_set_role_none = True
    conn_fail_reset.next_query_error = psycopg.errors.SyntaxError("bad")
    scoped_fail = PsycopgRoleScopedPool(
        cast(Any, _FakePool(conn_fail_reset)),
        allowed_roles=("sn_writer",),
    )
    with pytest.raises(StorageError), scoped_fail.transaction_as_role("sn_writer") as tx3:
        tx3.execute("SELECT bad")
    assert conn_fail_reset.closed is True


def test_role_scoped_speech_pool_adapts_savepoint_deadline_timeout_probes() -> None:
    from speechnexus_backend.speech.infrastructure.postgres_pool import RoleScopedSpeechPool
    from speechnexus_portable_sql.transaction import is_savepoint_control

    conn = _FakeConnection(mode="dict")
    conn.items.add("already-present")
    role_pool = PsycopgRoleScopedPool(
        cast(Any, _FakePool(conn)),
        allowed_roles=("sn_binding_writer",),
    )
    speech_adapter = RoleScopedSpeechPool(
        role_pool,
        role="sn_binding_writer",
        read_only=False,
        statement_timeout_ms=3000,
    )

    class _DeadlineCursor:
        def __init__(self, raw: Any) -> None:
            self.raw = raw

        def execute(self, query: str, params: tuple[object, ...] = ()) -> Any:
            if is_savepoint_control(query):
                return self.raw.execute(query, params)
            probe = self.raw.execute(
                "SELECT set_config('statement_timeout', ?, true)",
                ("2950",),
            )
            assert probe.fetchone() == {"set_config": "2950"}
            return self.raw.execute(query, params)

    with speech_adapter.connection(timeout=3.0) as connection:
        with connection.cursor() as raw:
            wrapped = _DeadlineCursor(raw)
            assert (
                insert_if_absent(wrapped, "INSERT INTO items (id) VALUES (?)", ("already-present",))
                is False
            )
            assert (
                insert_if_absent(wrapped, "INSERT INTO items (id) VALUES (?)", ("created-item",))
                is True
            )
        # Nested connection.transaction() opens a savepoint; positive SET LOCAL timeout is elided,
        # while invalid or non-LOCAL / role GUC mutations still fail closed with ContractError.
        with connection.transaction(), connection.transaction():
            res = connection.execute("SET LOCAL statement_timeout='3s'")
            assert res.fetchone() is None
            with pytest.raises(ContractError):
                connection.execute("SELECT set_config('statement_timeout', '0', true)")
            with pytest.raises(ContractError):
                connection.execute("SELECT set_config('role', 'postgres', true)")

    assert conn.items == {"already-present", "created-item"}
