"""池层必须自己吸收「空闲连接已死」:重启后的第一条语句不能落到业务上.

演练现场(#1345):`postgres-0` 重建后,池里那条空闲连接已被服务器关掉,业务语句拿到它,
用户看到一次 503。判据是注入即红:把这条死连接造成的影响(后端被
`pg_terminate_backend`)注入进池,修复后下一次借出必须换一条可用的连接。
"""

from __future__ import annotations

import os
import time

import psycopg
import pytest

from speechnexus_portable_sql.contract import PoolUnavailableError
from speechnexus_portable_sql.psycopg_pool_driver import create_pool


def _dsn() -> str:
    """缺 DSN 时失败而不是跳过:数据库用例不得把「没配环境」降级成通过。"""

    value = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not value:
        raise AssertionError(
            "Configure an isolated PostgreSQL DSN in SPEECHNEXUS_TEST_DATABASE_URL"
        )
    return value


def _backend_pid(url: str) -> int:
    with psycopg.connect(url, autocommit=True) as killer:
        row = killer.execute("SELECT pg_backend_pid()").fetchone()
    assert row is not None
    return int(row[0])


def test_an_idle_connection_killed_underneath_the_pool_is_replaced() -> None:
    url = _dsn()
    pool = create_pool(url, schema="public", max_size=1, name="pool-borrow-check")
    pool.open()
    try:
        with pool.connection(timeout=3) as connection:
            rows = connection.execute("SELECT pg_backend_pid() AS pid", ()).fetchall()
        pooled_pid = int(rows[0]["pid"])

        # 这就是一次重启对池的可见效果:池里那条连接的后端已经没了,连接对象还不知道。
        with psycopg.connect(url, autocommit=True) as killer:
            killer.execute("SELECT pg_terminate_backend(%s)", (pooled_pid,))
            gone = killer.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE pid = %s", (pooled_pid,)
            ).fetchone()
        assert gone is not None and gone[0] == 0

        # 下一次借出要么换一条连接,要么把死连接淘汰后重取;绝不能把死连接交给语句。
        with pool.connection(timeout=3) as connection:
            rows = connection.execute("SELECT 1 AS answer", ()).fetchall()
        assert rows[0]["answer"] == 1
    finally:
        pool.close()


def test_an_unreachable_database_still_fails_fast() -> None:
    """淘汰坏连接不能变成无限重试:连不上时要在池超时内给出 PoolUnavailableError。"""

    pool = create_pool(
        "postgresql://speechnexus@127.0.0.1:1/absent",
        schema="public",
        max_size=1,
        name="pool-borrow-check-down",
        timeout=1,
    )
    pool.open()
    started = time.monotonic()
    try:
        with pytest.raises(PoolUnavailableError), pool.connection(timeout=1):
            pass
    finally:
        pool.close()
    elapsed = time.monotonic() - started
    assert elapsed < 5, elapsed


def test_the_speech_pool_factory_replaces_the_same_way() -> None:
    """后端所有池都从 `speech_pool()` 出:这条用例证明那条唯一装配点也带着同一份校验。"""

    from speechnexus_backend.speech.infrastructure.postgres_pool import speech_pool

    url = _dsn()
    pool = speech_pool(url, schema="public", max_size=1, name="speech-pool-borrow-check")
    pool.open()
    try:
        with pool.connection(timeout=3) as connection:
            rows = connection.execute("SELECT pg_backend_pid() AS pid", ()).fetchall()
        pooled_pid = int(rows[0]["pid"])
        with psycopg.connect(url, autocommit=True) as killer:
            killer.execute("SELECT pg_terminate_backend(%s)", (pooled_pid,))
        with pool.connection(timeout=3) as connection:
            rows = connection.execute("SELECT 42 AS answer", ()).fetchall()
        assert rows[0]["answer"] == 42
    finally:
        pool.close()
