"""Explicit bounded PostgreSQL pool shared by narrow speech transaction adapters."""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from contextlib import AbstractContextManager, contextmanager
from typing import Any, Literal, cast

from speechnexus_portable_sql import (
    CommitUnknownError,
    ContractError,
    PsycopgRoleScopedPool,
    RoleScopedTransaction,
    create_role_scoped_pool,
)
from speechnexus_portable_sql.pool import PoolUnavailableError
from speechnexus_portable_sql.psycopg_driver import PortableCursor
from speechnexus_portable_sql.psycopg_pool_driver import CHECK_BORROWED_CONNECTION
from speechnexus_portable_sql.vendor import (
    ConnectionPool,
    IsolationLevel,
    PoolClosed,
    PoolTimeout,
    TooManyRequests,
    dict_row,
    psycopg,
)

type _IsolationName = Literal["READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE"]
type SpeechConnection = psycopg.Connection[dict[str, Any]]
type SpeechPool = ConnectionPool[SpeechConnection] | Any

_SET_TRANSACTION_RE = re.compile(r"\A\s*SET\s+TRANSACTION\s+(.+?)\s*;?\s*\Z", re.IGNORECASE)
_ISOLATION_TOKEN_RE = re.compile(
    r"\AISOLATION\s+LEVEL\s+(READ\s+COMMITTED|REPEATABLE\s+READ|SERIALIZABLE)\Z",
    re.IGNORECASE,
)
_SAVEPOINT_SET_CONFIG_TIMEOUT_RE = re.compile(
    r"\A\s*[S]ELECT\s+(?:pg_catalog\.)?set_config\(\s*'statement_timeout'\s*,\s*"
    r"(\?|%s|'[^']*')\s*,\s*(?:true|'true'|'t'|'on'|'1')\s*\)\s*;?\s*\Z",
    re.IGNORECASE,
)
_SAVEPOINT_SET_LOCAL_TIMEOUT_RE = re.compile(
    r"\A\s*SET\s+LOCAL\s+statement_timeout\s*(?:=|TO)\s*'([^']*)'\s*;?\s*\Z",
    re.IGNORECASE,
)
_POSITIVE_TIMEOUT_VALUE_RE = re.compile(
    r"\A\s*([1-9][0-9]*)\s*(?:ms|s|min)?\s*\Z",
    re.IGNORECASE,
)


def _match_savepoint_local_statement_timeout(
    query: Any,
    params: Any,
) -> tuple[Literal["select", "command"], str] | None:
    """Detect a standalone positive local ``statement_timeout`` probe inside a savepoint.

    Existing ``SpeechPool`` cursor wrappers issue a per-statement local
    ``statement_timeout`` probe before every query (including inside
    ``insert_if_absent``'s internal savepoint), while the outer
    ``RoleScopedTransaction`` has already established a bounded transaction-local
    ``statement_timeout`` at ``BEGIN`` (and at ``savepoint_depth == 0``).
    """
    if not isinstance(query, str):
        return None
    sc_match = _SAVEPOINT_SET_CONFIG_TIMEOUT_RE.match(query)
    if sc_match is not None:
        token = sc_match.group(1)
        if token in ("?", "%s"):
            if (
                not isinstance(params, Sequence)
                or isinstance(params, str | bytes)
                or len(params) != 1
            ):
                return None
            raw_param = params[0]
            if isinstance(raw_param, bool) or not isinstance(raw_param, str | int):
                return None
            candidate = str(raw_param)
        else:
            if params not in (None, (), []):
                return None
            candidate = token[1:-1]
        if _POSITIVE_TIMEOUT_VALUE_RE.match(candidate) is None:
            return None
        return ("select", candidate.strip())

    sl_match = _SAVEPOINT_SET_LOCAL_TIMEOUT_RE.match(query)
    if sl_match is not None and params in (None, (), []):
        candidate = sl_match.group(1)
        if _POSITIVE_TIMEOUT_VALUE_RE.match(candidate) is None:
            return None
        return ("command", "")
    return None


