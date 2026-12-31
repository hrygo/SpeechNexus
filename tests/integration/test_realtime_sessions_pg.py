"""Realtime REST receipts and lifecycle through the migrated PostgreSQL store."""

from __future__ import annotations

import hashlib
import os
import time
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from threading import Event
from typing import Any

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool
from tests.support.migrations import ROOT

from speechnexus_backend.speech.domain.realtime_sessions import (
    SessionConflictError,
    SessionCreateIntent,
    SessionNotFoundError,
    SessionOutcomeUnknownError,
    SessionPlan,
    SessionRejectedError,
)
from speechnexus_backend.speech.infrastructure.coordination_keyed_lock_schema import (
    coordination_keyed_lock_grants,
)
from speechnexus_backend.speech.infrastructure.postgres_pool import SpeechPool, speech_pool
from speechnexus_backend.speech.infrastructure.realtime_sessions_postgres import (
    PostgresRealtimeSessions,
    SpeechCursor,
)

pytestmark = pytest.mark.integration

_DEPLOYMENT = "test-deployment"
_WORKSPACE = "test-workspace"
_NOW = datetime(2026, 12, 2, tzinfo=UTC)
_PLAN = SessionPlan(
    effective_configuration={"profile": {"id": "test-asr", "revision": "1"}},
    limits={"max_session_ms": 240000},
    command={"binding_id": "test-asr-v1"},
)


@dataclass(frozen=True)
class Database:
    pool: SpeechPool
    admin: psycopg.Connection[dict[str, Any]]
    schema: str
    role: str


@pytest.fixture
def database(request: pytest.FixtureRequest) -> Iterator[Database]:
    url = os.environ.get("SPEECHNEXUS_TEST_DATABASE_URL")
    if not url:
        pytest.fail("Configure an isolated PostgreSQL DSN; skip is not migration evidence")
    revision: str = getattr(request, "param", "head")
    suffix = uuid.uuid4().hex[:12]
    schema = f"sn_rt_{suffix}"
    role = f"sn_rt_writer_{suffix}"
    password = "synthetic_realtime_test"
    engine_url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    engine = create_engine(engine_url, poolclass=NullPool, hide_parameters=True)
    admin = psycopg.connect(url, row_factory=dict_row, autocommit=True)
    pool = speech_pool(make_conninfo(url, user=role, password=password), schema=schema)
    config = Config(str(ROOT / "alembic.ini"))
    config.attributes["schema"] = schema
    try:
        admin.execute(f"CREATE ROLE \"{role}\" LOGIN PASSWORD '{password}'")
        with engine.connect() as connection:
            config.attributes["connection"] = connection
            command.upgrade(config, revision)
        for grant in coordination_keyed_lock_grants(schema, role):
            admin.execute(grant)
        admin.execute(
            f'GRANT SELECT, INSERT ON "{schema}".speech_realtime_sessions, '
            f'"{schema}".speech_realtime_session_receipts TO "{role}"'
        )
        admin.execute(
            f'GRANT UPDATE (closed_at) ON "{schema}".speech_realtime_sessions TO "{role}"'
        )
        admin.execute(f'GRANT SELECT ON "{schema}".speech_realtime_session_connections TO "{role}"')
        pool.open()
        yield Database(pool, admin, schema, role)
    finally:
        pool.close()
        admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        admin.execute(f'DROP ROLE IF EXISTS "{role}"')
        admin.close()
        engine.dispose()


def _digest(value: str) -> str:
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def _intent(
    key: str | None = "initial-key", *, deployment: str = _DEPLOYMENT, workspace: str = _WORKSPACE
) -> SessionCreateIntent:
    return SessionCreateIntent(
        deployment_id=deployment,
        workspace_id=workspace,
        key_digest=None if key is None else _digest(key),
        request_digest=_digest("request"),
        expires_in_s=30,
        request={"modalities": ["asr"]},
    )


def _require_waiting_writer(database: Database) -> None:
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        row = database.admin.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
            "WHERE usename = %s AND cardinality(pg_blocking_pids(pid)) > 0) AS blocked",
            (database.role,),
        ).fetchone()
        if row is not None and row["blocked"]:
            return
        time.sleep(0.01)
    pytest.fail("Expected an independent PostgreSQL session to block on the held lock")


