"""workbench 键锁:同键排队、异键并行、碰撞只加竞争(真 PG、真 runtime 角色).

前半部分走 `PostgresVersionUnitOfWork` 的 `claim_receipt` / `WorkbenchVersions.create_project`,
不直接压库里那两条语句。锁等待由第三个连接读 `pg_stat_activity`(`wait_event_type='Lock'`)
观测,不用 sleep 猜时序。

后半部分逐站点钉住同一张 `keyed_locks` 表上的另外三个调用点:提审受理
(`PostgresMinutesTasks.enqueue`)、会议受理(`PostgresMeetings.create`)、删除受理
(`WorkbenchDeletions.preview`)。三条用例的形状相同:**外部会话先持住该键折出的那一行**,
站点就必须停在这一行上;把键锁换回 `pg_advisory_xact_lock`(或把取锁那一步删掉)时,站点
会立刻完成,`_waits_for_the_keyed_row` 的断言随即变红 —— 这就是「锁还在不在产品路径上」的
判据,而不是「这段代码里有没有出现过某个函数名」。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from speechnexus_backend.workbench.application.deletions import WorkbenchDeletions
from speechnexus_backend.workbench.application.llm import LlmProfile
from speechnexus_backend.workbench.application.version_ports import MutationScope, VersionStoreError
from speechnexus_backend.workbench.application.versions import WorkbenchVersions
from speechnexus_backend.workbench.domain.deletion import DeletionPlan, DeletionTarget
from speechnexus_backend.workbench.domain.versions import Project, Transcript
from speechnexus_backend.workbench.infrastructure.deletion_codec import plan_digest
from speechnexus_backend.workbench.infrastructure.postgres_deletions import (
    PostgresDeletionUnitOfWork,
    _DeletionSession,
    deletion_claim_lock_key,
    deletion_receipt_digest,
)
from speechnexus_backend.workbench.infrastructure.postgres_meetings import (
    PostgresMeetings,
    meeting_claim_lock_key,
)
from speechnexus_backend.workbench.infrastructure.postgres_meetings import (
    _digest as meeting_request_digest,
)
from speechnexus_backend.workbench.infrastructure.postgres_minutes_tasks import (
    PostgresMinutesTasks,
    minutes_lock_key,
)
from speechnexus_backend.workbench.infrastructure.postgres_minutes_tasks import (
    _key as minutes_request_digest,
)
from speechnexus_backend.workbench.infrastructure.postgres_versions import (
    PostgresVersionUnitOfWork,
    _Session,
    receipt_lock_key,
)
from speechnexus_backend.workbench.infrastructure.runtime_schema import (
    bootstrap_sql,
    runtime_grants_sql,
)
from speechnexus_backend.workbench.runtime import RuntimeStartupError, check_database
from speechnexus_backend.workbench.runtime_settings import WorkbenchSettings
from speechnexus_portable_sql.keyed_lock import (
    KEYED_LOCK_BUCKET_COLUMN,
    KEYED_LOCK_ROW_LOCK_COLUMN,
    KEYED_LOCK_TABLE,
    bucket_for_key,
)
from speechnexus_portable_sql.psycopg_driver import connect_async as portable_connect_async

pytestmark = pytest.mark.integration

WORKSPACE = "workspace-keyed-lock"
SCOPE: MutationScope = ("project.create", WORKSPACE)

#: `PostgresVersionUnitOfWork` 在事务里给会话起的名字:观测锁等待时按它筛后端,
#: 不按「碰巧只有两条连接」猜。
_APPLICATION_NAME = "speechnexus-workbench-versions"
_LOCK_WAIT_SQL = (
    "SELECT COUNT(*) FROM pg_stat_activity WHERE application_name = ? AND wait_event_type = 'Lock'"
)


#: 运行时登录的合成口令。`SPEECHNEXUS_TEST_DATABASE_URL` 在 CI 指向 TCP 的
#: `postgres:16.15-alpine` 服务容器(host 认证 scram),而无口令角色只在本机 trust 集群上
#: 能连:不设口令时网关在第一条连接就被拒绝,报的是「数据库不可用」,与授权面无关。
_RUNTIME_PASSWORD = "synthetic_keyed_lock_runtime"


@dataclass
class Store:
    owner_dsn: str
    runtime_dsn: str
    schema: str
    role: str

    def settings(self) -> WorkbenchSettings:
        return WorkbenchSettings(
            database_url=SecretStr(self.runtime_dsn),
            database_schema=self.schema,
            workspace_id=WORKSPACE,
            deployment_id="deployment-keyed-lock",
            cursor_key=SecretStr("keyed-lock-cursor-key-0000000000"),
        )

    @property
    def unit(self) -> WorkbenchVersions:
        return WorkbenchVersions(self.uow())

    def uow(self) -> PostgresVersionUnitOfWork:
        """等待预算高于默认值:默认 `lock_timeout` 会让「排队」变成「超时失败」."""

        return PostgresVersionUnitOfWork(
            self.runtime_dsn,
            schema=self.schema,
            transaction_timeout=30,
            lock_timeout_ms=15_000,
            statement_timeout_ms=20_000,
        )


@asynccontextmanager
async def _observer(dsn: str) -> AsyncIterator[Any]:
    """只读观测连接:走同一个驱动适配层,所以这里的语句也用契约的 `?`."""

    connection = await portable_connect_async(dsn, autocommit=True)
    try:
        yield connection
    finally:
        connection.pgconn.finish()


async def _lock_waits(observer: Any) -> int:
    cursor = await observer.execute(_LOCK_WAIT_SQL, (_APPLICATION_NAME,))
    row = await cursor.fetchone()
    assert row is not None
    value = row[0]
    assert isinstance(value, int)
    return value


async def _await_lock_wait(observer: Any, *, limit: float = 15.0) -> int:
    """等到至少有一个本模块的后端在等锁,返回观测到的等待数(0 表示等不到)."""

    loop = asyncio.get_running_loop()
    deadline = loop.time() + limit
    while True:
        waits = await _lock_waits(observer)
        if waits:
            return waits
        if loop.time() >= deadline:
            return 0
        await asyncio.sleep(0.05)


async def _commit_one_lock(store: Store, key: str) -> None:
    """先让这个键的桶行**已提交地存在**,再压并发.

    为什么必须先热身:桶行是懒建的,第一次使用它的事务在插入时会被唯一索引挡住(未提交的
    索引项),那一段等待与行锁无关。只有「行已存在」时,同键排序才完全由 `SELECT … FOR UPDATE`
    给出 —— 这也是重放路径的真实形态(第二次请求时行一定在了)。
    """

    async with store.uow().transaction() as session:
        assert await session.claim_receipt(SCOPE, key) is None


@pytest.fixture
async def store() -> AsyncIterator[Store]:
    dsn = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not dsn:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")

    schema = "sn_keyed_lock_" + uuid4().hex[:12]
    role = "sn_kl_rt_" + uuid4().hex[:12]
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as owner:
        await owner.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                sql.Identifier(role), sql.Literal(_RUNTIME_PASSWORD)
            )
        )
        try:
            await owner.execute(bootstrap_sql(schema))
            await owner.execute(runtime_grants_sql(schema, role))
            yield Store(
                dsn,
                make_conninfo(dsn, user=role, password=_RUNTIME_PASSWORD),
                schema,
                role,
            )
        finally:
            await owner.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema))
            )
            await owner.execute(sql.SQL("DROP OWNED BY {}").format(sql.Identifier(role)))
            await owner.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(role)))


async def test_the_same_key_waits_for_the_first_receipt_and_then_completes(
    store: Store,
) -> None:
    """同键:第二个受理在行锁上排队,第一个提交后它才继续,两笔都成功。"""

    unit = store.unit
    await _commit_one_lock(store, "same-key")
    claimed = asyncio.Event()
    released = asyncio.Event()

    async def hold_the_key() -> None:
        async with store.uow().transaction() as session:
            assert await session.claim_receipt(SCOPE, "same-key") is None
            claimed.set()
            await released.wait()

    async def create_with_the_same_key() -> str:
        project = await unit.create_project(
            workspace_id=WORKSPACE, name="同键串行", idempotency_key="same-key"
        )
        return project.id

    async with _observer(store.owner_dsn) as observer:
        first = asyncio.create_task(hold_the_key())
        try:
            await asyncio.wait_for(claimed.wait(), 20)
            second = asyncio.create_task(create_with_the_same_key())
            waits = await _await_lock_wait(observer)
            assert waits >= 1, "the second receipt did not wait on the keyed lock row"
            assert not second.done()
            released.set()
            project_id = await asyncio.wait_for(second, 30)
            await asyncio.wait_for(first, 30)
            assert await _lock_waits(observer) == 0
        finally:
            released.set()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)

    assert await unit.create_project(
        workspace_id=WORKSPACE, name="同键串行", idempotency_key="same-key"
    ) == await unit.get_project(project_id)


async def test_two_different_keys_both_proceed_while_one_holds_its_key(store: Store) -> None:
    """异键:第一个键被持有时,另一个键照常开始并提交(这是替代 advisory lock 要保住的性质)。"""

    unit = store.unit
    await _commit_one_lock(store, "first-key")
    claimed = asyncio.Event()
    released = asyncio.Event()

    async def hold_the_first_key() -> None:
        async with store.uow().transaction() as session:
            assert await session.claim_receipt(SCOPE, "first-key") is None
            claimed.set()
            await released.wait()

    async with _observer(store.owner_dsn) as observer:
        first = asyncio.create_task(hold_the_first_key())
        try:
            await asyncio.wait_for(claimed.wait(), 20)
            second = asyncio.create_task(
                unit.create_project(
                    workspace_id=WORKSPACE, name="异键并行", idempotency_key="second-key"
                )
            )
            project = await asyncio.wait_for(second, 15)
            assert not first.done(), "the other key's transaction finished before ours"
            assert await _lock_waits(observer) == 0
        finally:
            released.set()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)

    replayed = await unit.create_project(
        workspace_id=WORKSPACE, name="异键并行", idempotency_key="second-key"
    )
    assert replayed == project


def _keys_sharing_one_bucket(schema: str) -> tuple[str, str]:
    """找出两个**完整键不同、桶号相同**的幂等键:碰撞是设计内的情形,用例要能构造它."""

    seen: dict[int, str] = {}
    for index in range(20_000):
        key = f"collision-{index}"
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
        bucket = int(bucket_for_key(receipt_lock_key(schema, SCOPE, digest)))
        if bucket in seen:
            return seen[bucket], key
        seen[bucket] = key
    raise AssertionError("no two keys shared a bucket; the probe would be vacuous")


async def test_two_keys_on_one_bucket_row_contend_but_keep_separate_identities(
    store: Store,
) -> None:
    """碰撞:两笔事务等同一行(竞争),但各自的重放身份互不覆盖(没有别名)。"""

    first_key, second_key = _keys_sharing_one_bucket(store.schema)
    unit = store.unit
    await _commit_one_lock(store, first_key)
    claimed = asyncio.Event()
    released = asyncio.Event()

    async def hold_the_first_key() -> None:
        async with store.uow().transaction() as session:
            assert await session.claim_receipt(SCOPE, first_key) is None
            claimed.set()
            await released.wait()

    async with _observer(store.owner_dsn) as observer:
        first = asyncio.create_task(hold_the_first_key())
        try:
            await asyncio.wait_for(claimed.wait(), 20)
            second = asyncio.create_task(
                unit.create_project(
                    workspace_id=WORKSPACE, name="碰撞竞争", idempotency_key=second_key
                )
            )
            waits = await _await_lock_wait(observer)
            assert waits >= 1, "the colliding key did not wait on the shared bucket row"
            released.set()
            second_project = await asyncio.wait_for(second, 30)
            await asyncio.wait_for(first, 30)
        finally:
            released.set()
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)

    first_project = await unit.create_project(
        workspace_id=WORKSPACE, name="碰撞竞争", idempotency_key=first_key
    )
    assert first_project.id != second_project.id
    # 两把不同的键各自重放自己的结果:碰撞只发生在锁行上,没有渗进回执身份。
    assert (
        await unit.create_project(
            workspace_id=WORKSPACE, name="碰撞竞争", idempotency_key=first_key
        )
        == first_project
    )
    assert (
        await unit.create_project(
            workspace_id=WORKSPACE, name="碰撞竞争", idempotency_key=second_key
        )
        == second_project
    )


async def test_the_runtime_role_passes_the_startup_gate_with_the_row_lock_table(
    store: Store,
) -> None:
    """启动闸门逐表、逐列核对:新表的授权面必须正好是「读+插入,列级更新 version」。"""

    await check_database(store.settings())


async def test_the_startup_gate_refuses_a_missing_row_lock_column_grant(store: Store) -> None:
    """注入:撤掉列级 `UPDATE (version)`,闸门必须拒绝启动(否则那一列只是装饰).

    断言点名到具体那一列:只要闸门放行(或换成一个不核对列级授权的检查),这里就红。
    同时核对消息只带目录常量,不回显被配置的 schema。
    """

    async with await psycopg.AsyncConnection.connect(store.owner_dsn, autocommit=True) as owner:
        await owner.execute(
            sql.SQL("REVOKE UPDATE ({column}) ON {schema}.{table} FROM {role}").format(
                column=sql.Identifier(KEYED_LOCK_ROW_LOCK_COLUMN),
                schema=sql.Identifier(store.schema),
                table=sql.Identifier(KEYED_LOCK_TABLE),
                role=sql.Identifier(store.role),
            )
        )

    with pytest.raises(RuntimeStartupError) as caught:
        await check_database(store.settings())
    message = str(caught.value)
    assert "column UPDATE surface refused: missing=['keyed_locks.version']" in message, message
    assert store.schema not in message


#: 提审受理要用一个合法的 `LlmProfile`;模型名与模板都是合成的,不连任何服务。
_PROFILE = LlmProfile(
    model="synthetic-keyed-lock-model", template_revision=1, system_prompt="合成键锁模板"
)
_BINDING = "sha256:" + "b" * 64


async def _source(store: Store, *, name: str, key: str) -> tuple[Project, Transcript]:
    """一块合成内容:项目 + 一条未封口的稿件;三个站点都只需要这两行."""

    project = await store.unit.create_project(
        workspace_id=WORKSPACE, name=name, idempotency_key=f"{key}-project"
    )
    text = await store.unit.create_manual_transcript(
        project_id=project.id,
        display_name=name,
        text="合成正文",
        idempotency_key=f"{key}-transcript",
    )
    return project, text


def _keyed_table(store: Store) -> sql.Composed:
    return sql.SQL("{}.{}").format(sql.Identifier(store.schema), sql.Identifier(KEYED_LOCK_TABLE))


@asynccontextmanager
async def _hold_the_keyed_row(store: Store, key: str) -> AsyncIterator[int]:
    """让这个完整键折出的那一行由外部会话持住,直到上下文退出.

    行先**提交地**建好:桶行是懒建的,第一次用到它的事务在插入时会被未提交的索引项挡住,
    那一段等待与行锁无关。只有「行已存在」时,站点停在 `SELECT … FOR UPDATE` 上才说明它
    真的取了这把键锁。
    """

    bucket = int(bucket_for_key(key))
    table = _keyed_table(store)
    column = sql.Identifier(KEYED_LOCK_BUCKET_COLUMN)
    seed = await portable_connect_async(store.owner_dsn, autocommit=True)
    try:
        existing = await (
            await seed.execute(
                sql.SQL("SELECT {column} FROM {table} WHERE {column} = ?").format(
                    column=column, table=table
                ),
                (bucket,),
            )
        ).fetchone()
        if existing is None:
            await seed.execute(
                sql.SQL("INSERT INTO {table} ({column}) VALUES (?)").format(
                    column=column, table=table
                ),
                (bucket,),
            )
    finally:
        seed.pgconn.finish()
    holder = await portable_connect_async(store.owner_dsn)
    try:
        held = await (
            await holder.execute(
                sql.SQL("SELECT {column} FROM {table} WHERE {column} = ? FOR UPDATE").format(
                    column=column, table=table
                ),
                (bucket,),
            )
        ).fetchall()
        assert held == [(bucket,)], f"not holding the row this key folds to: {held!r}"
        yield bucket
    finally:
        await holder.rollback()
        holder.pgconn.finish()


async def _waits_for_the_keyed_row[T](
    store: Store,
    key: str,
    start: Callable[[], Coroutine[Any, Any, T]],
) -> tuple[int, T]:
    """锁行被外部持住时启动站点操作:它必须等这一行,放开后才完成.

    返回观测到的等待数与站点结果。断言的消息说清失效形态:站点照常完成,说明它没有在这个
    键对应的行上排队(把键锁换回 advisory lock、或删掉取锁那一行,都会走到这里)。
    """

    async with _observer(store.owner_dsn) as observer, _hold_the_keyed_row(store, key):
        pending = asyncio.create_task(start())
        waits = await _await_lock_wait(observer, limit=5.0)
        assert not pending.done(), (
            f"the site completed while bucket {int(bucket_for_key(key))} was held: "
            "it did not take the workbench keyed lock for this key"
        )
        assert waits >= 1, "no backend was observed waiting on the keyed lock row"
    return waits, await asyncio.wait_for(pending, 30)


async def test_minutes_enqueue_waits_on_the_keyed_row_of_its_request_key(store: Store) -> None:
    """提审受理:同一个请求键的桶行被持住时,受理必须等它,放开后落一条队列任务."""

    _, text = await _source(store, name="合成提审项目", key="minutes")
    await store.unit.seal_transcript(
        transcript_id=text.id, expected_revision=1, idempotency_key="minutes-seal"
    )
    tasks = PostgresMinutesTasks(store.uow())
    request_key = "minutes-keyed-lock"
    lock_key = minutes_lock_key(store.schema, WORKSPACE, minutes_request_digest(request_key))

    _, view = await _waits_for_the_keyed_row(
        store,
        lock_key,
        lambda: tasks.enqueue(
            workspace_id=WORKSPACE,
            transcript_id=text.id,
            source_revision=2,
            profile=_PROFILE,
            binding_id=_BINDING,
            key=request_key,
        ),
    )
    assert view.task.status == "queued"
    assert await tasks.queued_ids(WORKSPACE, limit=8) == (view.task.id,)


async def test_meeting_create_waits_on_the_keyed_row_of_its_request_key(store: Store) -> None:
    """会议受理:父行锁(项目/稿件)之外,create 还要在这个受理键的行上排队."""

    project, text = await _source(store, name="合成会议项目", key="meeting")
    meetings = PostgresMeetings(store.uow())
    request_key = "meeting-keyed-lock"
    lock_key = meeting_claim_lock_key(
        store.schema,
        WORKSPACE,
        "create",
        project.id,
        meeting_request_digest(["provided", request_key]),
    )

    _, meeting = await _waits_for_the_keyed_row(
        store,
        lock_key,
        lambda: meetings.create(
            project_id=project.id,
            workspace_id=WORKSPACE,
            transcript_id=text.id,
            display_name="合成会议",
            key=request_key,
        ),
    )
    assert (meeting.project_id, meeting.transcript_id) == (project.id, text.id)


async def test_deletion_preview_waits_on_the_keyed_row_of_its_request_key(store: Store) -> None:
    """删除受理:预检的第一把锁就是这个受理键的行,被持住时必须停在这里."""

    project, _ = await _source(store, name="合成删除项目", key="deletion")
    app = WorkbenchDeletions(PostgresDeletionUnitOfWork(store.uow()), digest_plan=plan_digest)
    target = DeletionTarget("workbench", "project", project.id, project.metadata_revision)
    request_key = "deletion-keyed-lock"
    lock_key = deletion_claim_lock_key(
        store.schema,
        WORKSPACE,
        "plan",
        deletion_receipt_digest(WORKSPACE, "plan", request_key),
    )

    _, plan = await _waits_for_the_keyed_row(
        store,
        lock_key,
        lambda: app.preview(workspace_id=WORKSPACE, target=target, mode="cascade", key=request_key),
    )
    assert (plan.workspace_id, plan.target) == (WORKSPACE, target)


async def _deletion_plans_for(store: Store, target: DeletionTarget) -> int:
    async with _observer(store.owner_dsn) as observer:
        row = await (
            await observer.execute(
                sql.SQL(
                    "SELECT COUNT(*) FROM {}.deletion_plans "
                    "WHERE workspace_id = ? AND target_kind = ? AND target_id = ?"
                ).format(sql.Identifier(store.schema)),
                (WORKSPACE, target.kind, target.id),
            )
        ).fetchone()
    assert row is not None
    return int(row[0])


async def test_two_same_key_deletion_previews_serialise_on_one_row_and_replay_one_plan(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同键两笔并发预检:第二笔在行锁上排队(观测到等待),放开后重放同一份计划.

    第一笔在 `save_plan` 之后被按停,所以它整段时间持有该键的行;第二笔因此必然停在
    `claim_receipt` 上。相遇之后只落一份计划 —— 键锁排序、受理表保证身份。
    """

    project, _ = await _source(store, name="合成删除项目", key="deletion-oracle")
    app = WorkbenchDeletions(PostgresDeletionUnitOfWork(store.uow()), digest_plan=plan_digest)
    target = DeletionTarget("workbench", "project", project.id, project.metadata_revision)
    request_key = "shared-plan-key"
    accepted, release = asyncio.Event(), asyncio.Event()
    original = _DeletionSession.save_plan

    async def hold(session: _DeletionSession, plan: DeletionPlan, digest: str) -> None:
        await original(session, plan, digest)
        accepted.set()
        await release.wait()

    monkeypatch.setattr(_DeletionSession, "save_plan", hold)
    async with _observer(store.owner_dsn) as observer:
        first = asyncio.create_task(
            app.preview(workspace_id=WORKSPACE, target=target, mode="cascade", key=request_key)
        )
        second: asyncio.Task[DeletionPlan] | None = None
        try:
            await asyncio.wait_for(accepted.wait(), 20)
            second = asyncio.create_task(
                app.preview(workspace_id=WORKSPACE, target=target, mode="cascade", key=request_key)
            )
            waits = await _await_lock_wait(observer, limit=5.0)
            assert waits >= 1, "the second same-key preview did not wait on the keyed row"
            assert not second.done(), "the second same-key preview did not serialise"
            release.set()
            first_plan = await asyncio.wait_for(first, 30)
            replay = await asyncio.wait_for(second, 30)
        finally:
            release.set()
            await asyncio.gather(
                first, *(() if second is None else (second,)), return_exceptions=True
            )
    assert replay == first_plan
    assert await _deletion_plans_for(store, target) == 1


