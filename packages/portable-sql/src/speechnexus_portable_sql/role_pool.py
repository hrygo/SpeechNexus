"""单事务角色多路复用连接池:在 `autocommit=True` 物理连接上以 1-RTT 进入受限角色事务块.

遵循 ADR 0016 / ADR 0017 与 WS-1 契约:

1. 底层物理连接保持 `autocommit=True`,借出前先核验目标 `role` 属于池白名单 `allowed_roles`,
   随后在同一 `psycopg3` pipeline 批次内发送 `BEGIN [ISOLATION LEVEL ...] [READ ONLY]` 与
   `SELECT pg_catalog.set_config('role', ..., true),`
   `pg_catalog.set_config('statement_timeout', ..., true)`,
   以 1 次网络往返进入事务并立即校验返回的生效角色与 `INTRANS` 状态。
2. 受控代理游标全程拦截非 `LOCAL` 会话级 `SET` / `RESET` / `DISCARD`、任何角色切换、原始事务边界逃逸
   以及会话级 `pg_advisory_lock*`,并在 `savepoint()` 作用域内额外禁止 `statement_timeout` 变更;
   不修改 `transaction.py`,兼容默认元组行 `ContractCursor`、`dict_row` + `PortableCursor`
   以及 `insert_if_absent` / `budget` / `claims`。
3. 退出 `transaction_as_role` 未显式调用 `tx.commit()` 时一律回滚(Fail-Closed);一旦 `commit()`
   或 `rollback()` 完成即永久封锁句柄,后续任何操作抛 `RoleScopeClosedError`;`commit()` 传输异常
   统一翻为 `CommitUnknownError` 并销毁该物理连接。
4. 正常 `COMMIT` / `ROLLBACK` 回到 `IDLE` 时免额外 RTT 归还连接池;遇到 `INERROR` 或异常退出时
   分步独立执行 `ROLLBACK` -> `SET ROLE NONE` -> 校验 `CURRENT_USER == SESSION_USER`,任一步失败
   立即关闭销毁该物理连接。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, runtime_checkable

from .contract import (
    CommitUnknownError,
    ConflictError,
    Connection,
    ContractError,
    Cursor,
    PoolUnavailableError,
    PortableSqlError,
    TransactionError,
)
from .transaction import savepoint as _transaction_savepoint

if TYPE_CHECKING:
    from psycopg_pool import ConnectionPool

try:
    import psycopg as _psycopg_mod
except ModuleNotFoundError:  # pragma: no cover - CI stdlib-only Guards job
    _psycopg_mod = None  # type: ignore[assignment]

__all__ = [
    "PsycopgRoleScopedPool",
    "RoleIsolationLevel",
    "RoleScopeClosedError",
    "RoleScopedTransaction",
    "UnscopedRoleError",
    "create_role_scoped_pool",
]

type RoleIsolationLevel = Literal["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"]
_ALLOWED_ISOLATION_LEVELS: frozenset[str] = frozenset(
    {"READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"}
)

_ROLE_IDENTIFIER = re.compile(r"\A[a-z][a-z0-9_]{1,62}\Z")
_SCHEMA_IDENTIFIER = re.compile(r"\A[a-z][a-z0-9_]{2,62}\Z")
_POOL_LABEL = re.compile(r"\A[a-z0-9-]{1,64}\Z")

_SQL_LEXER = re.compile(
    r"""
    (?P<COMMENT>--[^\n]*|/\*[\s\S]*?\*/)
  | (?P<DOLLAR>\$(?P<DTAG>[A-Za-z_][A-Za-z0-9_]*)?\$[\s\S]*?\$(?P=DTAG)\$)
  | (?P<ESTR>[eE]'(?:\\.|''|[^'\\])*')
  | (?P<STR>'(?:''|[^'])*')
  | (?P<IDENT>"(?:\"\"|[^"])*")
  | (?P<PARAM>\?|%\([A-Za-z_][A-Za-z0-9_]*\)s|%s)
  | (?P<WORD>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<WS>\s+)
  | (?P<PUNCT>.)
    """,
    re.VERBOSE,
)

_FORBIDDEN_ADVISORY_FUNCTIONS = frozenset(
    {
        "PG_ADVISORY_LOCK",
        "PG_ADVISORY_LOCK_SHARED",
        "PG_TRY_ADVISORY_LOCK",
        "PG_TRY_ADVISORY_LOCK_SHARED",
        "PG_ADVISORY_UNLOCK",
        "PG_ADVISORY_UNLOCK_SHARED",
        "PG_ADVISORY_UNLOCK_ALL",
    }
)
_FORBIDDEN_GUCS_ALWAYS = frozenset(
    {
        "role",
        "session_authorization",
        "none",
        "transaction_read_only",
        "default_transaction_read_only",
        "transaction_isolation",
        "default_transaction_isolation",
    }
)
_TRUE_LITERALS = frozenset({"true", "t", "on", "1", "yes"})
_UNIQUE_VIOLATION_SQLSTATE = "23505"
_INVALID_ROLE_SQLSTATES = frozenset({"22023", "42501", "28000", "42704"})


class RoleScopeClosedError(PortableSqlError, RuntimeError):
    """角色作用域事务已提交、已回滚或已退出作用域,禁止继续复用。"""


class UnscopedRoleError(PortableSqlError, RuntimeError):
    """请求的角色不在当前连接池允许列表内,或载体连接无权切换到该角色。"""


@runtime_checkable
class RoleScopedTransaction(Protocol):
    """单事务角色作用域句柄契约。"""

    @property
    def role(self) -> str: ...

    @property
    def read_only(self) -> bool: ...

    @property
    def closed(self) -> bool: ...

    @property
    def savepoint_depth(self) -> int: ...

    @property
    def cursor(self) -> Any: ...

    def execute(self, sql_text: Any, params: Sequence[Any] | None = ()) -> Any: ...

    def savepoint(self, name: str = "portable_sql_sp") -> AbstractContextManager[None]: ...

    def commit(self) -> None: ...

    def rollback(self) -> None: ...

    def as_connection(self) -> Connection: ...


type _TokenKind = Literal["WORD", "IDENT", "STR", "PUNCT", "PARAM"]
type _SavepointAction = tuple[Literal["push", "rollback_to", "release"], str]


@dataclass(frozen=True, slots=True)
class _SqlToken:
    kind: _TokenKind
    raw: str
    value: str


def _extract_sql_text(query: Any) -> str:
    """将纯文本、`bytes` 或 `psycopg.sql.Composable` 还原为待审计的 SQL 文本。"""

    if isinstance(query, str):
        return query
    if isinstance(query, bytes):
        return query.decode("utf-8", errors="replace")
    if _psycopg_mod is not None:
        if isinstance(query, _psycopg_mod.sql.SQL):
            return query._obj
        if isinstance(query, _psycopg_mod.sql.Composed):
            return "".join(_extract_sql_text(part) for part in cast(Sequence[Any], query._obj))
        if isinstance(query, _psycopg_mod.sql.Identifier):
            parts = query._obj
            return ".".join('"' + part.replace('"', '""') + '"' for part in parts)
        if isinstance(query, _psycopg_mod.sql.Literal):
            val = query._obj
            return "'" + val.replace("'", "''") + "'" if isinstance(val, str) else str(val)
    raise ContractError(f"unsupported SQL query object: {type(query).__name__}")


def _tokenize_sql(sql_text: str) -> list[_SqlToken]:
    """词法扫描:剥离注释并区分关键字、引号标识符、字符串字面量与占位符。"""

    tokens: list[_SqlToken] = []
    for match in _SQL_LEXER.finditer(sql_text):
        group = match.lastgroup
        raw = match.group(0)
        if group in ("WS", "COMMENT") or group is None:
            continue
        if group == "STR":
            tokens.append(_SqlToken("STR", raw, raw[1:-1].replace("''", "'")))
        elif group == "ESTR":
            tokens.append(_SqlToken("STR", raw, raw[2:-1].replace("''", "'")))
        elif group == "DOLLAR":
            tag = "$" + (match.group("DTAG") or "") + "$"
            tokens.append(_SqlToken("STR", raw, raw[len(tag) : -len(tag)]))
        elif group == "IDENT":
            ident = raw[1:-1].replace('""', '"')
            tokens.append(_SqlToken("IDENT", ident, ident.upper()))
        elif group == "WORD":
            tokens.append(_SqlToken("WORD", raw, raw.upper()))
        elif group == "PARAM":
            tokens.append(_SqlToken("PARAM", raw, raw))
        else:
            tokens.append(_SqlToken("PUNCT", raw, raw))
    return tokens


def _normalize_guc_name(raw_name: str) -> str:
    cleaned = raw_name.strip().lower()
    if cleaned.startswith("pg_catalog."):
        return cleaned.removeprefix("pg_catalog.")
    return cleaned


def _inspect_set_config_call(
    tokens: Sequence[_SqlToken], open_paren_idx: int, *, savepoint_depth: int
) -> None:
    """校验 `set_config(setting_name, new_value, is_local)` 的静态安全性。"""

    depth = 1
    idx = open_paren_idx + 1
    args: list[list[_SqlToken]] = [[]]
    while idx < len(tokens) and depth > 0:
        tok = tokens[idx]
        if tok.kind == "PUNCT" and tok.value == "(":
            depth += 1
            args[-1].append(tok)
        elif tok.kind == "PUNCT" and tok.value == ")":
            depth -= 1
            if depth > 0:
                args[-1].append(tok)
        elif tok.kind == "PUNCT" and tok.value == "," and depth == 1:
            args.append([])
        else:
            args[-1].append(tok)
        idx += 1

    if depth != 0 or len(args) != 3:
        raise ContractError("set_config call in RoleScopedTransaction must have 3 static arguments")

    setting_tokens, _value_tokens, local_tokens = args
    if len(local_tokens) != 1:
        raise ContractError("non-LOCAL set_config is forbidden in RoleScopedTransaction")
    local_tok = local_tokens[0]
    is_local_true = (local_tok.kind == "WORD" and local_tok.value == "TRUE") or (
        local_tok.kind == "STR" and local_tok.value.strip().lower() in _TRUE_LITERALS
    )
    if not is_local_true:
        raise ContractError("non-LOCAL set_config is forbidden in RoleScopedTransaction")

    if len(setting_tokens) != 1 or setting_tokens[0].kind != "STR":
        raise ContractError("dynamic set_config setting_name is forbidden in RoleScopedTransaction")
    setting_name = _normalize_guc_name(setting_tokens[0].value)
    if setting_name in _FORBIDDEN_GUCS_ALWAYS:
        raise ContractError(
            f"set_config({setting_name!r}, ...) is forbidden inside RoleScopedTransaction"
        )
    if savepoint_depth > 0 and setting_name == "statement_timeout":
        raise ContractError(
            "set_config('statement_timeout', ...) is forbidden inside savepoint scope"
        )


def _extract_guc_from_set_local(stmt_tokens: Sequence[_SqlToken], start_idx: int) -> str:
    """读取 `SET LOCAL <guc>` 的目标参数名(兼容 `schema.name` 与引号标识符)。"""

    parts: list[str] = []
    idx = start_idx
    while idx < len(stmt_tokens):
        tok = stmt_tokens[idx]
        if tok.kind not in ("WORD", "IDENT"):
            break
        parts.append(tok.raw)
        idx += 1
        if (
            idx < len(stmt_tokens)
            and stmt_tokens[idx].kind == "PUNCT"
            and stmt_tokens[idx].value == "."
        ):
            idx += 1
            continue
        break
    if not parts:
        raise ContractError("malformed SET LOCAL statement in RoleScopedTransaction")
    return _normalize_guc_name(".".join(parts))


def _guard_statement(query: Any, *, savepoint_depth: int) -> list[_SavepointAction]:
    """校验业务语句不突破单事务角色与超时边界,并提取保存点栈动作。"""

    tokens = _tokenize_sql(_extract_sql_text(query))
    if not tokens:
        return []

    for idx, tok in enumerate(tokens):
        if tok.kind in ("WORD", "IDENT"):
            if tok.value in _FORBIDDEN_ADVISORY_FUNCTIONS:
                raise ContractError(
                    "session-level pg_advisory_lock is forbidden in RoleScopedTransaction"
                )
            if (
                tok.value == "SET_CONFIG"
                and idx + 1 < len(tokens)
                and tokens[idx + 1].kind == "PUNCT"
                and tokens[idx + 1].value == "("
            ):
                _inspect_set_config_call(tokens, idx + 1, savepoint_depth=savepoint_depth)

    statements: list[list[_SqlToken]] = [[]]
    for tok in tokens:
        if tok.kind == "PUNCT" and tok.value == ";":
            statements.append([])
        else:
            statements[-1].append(tok)

    actions: list[_SavepointAction] = []
    for raw_stmt in statements:
        stmt = list(raw_stmt)
        while stmt and stmt[0].kind == "PUNCT" and stmt[0].value == "(":
            stmt.pop(0)
        if not stmt or stmt[0].kind not in ("WORD", "IDENT"):
            continue
        kw = stmt[0].value
        second = stmt[1].value if len(stmt) > 1 and stmt[1].kind in ("WORD", "IDENT") else ""
        third = stmt[2].value if len(stmt) > 2 and stmt[2].kind in ("WORD", "IDENT") else ""

        if kw == "SAVEPOINT":
            if len(stmt) < 2 or stmt[1].kind not in ("WORD", "IDENT"):
                raise ContractError("SAVEPOINT requires an identifier")
            actions.append(("push", stmt[1].raw.lower()))
            continue

        if kw == "RELEASE":
            name_idx = 2 if second == "SAVEPOINT" else 1
            if len(stmt) <= name_idx or stmt[name_idx].kind not in ("WORD", "IDENT"):
                raise ContractError("RELEASE SAVEPOINT requires an identifier")
            actions.append(("release", stmt[name_idx].raw.lower()))
            continue

        if kw == "ROLLBACK":
            idx = 2 if second in ("WORK", "TRANSACTION") else 1
            if idx < len(stmt) and stmt[idx].kind in ("WORD", "IDENT") and stmt[idx].value == "TO":
                idx += 1
                if (
                    idx < len(stmt)
                    and stmt[idx].kind in ("WORD", "IDENT")
                    and stmt[idx].value == "SAVEPOINT"
                ):
                    idx += 1
                if idx >= len(stmt) or stmt[idx].kind not in ("WORD", "IDENT"):
                    raise ContractError("ROLLBACK TO SAVEPOINT requires an identifier")
                actions.append(("rollback_to", stmt[idx].raw.lower()))
                continue
            raise ContractError(
                "raw ROLLBACK statement is forbidden inside RoleScopedTransaction; "
                "use tx.rollback()"
            )

        if kw in ("BEGIN", "START", "COMMIT", "END", "ABORT", "PREPARE"):
            raise ContractError(
                f"raw {kw} statement is forbidden inside RoleScopedTransaction; "
                "use tx.commit() or tx.rollback()"
            )

        if kw in ("RESET", "DISCARD"):
            raise ContractError(f"{kw} is session-scoped and forbidden in RoleScopedTransaction")

        if kw == "SET":
            if second == "CONSTRAINTS":
                continue
            if second == "TRANSACTION" or (second == "SESSION" and third == "CHARACTERISTICS"):
                raise ContractError("SET TRANSACTION is forbidden inside RoleScopedTransaction")
            if (
                second == "ROLE"
                or (second in ("LOCAL", "SESSION") and third == "ROLE")
                or (second == "SESSION" and third == "AUTHORIZATION")
                or (second == "LOCAL" and third == "SESSION")
            ):
                raise ContractError(
                    "SET ROLE / SESSION AUTHORIZATION is forbidden inside RoleScopedTransaction"
                )
            if second != "LOCAL":
                raise ContractError("non-LOCAL session SET is forbidden in RoleScopedTransaction")

            guc_name = _extract_guc_from_set_local(stmt, 2)
            if guc_name in _FORBIDDEN_GUCS_ALWAYS or guc_name == "transaction":
                raise ContractError(
                    f"SET LOCAL {guc_name} is forbidden inside RoleScopedTransaction"
                )
            if savepoint_depth > 0 and guc_name == "statement_timeout":
                raise ContractError(
                    "SET LOCAL statement_timeout is forbidden inside savepoint scope"
                )

    return actions


def _tx_status_name(connection: Any) -> str:
    """读取底层驱动报告的事务状态名称(`IDLE` / `INTRANS` / `INERROR` / `UNKNOWN`)."""

    if bool(getattr(connection, "closed", False)):
        return "UNKNOWN"
    for holder in (getattr(connection, "info", None), getattr(connection, "pgconn", None)):
        status = getattr(holder, "transaction_status", None)
        name = getattr(status, "name", None)
        if isinstance(name, str):
            return name
    return "UNKNOWN"


def _open_raw_cursor(connection: Any) -> Any:
    """打开不带行工厂包装的原始元组游标,用于内部控制与净化探针。"""

    if _psycopg_mod is not None and isinstance(connection, _psycopg_mod.Connection):
        return _psycopg_mod.Cursor(connection, row_factory=_psycopg_mod.rows.tuple_row)
    raw_factory = getattr(connection, "raw_cursor", None)
    return raw_factory() if callable(raw_factory) else connection.cursor()


def _sanitize_or_discard(connection: Any) -> None:
    """对异常或 `INERROR` / `INTRANS` 退出的连接分步复位;任一步失败立即关闭销毁连接。"""

    try:
        if bool(getattr(connection, "closed", False)):
            return
        status = _tx_status_name(connection)
        if status == "UNKNOWN":
            connection.close()
            return
        if status != "IDLE":
            connection.rollback()
        if not bool(getattr(connection, "autocommit", False)):
            connection.autocommit = True
        if _tx_status_name(connection) != "IDLE":
            connection.close()
            return

        cur1 = _open_raw_cursor(connection)
        try:
            cur1.execute("SET ROLE NONE")
        finally:
            cur1.close()

        cur2 = _open_raw_cursor(connection)
        try:
            cur2.execute("SELECT CURRENT_USER, SESSION_USER")
            ident = cur2.fetchone()
        finally:
            cur2.close()

        if (
            not isinstance(ident, tuple)
            or len(ident) < 2
            or not isinstance(ident[0], str)
            or ident[0] != ident[1]
            or _tx_status_name(connection) != "IDLE"
        ):
            connection.close()
            return
        with suppress(AttributeError):
            connection._role_scope_dirty = False
    except BaseException:
        with suppress(Exception):
            connection.close()


def _pool_reset_hook(connection: Any) -> None:
    """池级归还兜底:干净连接零额外 RTT,脏连接分步复位或关闭淘汰。"""

    if (
        not bool(getattr(connection, "_role_scope_dirty", False))
        and bool(getattr(connection, "autocommit", False))
        and _tx_status_name(connection) == "IDLE"
    ):
        return
    _sanitize_or_discard(connection)


class _ScopedConnectionInfoView:
    """暴露给 `transaction.in_transaction` 的只读连接状态视图,不暴露原始执行/提交入口。"""

    __slots__ = ("_connection",)

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    @property
    def info(self) -> Any:
        return getattr(self._connection, "info", None)

    @property
    def autocommit(self) -> bool:
        return False


class _ScopedCursor:
    """受控代理游标:拦截越权语句、维护保存点深度并兼容元组 `ContractCursor` 与 `dict_row`。"""

    __slots__ = ("_connection_view", "_cursor", "_is_child", "_tx")

    def __init__(self, tx: _ScopedTransaction, raw_cursor: Any, *, is_child: bool = False) -> None:
        self._tx = tx
        self._cursor = raw_cursor
        self._is_child = is_child
        self._connection_view = _ScopedConnectionInfoView(tx._connection)

    @property
    def connection(self) -> _ScopedConnectionInfoView:
        self._tx._require_open()
        return self._connection_view

    def __call__(self, *args: Any, **kwargs: Any) -> _ScopedCursor:
        return self._tx._open_child_cursor(*args, **kwargs)

    def execute(
        self,
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> _ScopedCursor:
        self._tx._require_open()
        actions = _guard_statement(query, savepoint_depth=self._tx.savepoint_depth)
        try:
            if prepare is None and binary is None:
                self._cursor.execute(query, params)
            else:
                self._cursor.execute(query, params, prepare=prepare, binary=binary)
        except ConflictError as error:
            if getattr(error.__cause__, "sqlstate", None) == _UNIQUE_VIOLATION_SQLSTATE:
                error.sqlstate = _UNIQUE_VIOLATION_SQLSTATE  # type: ignore[attr-defined]
            self._tx._note_cursor_exception()
            raise
        except BaseException:
            self._tx._note_cursor_exception()
            raise
        self._tx._apply_savepoint_actions(actions)
        return self

    def executemany(self, query: Any, params_seq: Any, *, returning: bool = False) -> None:
        from .psycopg_driver import ContractCursor, portable_error

        self._tx._require_open()
        if _guard_statement(query, savepoint_depth=self._tx.savepoint_depth):
            raise ContractError("SAVEPOINT control is not allowed in executemany")
        try:
            if isinstance(self._cursor, ContractCursor) and _psycopg_mod is not None:
                try:
                    self._cursor.executemany(query, params_seq, returning=returning)
                except _psycopg_mod.Error as error:
                    raise portable_error(error) from error
            else:
                self._cursor.executemany(query, params_seq, returning=returning)
        except BaseException:
            self._tx._note_cursor_exception()
            raise

    @property
    def rowcount(self) -> int:
        self._tx._require_open()
        return int(self._cursor.rowcount)

    @property
    def description(self) -> Any:
        self._tx._require_open()
        return getattr(self._cursor, "description", None)

    def fetchone(self) -> Any:
        self._tx._require_open()
        return self._cursor.fetchone()

    def fetchmany(self, size: int = 0) -> list[Any]:
        self._tx._require_open()
        return list(self._cursor.fetchmany(size))

    def fetchall(self) -> list[Any]:
        self._tx._require_open()
        return list(self._cursor.fetchall())

    def close(self) -> None:
        if self._is_child:
            with suppress(Exception):
                self._cursor.close()

    def _force_close(self) -> None:
        with suppress(Exception):
            self._cursor.close()

    def __enter__(self) -> _ScopedCursor:
        self._tx._require_open()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class _ScopedConnectionAdapter:
    """将当前 `RoleScopedTransaction` 适配为 `contract.Connection`(供 `budget`/`claims` 复用)。"""

    __slots__ = ("_tx",)

    def __init__(self, tx: _ScopedTransaction) -> None:
        self._tx = tx

    def cursor(self) -> Cursor:
        return cast(Cursor, self._tx._open_child_cursor())

    def commit(self) -> None:
        self._tx.commit()

    def rollback(self) -> None:
        self._tx.rollback()

    def close(self) -> None:
        if not self._tx.closed:
            self._tx.rollback()


class _ScopedTransaction:
    """单事务生命周期句柄:提交或回滚后立即封锁,杜绝退回载体角色继续执行。"""

    __slots__ = (
        "_child_cursors",
        "_closed",
        "_commit_failed",
        "_committed",
        "_connection",
        "_primary_cursor",
        "_read_only",
        "_role",
        "_rolled_back",
        "_savepoints",
        "_saw_error",
    )

    def __init__(self, connection: Any, *, role: str, read_only: bool) -> None:
        self._connection = connection
        self._role = role
        self._read_only = read_only
        self._primary_cursor = _ScopedCursor(self, connection.cursor(), is_child=False)
        self._child_cursors: list[_ScopedCursor] = []
        self._savepoints: list[str] = []
        self._closed = False
        self._committed = False
        self._rolled_back = False
        self._commit_failed = False
        self._saw_error = False

    @property
    def role(self) -> str:
        return self._role

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def savepoint_depth(self) -> int:
        return len(self._savepoints)

    @property
    def cursor(self) -> _ScopedCursor:
        self._require_open()
        return self._primary_cursor

    def as_connection(self) -> Connection:
        self._require_open()
        return _ScopedConnectionAdapter(self)

    def _open_child_cursor(self, *args: Any, **kwargs: Any) -> _ScopedCursor:
        self._require_open()
        child = _ScopedCursor(self, self._connection.cursor(*args, **kwargs), is_child=True)
        self._child_cursors.append(child)
        return child

    def _require_open(self) -> None:
        if self._closed:
            raise RoleScopeClosedError(
                f"RoleScopedTransaction for role {self._role!r} is already closed"
            )

    def _note_cursor_exception(self) -> None:
        if _tx_status_name(self._connection) != "INTRANS":
            self._saw_error = True

    def _apply_savepoint_actions(self, actions: Sequence[_SavepointAction]) -> None:
        for op, name in actions:
            if op == "push":
                self._savepoints.append(name)
            elif op == "rollback_to":
                for idx in range(len(self._savepoints) - 1, -1, -1):
                    if self._savepoints[idx] == name:
                        del self._savepoints[idx + 1 :]
                        self._saw_error = _tx_status_name(self._connection) != "INTRANS"
                        break
            elif op == "release":
                for idx in range(len(self._savepoints) - 1, -1, -1):
                    if self._savepoints[idx] == name:
                        del self._savepoints[idx:]
                        break

    def execute(self, sql_text: Any, params: Sequence[Any] | None = ()) -> _ScopedCursor:
        self._require_open()
        effective_params: Any = (
            None
            if (
                params is not None
                and len(params) == 0
                and isinstance(sql_text, str)
                and "?" not in sql_text
                and "%s" not in sql_text
            )
            else params
        )
        return self._primary_cursor.execute(sql_text, effective_params)

    def savepoint(self, name: str = "portable_sql_sp") -> AbstractContextManager[None]:
        self._require_open()
        return _transaction_savepoint(self._primary_cursor, name=name)

    def commit(self) -> None:
        self._require_open()
        status = _tx_status_name(self._connection)
        self._seal()
        if status == "INERROR":
            self._saw_error = True
            _sanitize_or_discard(self._connection)
            raise TransactionError("cannot commit an aborted transaction; rolled back")
        if status != "INTRANS":
            self._commit_failed = True
            with suppress(Exception):
                self._connection.close()
            raise CommitUnknownError(
                f"commit outcome unknown: unexpected transaction status {status}"
            )
        try:
            self._connection.commit()
        except BaseException as error:
            self._commit_failed = True
            with suppress(Exception):
                self._connection.close()
            raise CommitUnknownError("commit outcome unknown") from error
        if _tx_status_name(self._connection) != "IDLE":
            self._commit_failed = True
            with suppress(Exception):
                self._connection.close()
            raise CommitUnknownError("commit did not return connection to IDLE")
        self._committed = True

    def rollback(self) -> None:
        self._require_open()
        status = _tx_status_name(self._connection)
        self._seal()
        self._rolled_back = True
        if status == "INERROR" or self._saw_error:
            _sanitize_or_discard(self._connection)
            return
        try:
            if status != "IDLE":
                self._connection.rollback()
            if _tx_status_name(self._connection) != "IDLE":
                _sanitize_or_discard(self._connection)
        except BaseException:
            _sanitize_or_discard(self._connection)

    def _seal(self) -> None:
        self._closed = True
        self._savepoints.clear()
        for child in self._child_cursors:
            child._force_close()
        self._child_cursors.clear()
        self._primary_cursor._force_close()


def _validate_allowed_roles(allowed_roles: Iterable[str]) -> frozenset[str]:
    roles = frozenset(allowed_roles)
    if not roles:
        raise ValueError("allowed_roles must not be empty")
    for role in roles:
        if not isinstance(role, str) or not _ROLE_IDENTIFIER.match(role):
            raise ValueError(f"Invalid PostgreSQL role identifier in allowed_roles: {role!r}")
    return roles


class PsycopgRoleScopedPool:
    """基于 `SET LOCAL ROLE` 与 1-RTT pipeline 的单事务角色多路复用连接池。"""

    __slots__ = ("_allowed_roles", "_closed", "_pool")

    def __init__(
        self,
        pool: ConnectionPool[Any],
        *,
        allowed_roles: Iterable[str],
    ) -> None:
        self._pool = pool
        self._allowed_roles = _validate_allowed_roles(allowed_roles)
        self._closed = False

    @property
    def allowed_roles(self) -> frozenset[str]:
        return self._allowed_roles

    @property
    def closed(self) -> bool:
        return bool(getattr(self._pool, "closed", self._closed))

    def open(self) -> None:
        self._pool.open()
        self._closed = False

    def close(self) -> None:
        self._pool.close()
        self._closed = True

    def _enter_role_transaction(
        self,
        connection: Any,
        *,
        role: str,
        read_only: bool,
        statement_timeout_ms: int,
        isolation_level: RoleIsolationLevel | None = None,
    ) -> None:
        if (
            not bool(getattr(connection, "autocommit", False))
            or _tx_status_name(connection) != "IDLE"
        ):
            _sanitize_or_discard(connection)
            if bool(getattr(connection, "closed", False)) or _tx_status_name(connection) != "IDLE":
                raise PoolUnavailableError("borrowed connection could not be reset to IDLE")

        begin_parts = ["BEGIN"]
        if isolation_level is not None:
            begin_parts.append(f"ISOLATION LEVEL {isolation_level}")
        if read_only:
            begin_parts.append("READ ONLY")
        begin_sql = " ".join(begin_parts)
        config_sql = (
            "SELECT pg_catalog.set_config('role', %s, true), "
            "pg_catalog.set_config('statement_timeout', %s, true)"
        )
        raw_cur = _open_raw_cursor(connection)
        try:
            with connection.pipeline():
                raw_cur.execute(begin_sql)
                raw_cur.execute(config_sql, (role, f"{statement_timeout_ms}ms"))
            row = raw_cur.fetchone()
        except BaseException as error:
            from .psycopg_driver import portable_error

            with suppress(Exception):
                connection.rollback()
            with suppress(Exception):
                connection.close()
            if _psycopg_mod is not None and isinstance(error, _psycopg_mod.Error):
                if getattr(error, "sqlstate", None) in _INVALID_ROLE_SQLSTATES:
                    raise UnscopedRoleError(f"Carrier role cannot switch to {role!r}") from error
                raise portable_error(error) from error
            raise
        finally:
            with suppress(Exception):
                raw_cur.close()

        applied_role = row[0] if isinstance(row, tuple) and len(row) >= 1 else None
        if applied_role != role or _tx_status_name(connection) != "INTRANS":
            with suppress(Exception):
                connection.rollback()
            with suppress(Exception):
                connection.close()
            raise UnscopedRoleError(
                f"Failed to enter INTRANS scope for role {role!r} "
                f"(applied={applied_role!r}, status={_tx_status_name(connection)})"
            )

    @contextmanager
    def transaction_as_role(
        self,
        role: str,
        *,
        read_only: bool = False,
        statement_timeout_ms: int = 3000,
        isolation_level: RoleIsolationLevel | None = None,
        timeout: float | None = None,
    ) -> Iterator[RoleScopedTransaction]:
        if not isinstance(role, str) or role not in self._allowed_roles:
            raise UnscopedRoleError(f"Role {role!r} is not in allowed_roles")
        if (
            isinstance(statement_timeout_ms, bool)
            or not isinstance(statement_timeout_ms, int)
            or statement_timeout_ms <= 0
        ):
            raise ContractError("statement_timeout_ms must be a positive integer")
        if isolation_level is not None and isolation_level not in _ALLOWED_ISOLATION_LEVELS:
            raise ContractError(f"Unsupported isolation_level: {isolation_level!r}")

        from .psycopg_pool_driver import POOL_ERRORS

        try:
            pool_cm = self._pool.connection(timeout=timeout)
        except POOL_ERRORS as error:
            raise PoolUnavailableError("no connection available") from error

        try:
            with pool_cm as connection:
                with suppress(AttributeError):
                    connection._role_scope_dirty = True

                self._enter_role_transaction(
                    connection,
                    role=role,
                    read_only=read_only,
                    statement_timeout_ms=statement_timeout_ms,
                    isolation_level=isolation_level,
                )

                tx = _ScopedTransaction(connection, role=role, read_only=read_only)
                body_failed = False
                try:
                    yield tx
                except BaseException:
                    body_failed = True
                    raise
                finally:
                    was_committed = tx._committed
                    was_rolled_back = tx._rolled_back
                    commit_failed = tx._commit_failed
                    saw_error = tx._saw_error
                    tx._seal()

                    is_clean_idle = (
                        not body_failed
                        and not saw_error
                        and bool(getattr(connection, "autocommit", False))
                        and _tx_status_name(connection) == "IDLE"
                    )
                    if commit_failed or bool(getattr(connection, "closed", False)):
                        pass
                    elif (was_committed or was_rolled_back) and is_clean_idle:
                        with suppress(AttributeError):
                            connection._role_scope_dirty = False
                    elif (
                        not was_committed
                        and not was_rolled_back
                        and not body_failed
                        and not saw_error
                        and bool(getattr(connection, "autocommit", False))
                        and _tx_status_name(connection) == "INTRANS"
                    ):
                        try:
                            connection.rollback()
                            if _tx_status_name(connection) == "IDLE":
                                with suppress(AttributeError):
                                    connection._role_scope_dirty = False
                            else:
                                _sanitize_or_discard(connection)
                        except BaseException:
                            _sanitize_or_discard(connection)
                    else:
                        _sanitize_or_discard(connection)
        except POOL_ERRORS as error:
            raise PoolUnavailableError("no connection available") from error


def _configure_role_carrier_connection(connection: Any, *, schema: str) -> None:
    """初始化载体物理连接:`autocommit=True`、受限 `search_path`、`UTC` 与 `READ COMMITTED`。"""

    if not bool(getattr(connection, "autocommit", False)):
        connection.autocommit = True
    cur = _open_raw_cursor(connection)
    try:
        cur.execute(
            "SELECT pg_catalog.set_config('search_path', %s, false)",
            (f"{schema},pg_catalog,pg_temp",),
        )
        cur.execute("SET TIME ZONE 'UTC'")
        cur.execute("SET SESSION CHARACTERISTICS AS TRANSACTION ISOLATION LEVEL READ COMMITTED")
    finally:
        cur.close()
    with suppress(AttributeError):
        connection._role_scope_dirty = False


def create_role_scoped_pool(
    database_url: str,
    *,
    allowed_roles: Iterable[str],
    schema: str = "speech",
    max_size: int = 4,
    max_waiting: int = 16,
    name: str = "speech-role-mux",
    timeout: float = 3.0,
    row_factory: Any = None,
    cursor_factory: Callable[..., Any] | None = None,
) -> PsycopgRoleScopedPool:
    """创建 `autocommit=True` 的角色多路复用连接池(默认不打开)."""

    if not _SCHEMA_IDENTIFIER.match(schema):
        raise ValueError("Invalid database schema identifier")
    if (
        isinstance(max_size, bool)
        or isinstance(max_waiting, bool)
        or not 1 <= max_size <= 64
        or not 1 <= max_waiting <= 1024
    ):
        raise ValueError("Role-scoped pool must be bounded")
    if not _POOL_LABEL.match(name):
        raise ValueError("Invalid role-scoped pool label")
    if timeout <= 0:
        raise ValueError("Pool timeout must be positive")
    validated_roles = _validate_allowed_roles(allowed_roles)

    from psycopg_pool import ConnectionPool

    from .psycopg_driver import ContractCursor, PortableCursor
    from .psycopg_pool_driver import CHECK_BORROWED_CONNECTION

    selected_cursor_factory: Any = (
        cursor_factory
        if cursor_factory is not None
        else (PortableCursor if row_factory is not None else ContractCursor)
    )
    conn_kwargs: dict[str, Any] = {
        "autocommit": True,
        "connect_timeout": 3,
        "cursor_factory": selected_cursor_factory,
    }
    if row_factory is not None:
        conn_kwargs["row_factory"] = row_factory

    def configure(connection: Any) -> None:
        _configure_role_carrier_connection(connection, schema=schema)

    pool: ConnectionPool[Any] = ConnectionPool[Any](
        database_url,
        kwargs=conn_kwargs,
        configure=configure,
        check=CHECK_BORROWED_CONNECTION,
        reset=_pool_reset_hook,
        name=name,
        min_size=0,
        max_size=max_size,
        max_waiting=max_waiting,
        timeout=timeout,
        open=False,
    )
    return PsycopgRoleScopedPool(pool, allowed_roles=validated_roles)