def test_create_replays_first_receipt_after_cancellation_and_policy_change(
    database: Database,
) -> None:
    now = _NOW
    plan = _PLAN
    calls = 0
    workspace_allowed = True

    def resolve(cursor: SpeechCursor, intent: SessionCreateIntent) -> SessionPlan:
        nonlocal calls
        calls += 1
        return plan

    def check_workspace(cursor: SpeechCursor, workspace_id: str) -> None:
        if not workspace_allowed:
            raise SessionRejectedError("workspace_disabled")

    store = PostgresRealtimeSessions(
        database.pool, resolve, clock=lambda: now, check_workspace=check_workspace
    )
    intent = _intent()
    first = store.create(intent)
    assert first.status == "created"
    assert first.expires_at == _NOW + timedelta(seconds=30)
    now = _NOW + timedelta(seconds=1)
    closed = store.cancel(_DEPLOYMENT, first.session_id, "abort", intent.key_digest)
    assert (closed.status, closed.closed_at) == ("closed", now)
    assert store.get(_DEPLOYMENT, first.session_id) == closed

    now = _NOW + timedelta(seconds=90)
    plan = replace(_PLAN, command={"binding_id": "next-binding"})
    restarted = PostgresRealtimeSessions(
        database.pool, resolve, clock=lambda: now, check_workspace=check_workspace
    )
    assert restarted.create(intent) == first
    assert restarted.cancel(_DEPLOYMENT, first.session_id, "abort", intent.key_digest) == closed
    assert calls == 1
    with pytest.raises(SessionConflictError):
        restarted.create(replace(intent, request_digest=_digest("changed")))
    with pytest.raises(SessionConflictError):
        restarted.cancel(_DEPLOYMENT, first.session_id, "drain", intent.key_digest)
    assert calls == 1
    workspace_allowed = False
    with pytest.raises(SessionRejectedError):
        restarted.create(intent)
    assert calls == 1


def test_expiry_uses_fixed_deadline_and_never_closes_an_admission(database: Database) -> None:
    now = _NOW
    store = PostgresRealtimeSessions(
        database.pool, lambda _cursor, _intent: _PLAN, clock=lambda: now
    )
    intent = _intent()
    session = store.create(intent)
    now = session.expires_at
    expired = replace(session, status="expired", closed_at=session.expires_at)
    assert store.get(_DEPLOYMENT, session.session_id) == expired
    cancel_key = _digest("after-expiry")
    assert store.cancel(_DEPLOYMENT, session.session_id, "drain", cancel_key) == expired
    now += timedelta(seconds=1)
    assert store.create(intent) == session
    assert store.cancel(_DEPLOYMENT, session.session_id, "drain", cancel_key) == expired
    row = database.admin.execute(
        f'SELECT closed_at FROM "{database.schema}".speech_realtime_sessions'
    ).fetchone()
    assert row == {"closed_at": None}


def test_receipt_keys_respect_deployment_workspace_and_cancellation_identity(
    database: Database,
) -> None:
    store = PostgresRealtimeSessions(
        database.pool, lambda _cursor, _intent: _PLAN, clock=lambda: _NOW
    )
    intent = _intent()
    first = store.create(intent)
    other_workspace = store.create(_intent(workspace="another-workspace"))
    other_deployment = store.create(_intent(deployment="another-deployment"))
    unkeyed_intent = _intent(None)
    no_key = store.create(unkeyed_intent)
    second_no_key = store.create(unkeyed_intent)
    assert (
        len(
            {
                first.session_id,
                other_workspace.session_id,
                other_deployment.session_id,
                no_key.session_id,
                second_no_key.session_id,
            }
        )
        == 5
    )
    with pytest.raises(SessionNotFoundError):
        store.get(_DEPLOYMENT, other_deployment.session_id)
    with pytest.raises(SessionNotFoundError):
        store.cancel(_DEPLOYMENT, other_deployment.session_id, "drain", intent.key_digest)

    store.cancel(_DEPLOYMENT, first.session_id, "drain", intent.key_digest)
    with pytest.raises(SessionConflictError):
        store.cancel(_DEPLOYMENT, no_key.session_id, "drain", intent.key_digest)
    assert store.get(_DEPLOYMENT, no_key.session_id).status == "created"
    assert (
        store.cancel(_DEPLOYMENT, other_workspace.session_id, "drain", intent.key_digest).status
        == "closed"
    )
    assert (
        store.cancel(
            "another-deployment", other_deployment.session_id, "drain", intent.key_digest
        ).status
        == "closed"
    )