async def test_a_different_deletion_key_does_not_wait_for_a_held_key(store: Store) -> None:
    """异键:第一个键的行被持住时,另一个键的预检照常完成(替代 advisory lock 要保住的性质)."""

    held_project, _ = await _source(store, name="合成删除项目甲", key="deletion-held")
    other_project, _ = await _source(store, name="合成删除项目乙", key="deletion-free")
    app = WorkbenchDeletions(PostgresDeletionUnitOfWork(store.uow()), digest_plan=plan_digest)
    held_target = DeletionTarget(
        "workbench", "project", held_project.id, held_project.metadata_revision
    )
    other_target = DeletionTarget(
        "workbench", "project", other_project.id, other_project.metadata_revision
    )
    held_key = deletion_claim_lock_key(
        store.schema,
        WORKSPACE,
        "plan",
        deletion_receipt_digest(WORKSPACE, "plan", "held-plan-key"),
    )

    async with _hold_the_keyed_row(store, held_key):
        plan = await asyncio.wait_for(
            app.preview(
                workspace_id=WORKSPACE,
                target=other_target,
                mode="cascade",
                key="free-plan-key",
            ),
            15,
        )
    assert (plan.workspace_id, plan.target) == (WORKSPACE, other_target)
    assert held_target != other_target


async def test_the_startup_gate_refuses_a_missing_keyed_lock_insert_grant(store: Store) -> None:
    """注入:撤掉整表 `INSERT`(桶行懒建所需),闸门必须在启动时点名拒绝.

    三个站点现在都要往 `keyed_locks` 插桶行。少了 INSERT,站点会在第一次取锁时以 42501
    失败;闸门逐表核对 INSERT,所以撤掉后必须在启动阶段就报出这一张表,而不是等第一次业务
    请求。消息只带目录常量,不回显被配置的 schema。
    """

    async with await psycopg.AsyncConnection.connect(store.owner_dsn, autocommit=True) as owner:
        await owner.execute(
            sql.SQL("REVOKE INSERT ON {schema}.{table} FROM {role}").format(
                schema=sql.Identifier(store.schema),
                table=sql.Identifier(KEYED_LOCK_TABLE),
                role=sql.Identifier(store.role),
            )
        )

    with pytest.raises(RuntimeStartupError) as caught:
        await check_database(store.settings())
    message = str(caught.value)
    assert "startup check table keyed_locks refused: INSERT is not granted" in message, message
    assert store.schema not in message