def _parse_leading_set_transaction(
    query: Any,
    *,
    current_read_only: bool,
    current_isolation: _IsolationName | None,
    locked_read_only: bool,
) -> tuple[bool, _IsolationName | None] | None:
    """Fold a leading static ``SET TRANSACTION ...`` into 1-RTT ``BEGIN ...`` options."""
    if not isinstance(query, str):
        return None
    match = _SET_TRANSACTION_RE.match(query)
    if match is None:
        return None
    clauses = [part.strip() for part in match.group(1).split(",") if part.strip()]
    if not clauses:
        raise ContractError("Malformed SET TRANSACTION clause")
    read_only = current_read_only
    isolation = current_isolation
    for clause in clauses:
        upper = " ".join(clause.upper().split())
        if upper == "READ ONLY":
            read_only = True
            continue
        if upper == "READ WRITE":
            if locked_read_only:
                raise ContractError("Cannot switch a read-only role-scoped pool to READ WRITE")
            read_only = False
            continue
        iso_match = _ISOLATION_TOKEN_RE.match(upper)
        if iso_match is not None:
            isolation = cast(_IsolationName, " ".join(iso_match.group(1).upper().split()))
            continue
        raise ContractError(f"Unsupported SET TRANSACTION mode: {clause!r}")
    return read_only, isolation


class _EmptyCursorResult:
    """Inert cursor result returned when a leading ``SET TRANSACTION`` is folded."""

    __slots__ = ()

    @property
    def rowcount(self) -> int:
        return -1

    @property
    def description(self) -> None:
        return None

    def fetchone(self) -> None:
        return None

    def fetchmany(self, size: int = 0) -> list[dict[str, Any]]:
        return []

    def fetchall(self) -> list[dict[str, Any]]:
        return []


class _SingleSetConfigCursorResult:
    """Synthetic 1-row result when eliding a savepoint-scoped ``set_config`` timeout probe."""

    __slots__ = ("_consumed", "_row")

    def __init__(self, value: str) -> None:
        self._row: dict[str, Any] = {"set_config": value}
        self._consumed = False

    @property
    def rowcount(self) -> int:
        return 1

    @property
    def description(self) -> None:
        return None

    def fetchone(self) -> dict[str, Any] | None:
        if self._consumed:
            return None
        self._consumed = True
        return dict(self._row)

    def fetchmany(self, size: int = 1) -> list[dict[str, Any]]:
        if self._consumed or size == 0:
            return []
        self._consumed = True
        return [dict(self._row)]

    def fetchall(self) -> list[dict[str, Any]]:
        if self._consumed:
            return []
        self._consumed = True
        return [dict(self._row)]


_EMPTY_CURSOR_RESULT = _EmptyCursorResult()


class _LazyRoleScopedCursor:
    """Cursor wrapper that defers 1-RTT role entry until the first real SQL statement."""

    __slots__ = ("_conn", "_delegate", "_synthetic")

    def __init__(self, conn: _RoleScopedSpeechConnection) -> None:
        self._conn = conn
        self._delegate: Any = None
        self._synthetic: _EmptyCursorResult | _SingleSetConfigCursorResult | None = None

    def _active_cursor(self) -> Any:
        if self._delegate is None:
            tx = self._conn._ensure_tx()
            self._delegate = tx.cursor()
        return self._delegate

    @property
    def connection(self) -> Any:
        return self._active_cursor().connection

    def execute(
        self,
        query: Any,
        params: Any = None,
        *,
        prepare: bool | None = None,
        binary: bool | None = None,
    ) -> Any:
        if self._conn._tx is None and not params and self._conn._try_fold_set_transaction(query):
            self._synthetic = _EMPTY_CURSOR_RESULT
            return self
        if self._conn._tx is not None and self._conn._tx.savepoint_depth > 0:
            matched = _match_savepoint_local_statement_timeout(query, params)
            if matched is not None:
                kind, val = matched
                self._synthetic = (
                    _SingleSetConfigCursorResult(val) if kind == "select" else _EMPTY_CURSOR_RESULT
                )
                return self
        self._synthetic = None
        cur = self._active_cursor()
        if prepare is None and binary is None:
            cur.execute(query, params)
        else:
            cur.execute(query, params, prepare=prepare, binary=binary)
        return self

    def executemany(self, query: Any, params_seq: Any, *, returning: bool = False) -> None:
        self._synthetic = None
        self._active_cursor().executemany(query, params_seq, returning=returning)

    @property
    def rowcount(self) -> int:
        if self._synthetic is not None:
            return self._synthetic.rowcount
        if self._delegate is None:
            return -1
        return int(self._delegate.rowcount)

    @property
    def description(self) -> Any:
        if self._synthetic is not None:
            return self._synthetic.description
        if self._delegate is None:
            return None
        return self._delegate.description

    def fetchone(self) -> Any:
        if self._synthetic is not None:
            return self._synthetic.fetchone()
        if self._delegate is None:
            return None
        return self._delegate.fetchone()

    def fetchmany(self, size: int = 0) -> list[dict[str, Any]]:
        if self._synthetic is not None:
            return self._synthetic.fetchmany(size)
        if self._delegate is None:
            return []
        return list(self._delegate.fetchmany(size))

    def fetchall(self) -> list[dict[str, Any]]:
        if self._synthetic is not None:
            return self._synthetic.fetchall()
        if self._delegate is None:
            return []
        return list(self._delegate.fetchall())

    def close(self) -> None:
        if self._delegate is not None:
            self._delegate.close()

    def __enter__(self) -> _LazyRoleScopedCursor:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


