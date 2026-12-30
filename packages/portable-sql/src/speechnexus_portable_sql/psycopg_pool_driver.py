"""把 psycopg_pool 收敛成契约里的 `Pool` 与单事务角色多路复用池.

这里是部署期「驱动 / DSN / profile 选择」的那一处(ADR 0016):业务层只看见
`Pool`、`Connection` 或 `RoleScopedTransaction`,池的类型、异常名与等待语义都不外泄。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

import psycopg
from psycopg import IsolationLevel
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout, TooManyRequests

from .contract import ExecutableConnection, PoolUnavailableError
from .psycopg_driver import ContractCursor, PortableConnection, portable_error

POOL_ERRORS = (PoolClosed, PoolTimeout, TooManyRequests)

#: 借出前校验一条池化连接是否还活着。服务器重启或网络重置后,池里那条空闲连接的对象还在、
#: 后端已经没了;psycopg_pool 在每次借出时调用这个回调,失败就丢弃并按退避重取,所以「死连接」
#: 在到达业务语句之前就被淘汰。放在这里是因为它是**池层**的一条不变量:业务语句不加重试,
#: 也无法区分「连接已死」与「语句失败」。超时仍由 `timeout` 决定,连不上数据库时照样快速失败。
CHECK_BORROWED_CONNECTION = ConnectionPool.check_connection


class PsycopgPool:
    """`ConnectionPool` 的薄包装:只做获取与错误翻译。"""

    __slots__ = ("_pool",)

    def __init__(self, pool: ConnectionPool[Any]) -> None:
        self._pool = pool

    def open(self) -> None:
        self._pool.open()

    def close(self) -> None:
        self._pool.close()

    @contextmanager
    def connection(self, *, timeout: float | None = None) -> Iterator[ExecutableConnection]:
        try:
            with self._pool.connection(timeout=timeout) as connection:
                yield cast(ExecutableConnection, PortableConnection(connection))
        except POOL_ERRORS as error:
            # 还没发出语句:与语句失败分开,让调用方按「存储不可用」处理。
            raise PoolUnavailableError("no connection available") from error
        except psycopg.Error as error:
            raise portable_error(error) from error


def create_pool(
    database_url: str,
    *,
    schema: str,
    max_size: int = 4,
    max_waiting: int = 16,
    name: str = "speech-coordination",
    timeout: float = 3,
) -> PsycopgPool:
    """建一个已配置好 search_path / 时区 / 游标工厂的池,但先不打开."""

    def configure(connection: Any) -> None:
        connection.isolation_level = IsolationLevel.READ_COMMITTED
        # PostgreSQL 默认会在可信 schema 之前搜索 pg_temp。
        connection.execute(
            "SELECT set_config('search_path', ?, false)", (schema + ",pg_catalog,pg_temp",)
        )
        connection.execute("SET TIME ZONE 'UTC'")
        connection.commit()

    pool: ConnectionPool[Any] = ConnectionPool[Any](
        database_url,
        kwargs={
            "connect_timeout": 3,
            # 池交给业务的每条连接都按 `?` 契约翻译;业务代码不知道驱动参数标记。
            "cursor_factory": ContractCursor,
        },
        configure=configure,
        check=CHECK_BORROWED_CONNECTION,
        name=name,
        min_size=0,
        max_size=max_size,
        max_waiting=max_waiting,
        timeout=timeout,
        open=False,
    )
    return PsycopgPool(pool)


from .role_pool import (  # noqa: E402
    PsycopgRoleScopedPool,
    RoleScopeClosedError,
    RoleScopedTransaction,
    UnscopedRoleError,
    create_role_scoped_pool,
)

__all__ = [
    "CHECK_BORROWED_CONNECTION",
    "POOL_ERRORS",
    "PsycopgPool",
    "PsycopgRoleScopedPool",
    "RoleScopeClosedError",
    "RoleScopedTransaction",
    "UnscopedRoleError",
    "create_pool",
    "create_role_scoped_pool",
]