#: 在等锁的后端里,有没有人已经握住了 `projects` 行。键行先行时这个数必须是 0:
#: 站点还没走到父行读,就不该持有父行锁。
_PROJECT_ROW_LOCKS = (
    "SELECT COUNT(*) FROM pg_locks AS l "
    "JOIN pg_class AS c ON c.oid = l.relation "
    "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
    "JOIN pg_stat_activity AS a ON a.pid = l.pid "
    "WHERE n.nspname = ? AND c.relname = 'projects' "
    "AND l.mode = 'RowShareLock' AND l.granted AND a.application_name = ?"
)


async def _project_row_locks(observer: Any, schema: str) -> int:
    cursor = await observer.execute(_PROJECT_ROW_LOCKS, (schema, _APPLICATION_NAME))
    row = await cursor.fetchone()
    assert row is not None
    value = row[0]
    assert isinstance(value, int)
    return value


async def _database_deadlocks(observer: Any) -> int:
    """服务器累计检测到的死锁数(按库)。40P01 被适配层压成契约错误后,这是唯一上游证据."""

    cursor = await observer.execute(
        "SELECT deadlocks FROM pg_stat_database WHERE datname = current_database()"
    )
    row = await cursor.fetchone()
    assert row is not None
    value = row[0]
    assert isinstance(value, int)
    return value