class _RoleScopedSpeechConnection:
    """Adapt ``PsycopgRoleScopedPool`` to the ``SpeechConnection`` context contract.

    Matches ``ConnectionPool[SpeechConnection]`` semantics expected by existing
    ``Postgres*`` repositories:
    - Folds leading ``SET TRANSACTION ...`` into the 1-RTT ``transaction_as_role``
      pipeline (no extra round-trip and no post-``BEGIN`` ``SET TRANSACTION`` error).
    - Supports both outer ``with connection.transaction():`` blocks and nested
      ``with connection.transaction():`` savepoints.
    - Commits automatically on clean context exit and rolls back on exception,
      preserving native ``psycopg`` / ``psycopg_pool`` exception types for callers.
    """

    __slots__ = (
        "_locked_read_only",
        "_outer_tx_active",
        "_pending_isolation",
        "_pending_read_only",
        "_role",
        "_role_pool",
        "_savepoint_seq",
        "_statement_timeout_ms",
        "_timeout",
        "_tx",
        "_tx_cm",
    )

    def __init__(
        self,
        role_pool: PsycopgRoleScopedPool,
        *,
        role: str,
        read_only: bool,
        statement_timeout_ms: int,
        timeout: float | None,
    ) -> None:
        self._role_pool = role_pool
        self._role = role
        self._locked_read_only = read_only
        self._pending_read_only = read_only
        self._pending_isolation: _IsolationName | None = None
        self._statement_timeout_ms = statement_timeout_ms
        self._timeout = timeout
        self._tx_cm: AbstractContextManager[RoleScopedTransaction] | None = None
        self._tx: RoleScopedTransaction | None = None
        self._outer_tx_active = False
        self._savepoint_seq = 0

    def _try_fold_set_transaction(self, query: Any) -> bool:
        if self._tx is not None:
            return False
        folded = _parse_leading_set_transaction(
            query,
            current_read_only=self._pending_read_only,
            current_isolation=self._pending_isolation,
            locked_read_only=self._locked_read_only,
        )
        if folded is None:
            return False
        self._pending_read_only, self._pending_isolation = folded
        return True

    def _ensure_tx(self) -> RoleScopedTransaction:
        if self._tx is not None:
            return self._tx
        cm = self._role_pool.transaction_as_role(
            self._role,
            read_only=self._pending_read_only,
            statement_timeout_ms=self._statement_timeout_ms,
            isolation_level=self._pending_isolation,
            timeout=self._timeout,
        )
        try:
            tx = cm.__enter__()
        except PoolUnavailableError as error:
            cause = error.__cause__
            if isinstance(cause, PoolClosed | PoolTimeout | TooManyRequests):
                raise cause from None
            raise
        self._tx_cm = cm
        self._tx = tx
        return tx

    def execute(self, query: Any, params: Sequence[Any] | None = ()) -> Any:
        if self._tx is None and not params and self._try_fold_set_transaction(query):
            return _EMPTY_CURSOR_RESULT
        tx = self._ensure_tx()
        if tx.savepoint_depth > 0:
            matched = _match_savepoint_local_statement_timeout(query, params)
            if matched is not None:
                kind, val = matched
                return (
                    _SingleSetConfigCursorResult(val) if kind == "select" else _EMPTY_CURSOR_RESULT
                )
        return tx.execute(query, params)

    def cursor(self, *args: Any, **kwargs: Any) -> Any:
        if args or kwargs:
            tx = self._ensure_tx()
            return tx.cursor(*args, **kwargs)
        return _LazyRoleScopedCursor(self)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        if self._tx is None and not self._outer_tx_active:
            self._outer_tx_active = True
            try:
                yield
            except BaseException:
                self._rollback_if_open()
                raise
            else:
                self._commit_if_open()
            finally:
                self._outer_tx_active = False
            return

        tx = self._ensure_tx()
        self._savepoint_seq += 1
        sp_name = f"speech_tx_sp_{self._savepoint_seq}"
        with tx.savepoint(sp_name):
            yield

    def commit(self) -> None:
        self._commit_if_open()

    def rollback(self) -> None:
        self._rollback_if_open()

    def _commit_if_open(self) -> None:
        if self._tx is not None and not self._tx.closed:
            try:
                self._tx.commit()
            except CommitUnknownError as error:
                cause = error.__cause__
                if isinstance(cause, psycopg.Error):
                    raise cause from error
                raise

    def _rollback_if_open(self) -> None:
        if self._tx is not None and not self._tx.closed:
            self._tx.rollback()

    def _finalize(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: Any,
    ) -> None:
        if self._tx_cm is None:
            return
        try:
            if exc_type is None:
                self._commit_if_open()
            else:
                self._rollback_if_open()
        finally:
            self._tx_cm.__exit__(exc_type, exc_val, exc_tb)
            self._tx_cm = None
            self._tx = None


