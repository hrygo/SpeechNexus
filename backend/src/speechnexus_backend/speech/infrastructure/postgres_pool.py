"""Explicit bounded PostgreSQL pool shared by narrow speech transaction adapters."""

from __future__ import annotations

import re
from typing import Any

from speechnexus_portable_sql.psycopg_driver import PortableCursor
from speechnexus_portable_sql.psycopg_pool_driver import CHECK_BORROWED_CONNECTION
from speechnexus_portable_sql.vendor import ConnectionPool, IsolationLevel, dict_row, psycopg

type SpeechConnection = psycopg.Connection[dict[str, Any]]
type SpeechPool = ConnectionPool[SpeechConnection]


def speech_pool(
    database_url: str,
    *,
    schema: str = "speech",
    max_size: int = 4,
    max_waiting: int = 16,
    name: str = "speech-coordination",
) -> SpeechPool:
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