async def _wait_for_the_lock_waiter(observer: Any, *, limit: float = 15.0) -> int:
    """等到本模块有一个后端在等锁;返回 0 表示等不到(站点没走到锁上)."""

    return await _await_lock_wait(observer, limit=limit)


async def test_the_minutes_key_lock_is_taken_before_any_parent_row(store: Store) -> None:
    """#1213 锁序:提审受理在等键行时,手里不能已经握着父行.

    外部会话先持住这个键折出的桶行,再启动真实的 `enqueue`。站点停在键行上时采样
    `pg_locks`:修复后它还没读父行,`projects` 行锁计数必须是 0;把取锁挪回 `_source`
    之后(旧顺序)这个计数立刻变成 1,断言失败 —— 这条用例盯的是语句顺序,不是某个函数名。
    """

    _, text = await _source(store, name="合成锁序项目", key="ordering")
    await store.unit.seal_transcript(
        transcript_id=text.id, expected_revision=1, idempotency_key="ordering-seal"
    )
    tasks = PostgresMinutesTasks(store.uow())
    request_key = "minutes-ordering"
    lock_key = minutes_lock_key(store.schema, WORKSPACE, minutes_request_digest(request_key))
    async with _observer(store.owner_dsn) as observer, _hold_the_keyed_row(store, lock_key):
        pending = asyncio.create_task(
            tasks.enqueue(
                workspace_id=WORKSPACE,
                transcript_id=text.id,
                source_revision=2,
                profile=_PROFILE,
                binding_id=_BINDING,
                key=request_key,
            )
        )
        waits = await _wait_for_the_lock_waiter(observer)
        assert waits >= 1, "the site did not queue on the keyed lock row"
        assert not pending.done(), "the site completed while its keyed row was held"
        assert await _project_row_locks(observer, store.schema) == 0, (
            "the site holds a parent row (projects) while still waiting for its key row: "
            "the keyed lock is not the first blocking statement of this transaction"
        )
    view = await asyncio.wait_for(pending, 30)
    assert view.task.status == "queued"