class RoleScopedSpeechPool:
    """Bind a shared ``PsycopgRoleScopedPool`` to one narrow runtime role as a ``SpeechPool``."""

    __slots__ = ("_closed", "_owns_pool", "_read_only", "_role", "_role_pool", "_timeout_ms")

    def __init__(
        self,
        role_pool: PsycopgRoleScopedPool,
        *,
        role: str,
        read_only: bool = False,
        statement_timeout_ms: int = 3000,
        owns_pool: bool = False,
    ) -> None:
        if role not in role_pool.allowed_roles:
            raise ValueError(f"Role {role!r} is not registered on this multiplexed pool")
        if isinstance(statement_timeout_ms, bool) or statement_timeout_ms <= 0:
            raise ValueError("statement_timeout_ms must be positive")
        self._role_pool = role_pool
        self._role = role
        self._read_only = read_only
        self._timeout_ms = statement_timeout_ms
        self._owns_pool = owns_pool
        self._closed = False

    @property
    def role(self) -> str:
        return self._role

    @property
    def read_only(self) -> bool:
        return self._read_only

    @property
    def closed(self) -> bool:
        return self._closed or self._role_pool.closed

    def open(self) -> None:
        if self._owns_pool:
            self._role_pool.open()
        self._closed = False

    def close(self) -> None:
        self._closed = True
        if self._owns_pool:
            self._role_pool.close()

    @contextmanager
    def connection(self, timeout: float | None = None) -> Iterator[SpeechConnection]:
        if self.closed:
            raise PoolClosed("role-scoped speech pool is closed")
        scoped = _RoleScopedSpeechConnection(
            self._role_pool,
            role=self._role,
            read_only=self._read_only,
            statement_timeout_ms=self._timeout_ms,
            timeout=timeout,
        )
        try:
            yield cast(SpeechConnection, scoped)
        except BaseException as exc:
            scoped._finalize(type(exc), exc, exc.__traceback__)
            raise
        else:
            scoped._finalize(None, None, None)