def test_competing_creates_wait_before_resolving_mutable_configuration(database: Database) -> None:
    entered_resolver = Event()
    allow_commit = Event()
    second_resolution = Event()

    def resolve_first(cursor: SpeechCursor, intent: SessionCreateIntent) -> SessionPlan:
        entered_resolver.set()
        if not allow_commit.wait(timeout=5):
            raise AssertionError("test did not release the first resolution")
        return _PLAN

    def resolve_second(cursor: SpeechCursor, intent: SessionCreateIntent) -> SessionPlan:
        second_resolution.set()
        return replace(_PLAN, command={"binding_id": "unexpected-resolution"})

    first_store = PostgresRealtimeSessions(
        database.pool, resolve_first, clock=lambda: _NOW, timeout_seconds=10
    )
    second_store = PostgresRealtimeSessions(
        database.pool, resolve_second, clock=lambda: _NOW, timeout_seconds=10
    )
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(first_store.create, _intent())
        try:
            assert entered_resolver.wait(timeout=3)
            second = executor.submit(second_store.create, _intent())
            _require_waiting_writer(database)
            assert not second_resolution.is_set()
        finally:
            allow_commit.set()
        assert second.result(timeout=3) == first.result(timeout=3)


def test_cancel_checks_expiry_after_waiting_on_session_row(database: Database) -> None:
    now = _NOW
    store = PostgresRealtimeSessions(
        database.pool, lambda _cursor, _intent: _PLAN, clock=lambda: now, timeout_seconds=10
    )
    session = store.create(_intent())
    with ThreadPoolExecutor(max_workers=1) as executor:
        with database.admin.transaction():
            database.admin.execute(
                f'SELECT session_id FROM "{database.schema}".speech_realtime_sessions '
                "WHERE session_id = %s FOR UPDATE",
                (session.session_id,),
            )
            waiting = executor.submit(
                store.cancel, _DEPLOYMENT, session.session_id, "abort", _digest("blocked-cancel")
            )
            _require_waiting_writer(database)
            now = session.expires_at
        result = waiting.result(timeout=3)
    assert result == replace(session, status="expired", closed_at=session.expires_at)
    assert store.get(_DEPLOYMENT, session.session_id) == result


def test_lost_reply_after_real_commit_recovers_original_session(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = PostgresRealtimeSessions(database.pool, lambda _cursor, _intent: _PLAN)
    before = database.admin.execute("SELECT clock_timestamp() AS now").fetchone()
    original_connection = database.pool.connection
    intent = _intent()

    @contextmanager
    def lose_reply(*, timeout: float) -> Iterator[object]:
        with original_connection(timeout=timeout) as connection:
            yield connection
        raise psycopg.OperationalError("synthetic lost response after commit")

    with monkeypatch.context() as scoped:
        scoped.setattr(database.pool, "connection", lose_reply)
        with pytest.raises(SessionOutcomeUnknownError):
            store.create(intent)
    row = database.admin.execute(
        f'SELECT session_id FROM "{database.schema}".speech_realtime_sessions'
    ).fetchone()
    assert row is not None
    recovered = store.create(intent)
    after = database.admin.execute("SELECT clock_timestamp() AS now").fetchone()
    assert before is not None and after is not None
    assert before["now"] <= recovered.created_at <= after["now"]
    assert recovered.session_id == row["session_id"]
    assert store.get(_DEPLOYMENT, recovered.session_id) == recovered


def test_concurrent_pre_admission_cancel_replays_without_cleanup(database: Database) -> None:
    ready_to_close = Event()
    finish_cancel = Event()

    def delayed_clock() -> datetime:
        ready_to_close.set()
        assert finish_cancel.wait(3), "Cancellation fixture did not release writer"
        return _NOW + timedelta(seconds=1)

    def resolve(cursor: SpeechCursor, intent: SessionCreateIntent) -> SessionPlan:
        return _PLAN

    first = PostgresRealtimeSessions(database.pool, resolve, clock=delayed_clock)
    second = PostgresRealtimeSessions(database.pool, resolve, clock=lambda: _NOW)
    session = second.create(_intent())
    key = _digest("cancel-in-parallel")
    with ThreadPoolExecutor(max_workers=2) as workers:
        winning = workers.submit(first.cancel, _DEPLOYMENT, session.session_id, "abort", key)
        try:
            assert ready_to_close.wait(3)
            replay = workers.submit(second.cancel, _DEPLOYMENT, session.session_id, "abort", key)
            _require_waiting_writer(database)
        finally:
            finish_cancel.set()
        expected = winning.result(timeout=4)
        assert expected.status == "closed"
        assert not expected.cleanup_complete
        assert replay.result(timeout=4) == expected