async def test_the_meeting_key_lock_is_taken_before_any_parent_row(store: Store) -> None:
    """#1213 锁序:会议受理同样先键行、后父行(`_source`/`_locked` 都在取锁之后)."""

    project, text = await _source(store, name="合成会议锁序项目", key="ordering-meeting")
    meetings = PostgresMeetings(store.uow())
    request_key = "meeting-ordering"
    lock_key = meeting_claim_lock_key(
        store.schema,
        WORKSPACE,
        "create",
        project.id,
        meeting_request_digest(["provided", request_key]),
    )
    async with _observer(store.owner_dsn) as observer, _hold_the_keyed_row(store, lock_key):
        pending = asyncio.create_task(
            meetings.create(
                project_id=project.id,
                workspace_id=WORKSPACE,
                transcript_id=text.id,
                display_name="合成会议锁序",
                key=request_key,
            )
        )
        waits = await _wait_for_the_lock_waiter(observer)
        assert waits >= 1, "the site did not queue on the keyed lock row"
        assert not pending.done(), "the site completed while its keyed row was held"
        assert await _project_row_locks(observer, store.schema) == 0, (
            "the site holds a parent row (projects) while still waiting for its key row"
        )
    meeting = await asyncio.wait_for(pending, 30)
    assert (meeting.project_id, meeting.transcript_id) == (project.id, text.id)