def role_mux_speech_pool(
    database_url: str,
    *,
    allowed_roles: Iterable[str],
    schema: str = "speech",
    max_size: int = 4,
    max_waiting: int = 16,
    name: str = "speech-role-mux",
    timeout: float = 3.0,
) -> PsycopgRoleScopedPool:
    """Create a ``dict_row`` + ``PortableCursor`` multiplexed pool for ``speech`` adapters."""
    return create_role_scoped_pool(
        database_url,
        allowed_roles=allowed_roles,
        schema=schema,
        max_size=max_size,
        max_waiting=max_waiting,
        name=name,
        timeout=timeout,
        row_factory=dict_row,
        cursor_factory=PortableCursor,
    )


def speech_pool(
    database_url: str,
    *,
    schema: str = "speech",
    max_size: int = 4,
    max_waiting: int = 16,
    name: str = "speech-coordination",
) -> ConnectionPool[SpeechConnection]:
    if not re.fullmatch(r"[a-z][a-z0-9_]{2,62}", schema):
        raise ValueError("Invalid speech schema")
    if not 1 <= max_size <= 64 or not 1 <= max_waiting <= 1024:
        raise ValueError("Speech pool must be bounded")
    if not re.fullmatch(r"[a-z0-9-]{1,64}", name):
        raise ValueError("Invalid speech pool label")

    def configure(connection: SpeechConnection) -> None:
        connection.isolation_level = IsolationLevel.READ_COMMITTED
        # PostgreSQL otherwise implicitly searches pg_temp before trusted schemas.
        connection.execute(
            "SELECT set_config('search_path', ?, false)", (schema + ",pg_catalog,pg_temp",)
        )
        connection.execute("SET TIME ZONE 'UTC'")
        connection.commit()

    return ConnectionPool[SpeechConnection](
        database_url,
        kwargs={
            "row_factory": dict_row,
            "connect_timeout": 3,
            # 池交给业务的每条连接都按 `?` 契约翻译;业务代码不需要知道驱动参数标记。
            "cursor_factory": PortableCursor,
        },
        configure=configure,
        # 池层唯一的借出前校验:失效连接在到达业务语句前被淘汰,见 CHECK_BORROWED_CONNECTION。
        check=CHECK_BORROWED_CONNECTION,
        name=name,
        min_size=0,
        max_size=max_size,
        max_waiting=max_waiting,
        timeout=3,
        open=False,
    )


def require_non_owner_runtime_role(connection: SpeechConnection, schema: str) -> None:
    """Check both login and effective roles before runtime DB access."""
    identities = connection.execute(
        "SELECT SESSION_USER AS login, CURRENT_USER AS effective"
    ).fetchone()
    if identities is None:
        raise ValueError("Runtime requires a non-owner role without DDL")
    # A startup role can hide the login's authority. RESET ROLE restores
    # that startup role; inspect both names without changing roles/grants.
    for role in dict.fromkeys((identities["login"], identities["effective"])):
        row = connection.execute(
            "SELECT r.rolsuper OR pg_catalog.has_schema_privilege(CAST(? AS "
            "name),?,'CREATE') "
            "OR pg_catalog.pg_has_role(CAST(? AS name),d.datdba,'MEMBER') OR EXISTS ("
            "SELECT 1 FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n "
            "ON n.oid=c.relnamespace WHERE n.nspname=? "
            "AND pg_catalog.pg_has_role(CAST(? AS name),c.relowner,'MEMBER')) AS forbidden "
            "FROM pg_catalog.pg_roles r CROSS JOIN pg_catalog.pg_database d "
            "WHERE r.rolname=? AND d.datname=CURRENT_DATABASE()",
            (
                role,
                schema,
                role,
                schema,
                role,
                role,
            ),
        ).fetchone()
        if row is None or row["forbidden"]:
            raise ValueError("Runtime requires a non-owner role without DDL")


__all__ = [
    "RoleScopedSpeechPool",
    "SpeechConnection",
    "SpeechPool",
    "require_non_owner_runtime_role",
    "role_mux_speech_pool",
    "speech_pool",
]