async def test_a_reversed_order_on_one_bucket_row_is_a_deadlock(store: Store) -> None:
    """#1213 的反向样板:父行先、键行后与「键行先、父行后」同桶相遇必现 40P01.

    编排(不是概率并发):
    * 持锁连接先占住请求键折出的桶行;
    * 站点任务(真实 `enqueue_in_session`,第一步显式先取父行 = 旧顺序)随后停在键行上;
    * 持锁连接请求同一行父行,环闭合,PostgreSQL 检测到并中止其中一方。

    40P01 被适配层压成 `VersionStoreError`(契约不跨边界交 SQLSTATE),所以上游证据用
    `pg_stat_database.deadlocks` 的增量 + 耗时:死锁检测发生在 `deadlock_timeout`(1 s)量级,
    而本测试的连接配置 lock_timeout 是 15 s —— 短耗时排除了超时。
    """

    project, text = await _source(store, name="合成死锁项目", key="deadlock")
    await store.unit.seal_transcript(
        transcript_id=text.id, expected_revision=1, idempotency_key="deadlock-seal"
    )
    tasks = PostgresMinutesTasks(store.uow())
    request_key = "minutes-deadlock"
    lock_key = minutes_lock_key(store.schema, WORKSPACE, minutes_request_digest(request_key))
    bucket = int(bucket_for_key(lock_key))
    seed = await portable_connect_async(store.owner_dsn, autocommit=True)
    try:
        await seed.execute(
            sql.SQL("INSERT INTO {table} ({column}) VALUES (?) ON CONFLICT DO NOTHING").format(
                table=_keyed_table(store), column=sql.Identifier(KEYED_LOCK_BUCKET_COLUMN)
            ),
            (bucket,),
        )
    finally:
        seed.pgconn.finish()

    outcome: dict[str, str] = {}

    async def side_a() -> None:
        try:
            async with store.uow().transaction() as session:
                assert isinstance(session, _Session)
                await session.get_project(project.id, for_update=True)
                await tasks.enqueue_in_session(
                    session,
                    workspace_id=WORKSPACE,
                    transcript_id=text.id,
                    source_revision=2,
                    profile=_PROFILE,
                    binding_id=_BINDING,
                    key=request_key,
                )
        except VersionStoreError:
            outcome["site"] = "aborted"
            return
        outcome["site"] = "ok"

    async with _observer(store.owner_dsn) as observer:
        before = await _database_deadlocks(observer)
        holder = await portable_connect_async(store.owner_dsn)
        task: asyncio.Task[None] | None = None
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            await (
                await holder.execute(
                    sql.SQL("SELECT {column} FROM {table} WHERE {column} = ? FOR UPDATE").format(
                        column=sql.Identifier(KEYED_LOCK_BUCKET_COLUMN),
                        table=_keyed_table(store),
                    ),
                    (bucket,),
                )
            ).fetchall()
            task = asyncio.create_task(side_a())
            assert await _await_lock_wait(observer) >= 1, "side A never queued on the keyed row"
            try:
                await (
                    await holder.execute(
                        sql.SQL("SELECT id FROM {table} WHERE id = ? FOR UPDATE").format(
                            table=sql.SQL("{}.projects").format(sql.Identifier(store.schema))
                        ),
                        (project.id,),
                    )
                ).fetchall()
                outcome["holder"] = "ok"
            except psycopg.errors.DeadlockDetected:
                outcome["holder"] = "aborted"
        finally:
            elapsed = loop.time() - started
            await holder.rollback()
            holder.pgconn.finish()
            if task is not None:
                await asyncio.wait_for(task, 30)
        after = await _database_deadlocks(observer)

    assert "aborted" in outcome.values(), f"no participant was aborted: {outcome}"
    assert after - before >= 1, (
        "PostgreSQL reported no deadlock: the cycle was not built "
        f"(deadlocks {before} -> {after}, outcomes {outcome})"
    )
    assert elapsed < 5.0, (
        f"the abort took {elapsed:.1f}s: that is the lock timeout, not deadlock detection"
    )


async def test_the_keyed_work_never_deadlocks_against_a_parent_holder(store: Store) -> None:
    """#1213 的绿向:统一到「键行先行」后,同一编排不再死锁,站点正常完成.

    注入(把取锁挪回 `_source` 之后)必须让这条变红:那时 A 会先握父行,和 B 的
    键行→父行相遇,`psycopg.errors.DeadlockDetected` 取代正常完成。
    """

    project, text = await _source(store, name="合成无死锁项目", key="no-deadlock")
    await store.unit.seal_transcript(
        transcript_id=text.id, expected_revision=1, idempotency_key="no-deadlock-seal"
    )
    tasks = PostgresMinutesTasks(store.uow())
    request_key = "minutes-no-deadlock"
    lock_key = minutes_lock_key(store.schema, WORKSPACE, minutes_request_digest(request_key))

    async with _hold_the_keyed_row(store, lock_key), _observer(store.owner_dsn) as observer:
        pending = asyncio.create_task(
            tasks.enqueue(
                workspace_id=WORKSPACE,
                transcript_id=text.id,
                source_revision=2,
                profile=_PROFILE,
                binding_id=_BINDING,
                key=request_key,
            )
        )
        assert await _wait_for_the_lock_waiter(observer) >= 1
        assert await _project_row_locks(observer, store.schema) == 0
        # 键行由外部会话持住;真实站点只等它,不碰父行,所以这里能安全地取父行。
        async with store.uow().transaction() as session:
            assert isinstance(session, _Session)
            parent = await session.get_project(project.id, for_update=True)
            assert parent is not None
    view = await asyncio.wait_for(pending, 30)
    assert view.task.status == "queued"
